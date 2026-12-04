import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")


def _models() -> list[str]:
    primary = os.environ.get("PRIMARY_MODEL", "google/gemma-4-31b-it:free")
    fallbacks = os.environ.get("FALLBACK_MODEL", "google/gemma-4-26b-a4b-it:free").split(",")
    return list(dict.fromkeys(m.strip() for m in [primary, *fallbacks] if m.strip()))


def _ollama_models() -> list[str]:
    return list(dict.fromkeys(m.strip() for m in os.environ.get("OLLAMA_MODEL", "").split(",") if m.strip()))


def _env(name: str, default, cast=str):
    value = os.environ.get(name, "").strip()
    return cast(value) if value else default


def _flag(value: str) -> bool:
    return value.lower() in ("1", "true", "yes", "on")


def _json(value: str) -> dict:
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise ValueError("OLLAMA_OPTIONS must be a JSON object, e.g. {\"top_k\": 20}")
    return parsed


CACHE_DIR = Path(__file__).resolve().parent.parent / ".cache"


LLM_MODES = {
    "normal": "OpenRouter models first, then the local Ollama model if they fail",
    "ollama": "local Ollama model only, no OpenRouter calls",
}


@dataclass
class Settings:
    # "normal": OpenRouter models with the Ollama fallback. "ollama": Ollama models only.
    llm_mode: str = "normal"
    api_key: str = field(default_factory=lambda: os.environ.get("OPENROUTER_API_KEY", ""))
    models: list[str] = field(default_factory=_models)
    base_url: str = "https://openrouter.ai/api/v1"
    request_timeout: float = 300.0
    # Local Ollama models, used when every OpenRouter model has failed or its quota is used up.
    ollama_models: list[str] = field(default_factory=_ollama_models)
    ollama_url: str = field(default_factory=lambda: os.environ.get("OLLAMA_URL", "http://localhost:11434").rstrip("/"))
    # Every local request uses this one context size: changing it between requests makes Ollama reload the model.
    # Keep model + context inside the GPU's memory (see README: choosing a local model).
    ollama_num_ctx: int = field(default_factory=lambda: _env("OLLAMA_NUM_CTX", 16384, int))
    # Longest reply; it is reserved out of the context, so the prompt gets num_ctx minus this.
    ollama_max_tokens: int = field(default_factory=lambda: _env("OLLAMA_NUM_PREDICT", 4096, int))
    ollama_temperature: float = field(default_factory=lambda: _env("OLLAMA_TEMPERATURE", 0.2, float))
    # Reasoning models (Qwen3, Qwen3.5) spend thousands of tokens thinking before the JSON; off by default.
    ollama_think: bool = field(default_factory=lambda: _env("OLLAMA_THINK", False, _flag))
    # How long Ollama keeps the model loaded between requests.
    ollama_keep_alive: str = field(default_factory=lambda: _env("OLLAMA_KEEP_ALIVE", "30m"))
    # Constrain replies to the expected JSON schema, so invalid JSON (and the repair request it needs) cannot happen.
    ollama_structured: bool = field(default_factory=lambda: _env("OLLAMA_STRUCTURED_OUTPUT", True, _flag))
    # Requests sent to Ollama at the same time; above 1 only helps when OLLAMA_NUM_PARALLEL allows it on the server.
    ollama_parallel: int = field(default_factory=lambda: _env("OLLAMA_PARALLEL", 1, int))
    # Extra Ollama options passed through unchanged, e.g. {"top_k": 20, "repeat_penalty": 1.05}.
    ollama_options: dict = field(default_factory=lambda: _env("OLLAMA_OPTIONS", {}, _json))
    ollama_timeout: float = field(default_factory=lambda: _env("OLLAMA_TIMEOUT", 1800.0, float))
    # Keep Windows from sleeping while a run is in progress (a sleeping laptop pauses a local run for hours).
    keep_awake: bool = field(default_factory=lambda: _env("KEEP_AWAKE", True, _flag))
    max_attempts: int = field(default_factory=lambda: _env("LLM_MAX_ATTEMPTS", 8, int))
    # First wait after every model fails a request; it doubles on each further failure, up to 120 seconds.
    retry_base_seconds: float = field(default_factory=lambda: _env("LLM_RETRY_BASE_SECONDS", 15.0, float))
    # Model requests sent at the same time; free-tier rate limits make more than 3-4 counterproductive.
    parallel_calls: int = field(default_factory=lambda: int(os.environ.get("PARALLEL_CALLS", "3")))
    cache_dir: Path = CACHE_DIR
    # False starts from scratch: no cached replies and a new checkpointed run.
    use_cache: bool = True
    # Checkpoints and job history. PostgreSQL in production; SQLite when DATABASE_URL is not set.
    database_url: str = field(default_factory=lambda: _env("DATABASE_URL", f"sqlite:///{(CACHE_DIR / 'specforge.db').as_posix()}"))
    use_dense: bool = True
    dedup: str = "content"
    chunk_words: int = 220
    chunk_overlap: int = 40
    top_k: int = 6
    max_context_chunks: int = 16
    # Excerpts per requirements-extraction request. A module's retrieved excerpts are split into requests of this
    # size, so a module rich in rules does not produce more requirements than one reply can hold.
    extract_batch: int = field(default_factory=lambda: _env("EXTRACT_BATCH_EXCERPTS", 8, int))
    # Documents up to this size are read in full by the Scope Analyst (~80K tokens); larger sets are digested in parts.
    # With a local model the limit is lowered to what fits its context (agents._room).
    full_context_words: int = 60000
    sweep_batch_words: int = 8000
    # The concise FRD aims at 5-15 pages. FRD.docx is set more compactly until its estimated length fits (nothing is
    # left out); 0 means no limit. When it is condensed, FRD_full.docx keeps the uncondensed layout.
    max_pages: int = 15

    def __post_init__(self) -> None:
        # Without an OpenRouter key there is nothing to choose: every request goes to the local Ollama model.
        if self.ollama_only:
            self.llm_mode = "ollama"

    @property
    def ollama_only(self) -> bool:
        return not self.api_key and bool(self.ollama_models)
