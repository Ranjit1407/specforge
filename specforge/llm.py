import contextvars
import hashlib
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Iterable, TypeVar

import openai
from openai import OpenAI
from pydantic import BaseModel, ValidationError

from . import prompts
from .config import Settings

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)
# Conservative sizes for English text, used to keep prompts inside the local model's context window. Dense technical
# text (codes, XPaths, spreadsheets) has fewer characters per token, so a run measures the real ratio (LLM.calibrate).
CHARS_PER_TOKEN = 3
CALIBRATION_SAMPLE = 24000  # characters of the documents tokenized to measure characters per token
CHARS_PER_WORD = 7  # converts word-based settings (full_context_words) to characters
X = TypeVar("X")
Y = TypeVar("Y")
# A rate-limited model is skipped for this long, so later requests go straight to a model that answers.
COOLDOWN = 60.0
# How long a local-only run waits for Ollama to come up (e.g. right after the computer starts) before its first request.
OLLAMA_START_WAIT = 180.0


class LLMError(RuntimeError):
    pass


class PromptTooLarge(LLMError):
    """The prompt does not fit the local model's context window. Retrying cannot help, so it is not retried."""


class Cancelled(Exception):
    """Raised when the caller asked the run to stop."""


class TaskLog:
    """Records every model request of one run in the checkpoint store, so a resumed run reuses the replies that
    already succeeded and retries only the requests that failed or never finished."""

    def __init__(self, store, run_id: str):
        self.store, self.run_id = store, run_id

    def get(self, key: str) -> str | None:
        return self.store.task_output(self.run_id, key)

    def begin(self, key: str, kind: str, stage: int) -> None:
        self.store.begin_task(self.run_id, key, kind, stage)

    def retrying(self, key: str, error: Exception) -> None:
        self.store.task_attempt_failed(self.run_id, key, f"{type(error).__name__}: {error}")

    def done(self, key: str, output: str, model: str) -> None:
        self.store.complete_task(self.run_id, key, output, model)

    def failed(self, key: str, error: Exception) -> None:
        self.store.fail_task(self.run_id, key, f"{type(error).__name__}: {error}")


def extract_json(text: str):
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced.group(1)
    starts = [i for i in (text.find("{"), text.find("[")) if i != -1]
    if not starts:
        raise ValueError("no JSON object found in reply")
    candidate = text[min(starts): max(text.rfind("}"), text.rfind("]")) + 1]
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        return json.loads(re.sub(r",\s*([}\]])", r"\1", candidate))


def salvage_json(text: str):
    """Rebuilds a reply cut off at the length limit from its complete list items, e.g. the whole requirements before
    the one that was being written. Returns None when no list item was finished."""
    start = text.find("{")
    if start == -1:
        return None
    stack: list[str] = []
    in_string = escaped = False
    best = None
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if not stack:
                break
            stack.pop()
            if ch == "}" and stack == ["{", "["]:  # an item of a top-level list has just ended
                best = i
    if best is None:
        return None
    try:
        return json.loads(text[start:best + 1] + "]}")
    except json.JSONDecodeError:
        return None


def strict_schema(model: type[BaseModel]) -> dict:
    """The model's JSON schema with every property required. Ollama turns the schema into a grammar, and a grammar
    lets a small model skip optional fields, such as a requirement's source citations; requiring them all makes it
    write each one, even if only as an empty list."""
    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "object" and "properties" in node:
                # Ollama's grammar writes fields in schema order; citations go last, as in the prompts' examples,
                # so the model writes the requirement before choosing the excerpts that support it.
                props = node["properties"]
                if "sources" in props:
                    props["sources"] = props.pop("sources")
                node["required"] = list(props)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
        return node
    return walk(model.model_json_schema())


# Identifiers the pipeline always assigns itself, in document order (agents.assign_ids, collect_open_questions).
ASSIGNED = {name: ("id",) for name in ("Assumption", "Dependency", "NonFunctionalRequirement", "OpenQuestion")}


