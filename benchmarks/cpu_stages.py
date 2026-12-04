"""Times the CPU-side stages of a run on real inputs: validation, parsing, chunking, index loading, retrieval and
rendering. Model requests are not made; the saved stage outputs of the latest completed run supply the FRD content.

    python benchmarks/cpu_stages.py runs/<job>/inputs [--repeat 5]
"""
import argparse
import os
import statistics
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
# SPECFORGE_ROOT times another copy of the code (e.g. an older version) against this repository's cache and database.
sys.path.insert(0, os.environ.get("SPECFORGE_ROOT", str(REPO)))

from specforge import agents, ingest, render  # noqa: E402
from specforge.config import Settings  # noqa: E402
from specforge.retriever import HybridRetriever  # noqa: E402


def timed(fn, repeat: int):
    times, result = [], None
    for _ in range(repeat):
        start = time.perf_counter()
        result = fn()
        times.append(time.perf_counter() - start)
    return statistics.median(times), result


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("inputs", type=Path)
    p.add_argument("--repeat", type=int, default=5)
    args = p.parse_args()
    from dotenv import dotenv_values
    settings = Settings(llm_mode="ollama", cache_dir=REPO / ".cache",
                        database_url=dotenv_values(REPO / ".env").get("DATABASE_URL") or Settings().database_url)
    files = sorted(args.inputs.iterdir())
    rows = []

    t, collection = timed(lambda: ingest.collect_inputs(files), args.repeat)
    rows.append(("Input validation + hashing", t))
    t, _ = timed(lambda: [ingest._read(i.path) for i in collection.items if i.record.status == "pending"], args.repeat)
    rows.append(("Document parsing", t))
    t, chunks = timed(lambda: ingest.chunk_documents(ingest.collect_inputs(files), settings.chunk_words,
                                                     settings.chunk_overlap), args.repeat)
    rows.append(("Validation + parsing + chunking", t))
    t, retriever = timed(lambda: HybridRetriever(chunks, settings), 1)
    rows.append(("Index load (BM25 build, cached vectors)", t))

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from llm_bench import saved_run  # noqa: E402
    saved = saved_run(settings)
    queries = [[f"{m.name}: {m.description}", *(m.search_queries or [m.name])] for m in saved["ctx3"].modules]
    t, _ = timed(lambda: [retriever.search(q, settings.top_k, settings.max_context_chunks) for q in queries], args.repeat)
    rows.append((f"Retrieval: {len(queries)} module searches (BM25 + dense + RRF)", t))
    t, _ = timed(lambda: [retriever.bm25.get_scores(q.lower().split()) for qs in queries for q in qs], args.repeat)
    rows.append(("  of which BM25 scoring", t))
    t, _ = timed(lambda: agents.near_duplicates(saved["reqs"]), args.repeat)
    rows.append((f"Duplicate detection ({len(saved['reqs'])} requirements)", t))

    import json
    from specforge.models import FRD
    frd_json = max((REPO / "runs").glob("*/output/frd.json"), key=lambda f: f.stat().st_mtime, default=None)
    if frd_json:
        frd = FRD.model_validate_json(frd_json.read_text(encoding="utf-8"))
        cites = {c.id: c.cite() for c in chunks}
        t, (blocks, detail, pages) = timed(lambda: render.fit_blocks(frd, cites, settings.max_pages), args.repeat)
        rows.append((f"Page fitting ({pages:.0f} pages, level {render.LEVELS.index(detail)})", t))
        with tempfile.TemporaryDirectory() as tmp:
            tracemalloc.start()
            t, _ = timed(lambda: render.to_docx(blocks, Path(tmp) / "FRD.docx", detail), 1)
            peak = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
        rows.append((f"Word export (peak Python memory {peak / 2**20:.0f} MiB)", t))
    for name, t in rows:
        print(f"{name:<58} {t * 1000:10.1f} ms")
    print("JSON " + json.dumps({name: t for name, t in rows}))


if __name__ == "__main__":
    main()
