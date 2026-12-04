"""Measures local-model throughput on real SpecForge prompts.

Prompts are rebuilt from a checkpointed run (its saved stage outputs and input files), exactly as the agents would send
them, and sent straight to Ollama, bypassing the reply cache. Reports wall time, prompt/output tokens, generation
speed, peak GPU memory and how many items each reply contains once validated.

    python benchmarks/llm_bench.py runs/<job>/inputs --stage consolidate --n 4
    python benchmarks/llm_bench.py runs/<job>/inputs --stage extract --n 3 --full-schema
"""
import argparse
import json
import statistics
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from specforge import agents, llm as llm_module  # noqa: E402
from specforge.config import Settings  # noqa: E402
from specforge.ingest import chunk_documents, collect_inputs  # noqa: E402
from specforge.models import ProjectContext, Requirement, Review, Specification  # noqa: E402
from specforge.retriever import HybridRetriever  # noqa: E402
from specforge.store import COMPLETED, Run, StageRun, open_store  # noqa: E402

STAGES = {  # stage name: (schema, function returning the captured prompts)
    "extract": lambda llm, r, s, d: agents.requirements_extractor(llm, r, s, d["ctx3"]),
    "consolidate": lambda llm, r, s, d: agents.consolidate(llm, d["ctx6"], d["reqs"], d["review"]),
}


def saved_run(settings: Settings) -> dict:
    store = open_store(settings.database_url)
    with store.session() as db:
        run = db.scalars(select(Run).where(Run.status == COMPLETED).order_by(Run.created_at.desc())).first()
        out = {st.stage: st.output for st in db.scalars(select(StageRun).where(StageRun.run_id == run.id))}
    return {"ctx3": ProjectContext.model_validate(out[3]["ctx"]), "spec": Specification.model_validate(out[3]["spec"]),
            "ctx6": ProjectContext.model_validate(out[6]["ctx"]),
            "reqs": [Requirement.model_validate(r) for r in out[8]["reqs"]],
            "review": Review.model_validate(out[7]["review"])}


def capture(stage: str, inputs: Path, settings: Settings) -> tuple[llm_module.LLM, list[tuple[str, type, dict | None]]]:
    """The prompts the agent would send, with the schema of each, without sending them."""
    chunks = chunk_documents(collect_inputs(sorted(inputs.iterdir())), settings.chunk_words, settings.chunk_overlap)
    llm = llm_module.LLM(settings)
    llm.calibrate(agents.format_chunks(chunks))
    captured: list[tuple[str, type, dict | None]] = []
    llm.complete_json = lambda prompt, schema, max_tokens=16000, omit=None: captured.append(
        (prompt, schema, omit)) or schema.model_construct(
        **{k: [] for k, f in schema.model_fields.items() if f.default_factory is list})
    llm.map = lambda fn, items: [fn(i) for i in items]
    try:
        STAGES[stage](llm, HybridRetriever(chunks, settings), settings, saved_run(settings))
    except Exception as e:  # the empty stand-in replies can trip later steps; the prompts are already captured
        if not captured:
            raise RuntimeError(f"no prompts captured for {stage}") from e
    return llm, captured