def generation_schema(model: type[BaseModel], omit: dict[str, tuple[str, ...]] | None = None) -> dict:
    """strict_schema without the fields the pipeline overwrites: ASSIGNED plus `omit` ({class name: fields}).

    Every field in the grammar is written by the model, so a field that is replaced afterwards (an ID renumbered later,
    a module set by the caller) costs output tokens for nothing; generation is most of a local request's time. The
    reply is still validated against the full model, where the omitted fields take their defaults."""
    drop = {name: (*ASSIGNED.get(name, ()), *(omit or {}).get(name, ())) for name in {*ASSIGNED, *(omit or {})}}
    schema = strict_schema(model)
    for node in [schema, *schema.get("$defs", {}).values()]:
        props = node.get("properties", {})
        for field in drop.get(node.get("title"), ()):
            props.pop(field, None)
        if "required" in node:
            node["required"] = [f for f in node["required"] if f in props]
    return schema


def _quota_exhausted(error: openai.APIStatusError) -> bool:
    """OpenRouter's daily free-model limit or an empty credit balance; retrying today will not help."""
    text = f"{error.message} {error.body}".lower()
    return error.status_code == 402 or (error.status_code == 429 and ("per-day" in text or "per day" in text))


class LLM:
    """Chat client: OpenRouter models first, local Ollama models as the fallback, with backoff,
    JSON repair and an on-disk response cache."""

    def __init__(self, settings: Settings, cancel: threading.Event | None = None):
        self.local_models = settings.ollama_models
        local_only = settings.llm_mode == "ollama"
        if local_only and not self.local_models:
            raise LLMError("OLLAMA_MODEL is not set; add a local model to .env to generate with Ollama only")
        if not local_only and not settings.api_key and not self.local_models:
            raise LLMError("OPENROUTER_API_KEY is not set; copy .env.example to .env and fill it in "
                           "(or set OLLAMA_MODEL to run on local models only)")
        remote = not local_only and bool(settings.api_key)
        self.client = OpenAI(base_url=settings.base_url, api_key=settings.api_key, timeout=settings.request_timeout,
                             max_retries=0, default_headers={"X-Title": "SpecForge"}) if remote else None
        self.models = settings.models if remote else []
        self.remote_available = bool(self.models)
        self.ollama_url = settings.ollama_url
        self.ollama_num_ctx = settings.ollama_num_ctx
        self.chars_per_token: float = CHARS_PER_TOKEN
        self.ollama_max_tokens = settings.ollama_max_tokens
        self.ollama_timeout = settings.ollama_timeout
        self.ollama_think = settings.ollama_think
        self.ollama_keep_alive = settings.ollama_keep_alive
        self.ollama_structured = settings.ollama_structured
        self.ollama_options = {"temperature": settings.ollama_temperature, **settings.ollama_options}
        self.temperature = settings.ollama_temperature
        self.max_attempts = settings.max_attempts
        self.retry_base = settings.retry_base_seconds
        self.cache: Path | None = settings.cache_dir / "llm" if settings.use_cache else None
        self.cancel = cancel
        self.calls = 0
        # The model that answered the current thread's latest request, recorded with its checkpoint.
        self._answered = threading.local()
        # Set by the pipeline: the checkpoint log for this run and the stage whose requests are being sent.
        self.tasks: TaskLog | None = None
        self.stage = 0
        # Requests run on up to `parallel_calls` threads (`ollama_parallel` for a local-only run); the local
        # model gets at most `ollama_parallel` requests at a time even while remote requests run in parallel.
        local_slots = max(1, settings.ollama_parallel)
        self.workers = local_slots if local_only else max(1, settings.parallel_calls)
        self._slots = threading.BoundedSemaphore(self.workers)
        self._local = threading.BoundedSemaphore(local_slots)
        self._lock = threading.Lock()
        self._cooldown: dict[str, float] = {}

    def map(self, fn: Callable[[X], Y], items: Iterable[X]) -> list[Y]:
        """Runs `fn` over `items` concurrently; results keep the order of `items`. The number of requests in
        flight stays within `parallel_calls` however the calls are nested."""
        items = list(items)
        if self.workers == 1 or len(items) < 2:
            return [fn(item) for item in items]
        with ThreadPoolExecutor(min(len(items), self.workers)) as pool:
            # Each task runs in a copy of the caller's context, so per-job logging follows it into the thread.
            futures = [pool.submit(contextvars.copy_context().run, fn, item) for item in items]
            try:
                return [f.result() for f in futures]
            except BaseException:
                for f in futures:
                    f.cancel()
                raise

    def prompt_budget(self, max_tokens: int = 16000) -> int | None:
        """Longest prompt, in characters, the local models accept; None while OpenRouter models are available."""
        if self.remote_available or not self.local_models:
            return None
        return int((self.ollama_num_ctx - min(max_tokens, self.ollama_max_tokens) - 512) * self.chars_per_token)

    def calibrate(self, text: str) -> None:
        """Measures how many characters of these documents make one token for the local model, so batches are sized
        to what really fits. A fixed 3 characters per token holds for prose, but a spreadsheet of ISO 20022 codes
        and XPaths runs nearer 2.3: prompts then fill most of the context and replies are cut off.

        Ollama tokenizes a sample spread across the documents (one prompt evaluation, no generation). The ratio only
        ever goes down from the default, with a 5% margin; if Ollama cannot be asked, the default stays."""
        if self.prompt_budget() is None or not text:
            return
        step = max(1, len(text) // 12)
        sample = "".join(text[i:i + CALIBRATION_SAMPLE // 12] for i in range(0, len(text), step))[:CALIBRATION_SAMPLE]
        body = {"model": self.local_models[0], "prompt": sample, "raw": True, "stream": False,
                "keep_alive": self.ollama_keep_alive,
                "options": {**self.ollama_options, "num_ctx": self.ollama_num_ctx, "num_predict": 1}}
        try:
            with urllib.request.urlopen(self._ollama_request("generate", body), timeout=self.ollama_timeout) as resp:
                tokens = json.loads(resp.read()).get("prompt_eval_count") or 0
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as e:
            log.warning(f"Could not measure characters per token ({e}); assuming {CHARS_PER_TOKEN}")
            return
        if tokens < 100:
            return
        measured = len(sample) / tokens
        self.chars_per_token = max(1.5, min(CHARS_PER_TOKEN, measured * 0.95))
        log.info(f"These documents average {measured:.2f} characters per token; sizing prompts at "
                 f"{self.chars_per_token:.2f}")

    def wait_for_ollama(self, timeout: float = OLLAMA_START_WAIT) -> None:
        """Before a local-only run, waits for Ollama to answer. Right after the computer starts, the job can begin
        before Ollama's server is up; its first requests would then fail and be retried as failed attempts. When
        Ollama is still not up after `timeout` seconds the run goes on, and the requests report why they fail."""
        if self.remote_available or not self.local_models:
            return
        deadline, waiting = time.time() + timeout, False
        while True:
            try:
                with urllib.request.urlopen(f"{self.ollama_url}/api/version", timeout=5):
                    if waiting:
                        log.info("Ollama is up")
                    return
            except (urllib.error.URLError, TimeoutError, OSError):
                if time.time() >= deadline:
                    return
                if not waiting:
                    log.info(f"Waiting for Ollama to start at {self.ollama_url} (up to {timeout:.0f}s)")
                    waiting = True
            if self.cancel is not None and self.cancel.wait(2):
                raise Cancelled()
            if self.cancel is None:
                time.sleep(2)

    def _ollama_request(self, endpoint: str, body: dict) -> urllib.request.Request:
        return urllib.request.Request(f"{self.ollama_url}/api/{endpoint}", data=json.dumps(body).encode(),
                                      headers={"Content-Type": "application/json"})

    def _check_cancel(self) -> None:
        if self.cancel is not None and self.cancel.is_set():
            raise Cancelled()

    def _cancellable(self, request: Callable[[], object]):
        """Runs one request; with a cancel event, gives up waiting the moment the event is set."""
        if self.cancel is None:
            return request()
        box: dict = {}

        def run() -> None:
            try:
                box["result"] = request()
            except Exception as e:
                box["error"] = e

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        while worker.is_alive():
            worker.join(0.25)
            self._check_cancel()
        if "error" in box:
            raise box["error"]
        return box["result"]

    def _cache_path(self, key: str) -> Path | None:
        return self.cache / f"{key}.cache" if self.cache else None

    def _remember(self, kind: str, max_tokens: int, prompt: str) -> tuple[str, str | None]:
        """Returns the request's key and its saved reply: from this run's checkpoints first, then the file cache."""
        key = hashlib.sha256(f"{kind}\n{max_tokens}\n{prompt}".encode()).hexdigest()
        saved = self.tasks.get(key) if self.tasks else None
        cached = self._cache_path(key)
        if saved is None and cached and cached.exists():
            saved = cached.read_text(encoding="utf-8")
            if self.tasks:
                self.tasks.begin(key, kind, self.stage)
                self.tasks.done(key, saved, "cache")
        return key, saved

    def _store(self, key: str, reply: str) -> None:
        cached = self._cache_path(key)
        if cached:
            cached.parent.mkdir(parents=True, exist_ok=True)
            cached.write_text(reply, encoding="utf-8")
        if self.tasks:
            self.tasks.done(key, reply, getattr(self._answered, "model", ""))

    def complete(self, prompt: str, max_tokens: int = 16000) -> str:
        key, saved = self._remember("text", max_tokens, prompt)
        if saved is not None:
            return saved
        if self.tasks:
            self.tasks.begin(key, "text", self.stage)
        try:
            text = self._call(prompt, max_tokens, task=key)
        except Exception as e:
            if self.tasks:
                self.tasks.failed(key, e)
            raise
        self._store(key, text)
        return text

    def complete_json(self, prompt: str, schema: type[T], max_tokens: int = 16000,
                      omit: dict[str, tuple[str, ...]] | None = None) -> T:
        """`omit`: fields the caller overwrites, left out of a local model's output (see generation_schema)."""
        kind = schema.__name__
        key, saved = self._remember(kind, max_tokens, prompt)
        if saved is not None:
            return schema.model_validate_json(saved)
        if self.tasks:
            self.tasks.begin(key, kind, self.stage)
        try:
            raw = self._call(prompt, max_tokens, schema=schema, task=key, omit=omit)
            for attempt in range(3):
                try:
                    result = schema.model_validate(extract_json(raw))
                    break
                except (ValueError, ValidationError) as e:
                    if attempt == 2:
                        raise LLMError(f"model did not return valid {kind} JSON: {e}") from e
                    # A reply cut off at the length limit is whole up to its last item. Keeping those is instant and
                    # exact; asking the model to rewrite thousands of tokens is slow and hits the same limit.
                    try:
                        salvaged = salvage_json(raw)
                        if salvaged is not None:
                            result = schema.model_validate(salvaged)
                            log.warning(f"Reply was cut off at the length limit; kept its complete {kind} items")
                            break
                    except ValidationError:
                        pass
                    log.warning(f"Reply was not valid {kind} JSON; asking the model to repair it")
                    raw = self._call(prompts.render("json_repair", error=str(e)[:2000], raw=raw[-20000:]),
                                     max_tokens, schema=schema, task=key, omit=omit)
        except Exception as e:
            if self.tasks:
                self.tasks.failed(key, e)
            raise
        self._store(key, result.model_dump_json(indent=2))
        return result

    def _acquire(self) -> None:
        while not self._slots.acquire(timeout=0.25):
            self._check_cancel()

    def _call(self, prompt: str, max_tokens: int, schema: type[BaseModel] | None = None, task: str | None = None,
              json_mode: bool = False, omit: dict[str, tuple[str, ...]] | None = None) -> str:
        """Sends one request, retrying with exponential backoff (retry_base_seconds, doubling, at most 120 s)
        while every model fails. `schema` asks for JSON matching that model."""
        json_mode = json_mode or schema is not None
        delay, last_error = self.retry_base, None
        for attempt in range(1, self.max_attempts + 1):
            self._acquire()
            try:
                text, error = self._call_remote(prompt, max_tokens)
                last_error = error or last_error
                if text is None and self.local_models:
                    while not self._local.acquire(timeout=0.25):
                        self._check_cancel()
                    try:
                        text, error = self._call_local(prompt, max_tokens, json_mode, schema, omit)
                    finally:
                        self._local.release()
                    last_error = error or last_error
            finally:
                self._slots.release()
            if text is not None:
                return text
            if isinstance(last_error, PromptTooLarge) and not self.remote_available:
                raise last_error
            if self.tasks and task and last_error is not None:
                self.tasks.retrying(task, last_error)
            if attempt < self.max_attempts:
                log.warning(f"{self._in_use()} failed (attempt {attempt}/{self.max_attempts}); retrying the same "
                            f"request in {delay:.0f}s")
                if self.cancel is not None:
                    if self.cancel.wait(delay):
                        raise Cancelled()
                else:
                    time.sleep(delay)
                delay = min(delay * 2, 120)
        raise LLMError(f"{self._in_use()} failed after {self.max_attempts} attempts: {last_error}")

    def _in_use(self) -> str:
        """The models a request is sent to, for log and error messages, e.g. "ollama:qwen3.5:4b"."""
        names = (self.models if self.remote_available else []) + [f"ollama:{m}" for m in self.local_models]
        return names[0] if len(names) == 1 else "Every model (" + ", ".join(names) + ")"

    def _call_remote(self, prompt: str, max_tokens: int) -> tuple[str | None, Exception | None]:
        """Tries each OpenRouter model once. Returns the reply, or None and the last error."""
        last_error = None
        for model in self.models if self.remote_available else []:
            self._check_cancel()
            if self._cooldown.get(model, 0) > time.time():
                last_error = last_error or LLMError(f"{model} is rate limited")
                continue
            started = time.time()
            try:
                resp = self._cancellable(lambda: self.client.chat.completions.create(
                    model=model, messages=[{"role": "user", "content": prompt}], max_tokens=max_tokens,
                    temperature=self.temperature))
            except openai.RateLimitError as e:
                last_error = e
                if self.local_models and _quota_exhausted(e):
                    return self._stop_remote("OpenRouter's daily free-model limit is used up"), e
                self._cooldown[model] = time.time() + COOLDOWN
                log.warning(f"{model}: rate limited; skipping it for {COOLDOWN:.0f}s")
                continue
            except (openai.APITimeoutError, openai.APIConnectionError, openai.InternalServerError) as e:
                last_error = e
                log.warning(f"{model}: {type(e).__name__}")
                continue
            except openai.APIStatusError as e:
                if e.status_code in (401, 402, 403):
                    if not self.local_models:
                        raise LLMError(f"The model provider rejected the request ({e.status_code}): {e.message}") from e
                    reason = "OpenRouter has no credit left" if e.status_code == 402 else \
                        f"OpenRouter rejected the API key ({e.status_code})"
                    return self._stop_remote(reason), e
                last_error = e
                log.warning(f"{model}: HTTP {e.status_code} {e.message[:200]}")
                continue

            choice = resp.choices[0] if resp.choices else None
            text = (choice.message.content or "").strip() if choice else ""
            if not text:
                last_error = LLMError(f"{model} returned an empty reply")
                log.warning(f"{model}: empty reply")
                continue
            if choice.finish_reason == "length":
                log.warning(f"{model}: reply hit max_tokens and may be truncated")
            with self._lock:
                self.calls += 1
            self._answered.model = model
            log.info(f"{model} answered in {time.time() - started:.0f}s")
            return text, None
        return None, last_error

    def _stop_remote(self, reason: str) -> None:
        self.remote_available = False
        log.warning(f"{reason}; using local Ollama models ({', '.join(self.local_models)}) for the rest of this run")
        return None

    def _call_local(self, prompt: str, max_tokens: int, json_mode: bool, schema: type[BaseModel] | None = None,
                    omit: dict[str, tuple[str, ...]] | None = None) -> tuple[str | None, Exception | None]:
        """Tries each local Ollama model once, through Ollama's native API so the context size can be set.

        Every request uses the same num_ctx: a different value makes Ollama reload the model, which costs seconds
        per request. The agents size their batches to fit (prompt_budget), so a prompt is never cut."""
        num_predict = min(max_tokens, self.ollama_max_tokens)
        needed = int(len(prompt) / self.chars_per_token) + num_predict + 512
        if needed > self.ollama_num_ctx:
            # Ollama would silently cut the start of the prompt (the instructions), so do not send it.
            error = PromptTooLarge(f"prompt needs about {needed} tokens of context; OLLAMA_NUM_CTX is "
                                   f"{self.ollama_num_ctx}. Raise OLLAMA_NUM_CTX or OLLAMA_NUM_PREDICT's share of it")
            log.warning(f"Skipping local models: {error}")
            return None, error
        last_error = None
        for model in self.local_models:
            self._check_cancel()
            body = {"model": model, "messages": [{"role": "user", "content": prompt}], "stream": True,
                    "think": self.ollama_think, "keep_alive": self.ollama_keep_alive,
                    "options": {**self.ollama_options, "num_ctx": self.ollama_num_ctx, "num_predict": num_predict}}
            if json_mode:
                # A JSON schema constrains generation to valid output for that model; plain "json" only to JSON.
                body["format"] = (generation_schema(schema, omit) if schema is not None and self.ollama_structured
                                  else "json")
            started = time.time()
            try:
                data = self._cancellable(lambda: self._stream_ollama(self._ollama_request("chat", body)))
                # Same conservative estimate as the size check above (Ollama's prompt_eval_count leaves out tokens it
                # reused from its cache, so it can understate the prompt).
                room = self.ollama_num_ctx - int(len(prompt) / self.chars_per_token) - 512
                if json_mode and data.get("done_reason") == "length" and room > num_predict * 1.2:
                    # A cut-off JSON reply loses items even after repair. The prompt was sized for num_predict, but
                    # most prompts leave more of the context free: ask again with all of it before repairing.
                    log.warning(f"ollama:{model}: reply hit num_predict ({num_predict} tokens); asking again with "
                                f"room for {room} tokens")
                    body["options"]["num_predict"] = room
                    data = self._cancellable(lambda: self._stream_ollama(self._ollama_request("chat", body)))
            except urllib.error.HTTPError as e:
                detail = e.read().decode(errors="replace")[:200]
                hint = f"; run `ollama pull {model}`" if e.code == 404 else ""
                last_error = LLMError(f"ollama:{model} HTTP {e.code} {detail}{hint}")
                log.warning(str(last_error))
                continue
            except (LLMError, json.JSONDecodeError) as e:
                last_error = LLMError(f"ollama:{model}: {e}")
                log.warning(str(last_error))
                continue
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last_error = LLMError(f"Ollama is not reachable at {self.ollama_url} ({getattr(e, 'reason', e)}); "
                                      "is it running?")
                log.warning(str(last_error))
                break
            text = re.sub(r"<think>.*?</think>", "", data["content"], flags=re.S).strip()
            if not text:
                last_error = LLMError(f"ollama:{model} returned an empty reply")
                log.warning(str(last_error))
                continue
            if data.get("done_reason") == "length":
                log.warning(f"ollama:{model}: reply hit num_predict and may be truncated")
            with self._lock:
                self.calls += 1
            self._answered.model = f"ollama:{model}"
            log.info(f"ollama:{model} answered in {time.time() - started:.0f}s "
                     f"({data.get('eval_count', 0)} tokens, {data.get('tokens_per_second', 0):.0f} tokens/s)")
            return text, None
        return None, last_error

    def _stream_ollama(self, request: urllib.request.Request) -> dict:
        """Reads a streamed reply. Leaving the loop closes the connection, which makes Ollama stop generating,
        so a cancelled run does not keep the local model busy."""
        parts: list[str] = []
        done_reason = None
        stats: dict = {}
        with urllib.request.urlopen(request, timeout=self.ollama_timeout) as resp:
            for line in resp:
                if self.cancel is not None and self.cancel.is_set():
                    break
                if not line.strip():
                    continue
                chunk = json.loads(line)
                if "error" in chunk:
                    raise LLMError(f"Ollama error: {chunk['error']}")
                parts.append((chunk.get("message") or {}).get("content") or "")
                if chunk.get("done"):
                    done_reason = chunk.get("done_reason")
                    stats = chunk
                    break
        result = {"content": "".join(parts), "done_reason": done_reason}
        if stats.get("eval_duration"):
            result["eval_count"] = stats.get("eval_count", 0)
            result["tokens_per_second"] = stats["eval_count"] / (stats["eval_duration"] / 1e9)
        return result