class GpuPeak:
    def __init__(self):
        self.peak, self._stop = 0, threading.Event()

    def _poll(self):
        while not self._stop.wait(0.5):
            try:
                used = subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                                      capture_output=True, text=True, timeout=5).stdout
                self.peak = max(self.peak, int(used.split()[0]))
            except Exception:
                pass

    def __enter__(self):
        threading.Thread(target=self._poll, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._stop.set()


def send(llm: llm_module.LLM, prompt: str, schema: type, full_schema: bool, omit: dict | None = None) -> dict:
    """One request with the body SpecForge sends (same options, num_ctx and schema format)."""
    fmt = llm_module.strict_schema(schema) if full_schema else llm_module.generation_schema(schema, omit)
    body = {"model": llm.local_models[0], "messages": [{"role": "user", "content": prompt}], "stream": True,
            "think": llm.ollama_think, "keep_alive": llm.ollama_keep_alive, "format": fmt,
            "options": {**llm.ollama_options, "num_ctx": llm.ollama_num_ctx,
                        "num_predict": min(16000, llm.ollama_max_tokens)}}
    started, parts, stats = time.time(), [], {}
    with urllib.request.urlopen(llm._ollama_request("chat", body), timeout=llm.ollama_timeout) as resp:
        for line in resp:
            if line.strip():
                chunk = json.loads(line)
                parts.append((chunk.get("message") or {}).get("content") or "")
                if chunk.get("done"):
                    stats = chunk
    text = "".join(parts)
    try:
        parsed = schema.model_validate(llm_module.extract_json(text))
    except Exception as e:
        # As complete_json does: a reply cut off at the length limit keeps its complete items.
        salvaged = llm_module.salvage_json(text)
        parsed = schema.model_validate(salvaged) if salvaged is not None else None
        if parsed is None:
            return {"wall": time.time() - started, "items": {"invalid": type(e).__name__}, "out_tokens":
                    stats.get("eval_count", 0), "gen_s": stats.get("eval_duration", 0) / 1e9, "prompt_tokens":
                    stats.get("prompt_eval_count", 0), "prompt_s": 0, "done_reason": stats.get("done_reason"),
                    "chars": len(text), "text": text}
    items = {k: len(v) for k, v in parsed.model_dump().items() if isinstance(v, list)}
    return {"wall": time.time() - started, "prompt_tokens": stats.get("prompt_eval_count", 0),
            "prompt_s": stats.get("prompt_eval_duration", 0) / 1e9, "out_tokens": stats.get("eval_count", 0),
            "gen_s": stats.get("eval_duration", 0) / 1e9, "done_reason": stats.get("done_reason"), "items": items,
            "chars": len(text), "text": text}


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("inputs", type=Path, help="folder with the run's input files")
    p.add_argument("--stage", choices=STAGES, default="consolidate")
    p.add_argument("--n", type=int, default=4, help="prompts to send (the first n of the stage)")
    p.add_argument("--parallel", type=int, default=1, help="requests in flight at once")
    p.add_argument("--full-schema", action="store_true", help="require every field, as before generation_schema")
    p.add_argument("--label", default="")
    args = p.parse_args()

    settings = Settings(llm_mode="ollama")
    llm, prompts = capture(args.stage, args.inputs, settings)
    prompts = prompts[:args.n]
    print(f"{args.stage}: {len(prompts)} prompts, avg {statistics.mean(len(q[0]) for q in prompts):,.0f} chars; "
          f"parallel {args.parallel}; {'full' if args.full_schema else 'generation'} schema", flush=True)
    send(llm, "Reply with {}", prompts[0][1], args.full_schema)  # load the model before timing
    with GpuPeak() as gpu, ThreadPoolExecutor(args.parallel) as pool:
        started = time.time()
        results = list(pool.map(lambda q: send(llm, q[0], q[1], args.full_schema, q[2]), prompts))
        wall = time.time() - started
    for r in results:
        print(f"  {r['wall']:6.0f}s  prompt {r['prompt_tokens']:>6} tok ({r['prompt_s']:5.1f}s)  out {r['out_tokens']:>5} tok "
              f"({r['out_tokens'] / max(r['gen_s'], 1e-9):5.1f} tok/s)  {r['done_reason']}  {r['items']}")
    out = sum(r["out_tokens"] for r in results)
    print(f"TOTAL {args.label}: {wall:.0f}s wall for {len(results)} requests, {out} output tokens "
          f"({out / wall:.1f} tok/s overall), peak GPU memory {gpu.peak} MiB")
    print("JSON " + json.dumps({"label": args.label, "stage": args.stage, "parallel": args.parallel,
                                "full_schema": args.full_schema, "wall": wall, "gpu_peak_mib": gpu.peak,
                                "results": results}))


if __name__ == "__main__":
    main()
