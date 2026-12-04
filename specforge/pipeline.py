import hashlib
import json
import logging
import sys
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from datetime import date
from pathlib import Path

from . import __version__, agents, prompts
from .config import Settings
from .ingest import SUPPORTED, InputCollection, chunk_documents, collect_inputs
from .llm import LLM, Cancelled, TaskLog
from .models import (FRD, BusinessRule, DocumentInfo, OpenQuestion, ProjectContext, Requirement, Review, SourceFile,
                     Specification, Summary, ValidationRule)
from .render import LEVELS, build_blocks, fit_blocks, to_docx, to_html, to_markdown
from .retriever import HybridRetriever
from .store import COMPLETED, FAILED, Heartbeat, Store, open_store

log = logging.getLogger(__name__)

STAGES = [
    ("Preparing documents", "Extracting text and indexing every passage"),
    ("Reading the material", "Building an understanding of the full document set"),
    ("Defining scope", "Identifying purpose, scope, user roles, people and modules"),
    ("Capturing specifications", "Assumptions, dependencies, statuses, non-functional, integration and UI requirements"),
    ("Extracting requirements", "Writing testable requirements for each module"),
    ("Checking coverage", "Re-reading passages that no requirement cites yet"),
    ("Quality review", "Finding duplicates, conflicts, vague wording and open questions"),
    ("Refining", "Rewriting flagged requirements against the sources"),
    ("Consolidating", "Merging detailed requirements into capability-level requirements, business rules and validations"),
    ("Writing the document", "Introduction, overview and export"),
]


DEFAULT_AUTHOR = "SpecForge (automated draft)"


class Checkpoints:
    """Runs each pipeline stage at most once per run: a stage completed earlier is restored from the store
    instead of being recomputed. Without a store every stage simply runs."""

    def __init__(self, store: Store | None, run_id: str | None, done: list[int]):
        self.store, self.run_id, self.done = store, run_id, set(done)

    def stage(self, n: int, compute: Callable[[], dict], restore: Callable[[dict], object] = lambda saved: saved):
        """`compute` returns the stage's results as JSON-ready data; `restore` turns saved data into results."""
        if self.store is not None and n in self.done:
            saved = self.store.stage_output(self.run_id, n)
            if saved is not None:
                log.info(f"Stage {n} restored from checkpoint")
                return restore(saved)
        if self.store is None:
            return restore(compute())
        self.store.begin_stage(self.run_id, n, STAGES[n - 1][0])
        started = time.time()
        try:
            output = compute()
        except BaseException as e:
            self.store.fail_stage(self.run_id, n, "stopped by the user" if isinstance(e, Cancelled)
                                  else f"{type(e).__name__}: {e}")
            raise
        self.store.complete_stage(self.run_id, n, output)
        log.debug(f"Stage {n} completed in {time.time() - started:.1f}s")
        return restore(output)


def fingerprint(collection: InputCollection, settings: Settings, title: str | None) -> tuple[str, list[dict]]:
    """SHA-256 of the input files' content and of every setting that changes what the model is asked, so the same
    upload finds its earlier checkpoints and anything that would change the results starts a new run."""
    # Hashes computed while validating the inputs (ingest._check), so no file is read a second time.
    inputs = [{"path": item.record.path, "sha256": item.sha256, "size": item.record.size}
              for item in collection.items if item.record.status == "processed"]
    # Content in processing order, not paths: passage IDs (D1-001...) depend only on that, so the same files uploaded
    # from another folder or under another job id resume the same run.
    identity = {
        "version": __version__, "inputs": [i["sha256"] for i in inputs], "title": title or "",
        "settings": {k: getattr(settings, k) for k in ("dedup", "chunk_words", "chunk_overlap", "top_k",
                                                      "max_context_chunks", "extract_batch", "use_dense", "full_context_words",
                                                      "sweep_batch_words", "llm_mode")},
        "models": settings.ollama_models if settings.llm_mode == "ollama" or not settings.api_key else settings.models,
        "local": [settings.ollama_num_ctx, settings.ollama_max_tokens] if settings.ollama_models else [],
        "prompts": {p.id: p.version for p in prompts.latest("runtime")},
    }
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True, default=str).encode()).hexdigest()
    return digest, inputs


def open_checkpoints(settings: Settings) -> Store | None:
    try:
        return open_store(settings.database_url)
    except Exception as e:
        log.warning(f"Checkpoints are off: the database is not available ({type(e).__name__}: {str(e)[:200]})")
        return None


@contextmanager
def keep_awake(enabled: bool = True):
    """Asks Windows not to sleep while this thread runs a job; the request ends with the block (or the process).
    The display may still turn off. Other systems are left alone."""
    if not enabled or sys.platform != "win32":
        yield
        return
    import ctypes
    es_continuous, es_system_required = 0x80000000, 0x00000001
    kernel32 = ctypes.windll.kernel32
    kernel32.SetThreadExecutionState(es_continuous | es_system_required)
    try:
        yield
    finally:
        kernel32.SetThreadExecutionState(es_continuous)


def build_frd(inputs: list[Path], out_dir: Path, settings: Settings, title: str | None = None,
              cancel: threading.Event | None = None, prepared_by: str | None = None,
              on_run: Callable[[str], None] | None = None) -> FRD:
    """Runs the agent chain. Setting `cancel` stops it at the next step or model request.

    Every stage and model request is checkpointed: running the same inputs again (CLI, re-upload or Resume) skips
    what already completed. `on_run` receives the checkpoint run id once it is known."""
    started = time.time()

    def _stage(n: int) -> None:
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        log.info(f"Stage {n}/{len(STAGES)}: {STAGES[n - 1][0]}", extra={"stage": n})

    collection = collect_inputs(inputs, settings.dedup)
    for record in collection.with_status("skipped", "duplicate", "failed"):
        log.warning(f"{record.status.capitalize()}: {record.path} ({record.reason})")

    _stage(1)
    chunks = chunk_documents(collection, settings.chunk_words, settings.chunk_overlap)
    if not chunks:
        raise ValueError(_nothing_readable(collection))
    log.info(input_summary(collection.records) + f"; {len(chunks)} passages indexed")

    store = open_checkpoints(settings)
    run_id, done = None, []
    if store is not None:
        key, hashed = fingerprint(collection, settings, title)
        run_id, done = store.open_run(key, title=title or "", inputs=hashed, out_dir=str(out_dir),
                                      settings={"llm_mode": settings.llm_mode, "max_pages": settings.max_pages},
                                      fresh=not settings.use_cache)
        if on_run:
            on_run(run_id)
        if done:
            log.info(f"Resuming run {run_id[:8]}: stages {', '.join(map(str, done))} already completed")
    cp = Checkpoints(store, run_id, done)
    try:
        with keep_awake(settings.keep_awake), (Heartbeat(store, run_id) if store is not None else nullcontext()):
            frd = _run_stages(cp, _stage, collection, chunks, out_dir, settings, title, cancel, prepared_by)
    except BaseException as e:
        if store is not None:
            store.finish_run(run_id, FAILED, "stopped by the user" if isinstance(e, Cancelled)
                             else f"{type(e).__name__}: {e}")
        raise
    if store is not None:
        store.finish_run(run_id, COMPLETED)
    log.info(f"Done: {len(frd.requirements)} requirements, {len(frd.business_rules)} business rules, "
             f"{len(frd.validations)} validations, {len(frd.open_questions)} open questions, {cp.llm_calls} LLM calls, {time.time() - started:.0f}s")
    return frd


def _run_stages(cp: Checkpoints, _stage: Callable[[int], None], collection: InputCollection, chunks: list,
                out_dir: Path, settings: Settings, title: str | None, cancel: threading.Event | None,
                prepared_by: str | None) -> FRD:
    llm = LLM(settings, cancel)
    llm.wait_for_ollama()
    llm.calibrate(agents.format_chunks(chunks))
    cp.llm_calls = 0
    if cp.store is not None:
        llm.tasks = TaskLog(cp.store, cp.run_id)
    steps = out_dir / "steps"
    steps.mkdir(parents=True, exist_ok=True)
    known = {c.id for c in chunks}
    retriever: HybridRetriever | None = None

    def search() -> HybridRetriever:
        # The index is only built when a stage that searches actually runs, not for restored stages.
        nonlocal retriever
        if retriever is None:
            retriever = HybridRetriever(chunks, settings)
        return retriever

    def save(name: str, data) -> None:
        (steps / f"{name}.json").write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    def stage(n: int, compute, restore=lambda saved: saved):
        _stage(n)
        llm.stage = n
        return cp.stage(n, compute, restore)

    def dump(items) -> list[dict]:
        return [i.model_dump() for i in items]

    def requirements(saved: list[dict]) -> list[Requirement]:
        return [Requirement.model_validate(r) for r in saved]

    save("0_inputs", [r.model_dump() for r in collection.records])
    cp.stage(1, lambda: {"files": [r.model_dump() for r in collection.records], "passages": len(chunks)})

    material = stage(2, lambda: {"material": agents.document_reader(llm, chunks, settings)})["material"]

    def scope_and_spec() -> dict:
        # Scope and specification both read the whole material and do not depend on each other.
        ctx, spec = llm.map(lambda run: run(), [lambda: agents.scope_analyst(llm, material, title),
                                                lambda: agents.specification_analyst(llm, material, title)])
        return {"ctx": ctx.model_dump(), "spec": spec.model_dump()}

    saved = stage(3, scope_and_spec)
    ctx, spec = ProjectContext.model_validate(saved["ctx"]), Specification.model_validate(saved["spec"])
    log.info(f"{ctx.title}: modules = {', '.join(m.name for m in ctx.modules)}")
    save("1_context", ctx.model_dump())

    stage(4, lambda: {"assumptions": len(spec.assumptions), "dependencies": len(spec.dependencies),
                      "non_functional": len(spec.non_functional), "integrations": len(spec.integrations)})
    log.info(f"{len(spec.assumptions)} assumptions, {len(spec.dependencies)} dependencies, "
             f"{len(spec.non_functional)} non-functional requirements, {len(spec.integrations)} integrations")
    save("2_specification", spec.model_dump())

    reqs = stage(5, lambda: {"reqs": dump(agents.requirements_extractor(llm, search(), settings, ctx))},
                 lambda saved: requirements(saved["reqs"]))

    def coverage() -> dict:
        found = agents.set_aside_out_of_scope(ctx, agents.coverage_sweep(llm, search(), settings, ctx, reqs))
        return {"ctx": ctx.model_dump(), "reqs": dump(agents.number_requirements(ctx, found, known))}

    saved = stage(6, coverage)
    ctx, reqs = ProjectContext.model_validate(saved["ctx"]), requirements(saved["reqs"])
    save("3_extracted", dump(reqs))

    def review_stage() -> dict:
        review = agents.reviewer(llm, ctx, reqs)
        return {"review": review.model_dump(), "reqs": dump(agents.apply_merges(reqs, review))}

    saved = stage(7, review_stage)
    review, reqs = Review.model_validate(saved["review"]), requirements(saved["reqs"])
    log.info(f"{len(review.merges)} merges, {len(review.issues)} issues, {len(review.open_questions)} open questions")
    save("4_review", review.model_dump())

    reqs = stage(8, lambda: {"reqs": dump(agents.refiner(llm, search(), settings, reqs, review, ctx))},
                 lambda saved: requirements(saved["reqs"]))
    save("5_refined", dump(reqs))

    def consolidation() -> dict:
        # The summary describes the consolidated requirements, so it is written after them.
        found, rules, checks, questions = agents.consolidate(llm, ctx, reqs, review)
        summary = agents.writer(llm, ctx, found)
        return {"reqs": dump(found), "rules": dump(rules), "validations": dump(checks), "questions": dump(questions),
                "summary": summary.model_dump()}

    saved = stage(9, consolidation)
    reqs, summary = requirements(saved["reqs"]), Summary.model_validate(saved["summary"])
    rules = [BusinessRule.model_validate(r) for r in saved["rules"]]
    checks = [ValidationRule.model_validate(v) for v in saved["validations"]]
    agents.assign_ids(spec, rules, checks, known)
    save("6_consolidated", {"requirements": dump(reqs), "business_rules": dump(rules), "validations": dump(checks)})

    _stage(10)
    open_questions = agents.collect_open_questions(
        ctx, spec, [OpenQuestion.model_validate(q) for q in saved["questions"]], reqs, known)
    info = DocumentInfo(title=f"{ctx.title}: Functional Requirements Document",
                        prepared_by=(prepared_by or "").strip() or DEFAULT_AUTHOR, date=date.today().isoformat())
    frd = FRD(info=info, context=ctx, summary=summary, specification=spec, requirements=reqs, business_rules=rules,
              validations=checks, open_questions=open_questions,
              sources={r.doc_id: r.path for r in collection.with_status("processed")}, files=collection.records)
    # The document is always rendered again: it is quick, and the author, date or page limit may have changed.
    cp.done.discard(10)
    cp.stage(10, lambda: write_outputs(frd, chunks, out_dir, settings))
    cp.llm_calls = llm.calls
    return frd


def write_outputs(frd: FRD, chunks: list, out_dir: Path, settings: Settings) -> dict:
    cites = {c.id: c.cite() for c in chunks}
    blocks, detail, pages = fit_blocks(frd, cites, settings.max_pages)
    if settings.max_pages and pages > settings.max_pages:
        log.warning(f"The FRD is about {pages:.0f} pages even fully condensed, over the {settings.max_pages}-page limit")
    else:
        log.info(f"The FRD is about {pages:.0f} pages")
    (out_dir / "FRD.md").write_text(to_markdown(blocks), encoding="utf-8")
    to_docx(blocks, out_dir / "FRD.docx", detail)
    full = out_dir / "FRD_full.docx"
    if detail != LEVELS[0]:
        to_docx(build_blocks(frd, cites), full)
    else:
        full.unlink(missing_ok=True)
    (out_dir / "preview.html").write_text(to_html(blocks), encoding="utf-8")
    (out_dir / "frd.json").write_text(frd.model_dump_json(indent=2), encoding="utf-8")
    return {"out_dir": str(out_dir), "pages": round(pages), "full": detail != LEVELS[0],
            "requirements": len(frd.requirements), "business_rules": len(frd.business_rules),
            "validations": len(frd.validations)}


def input_summary(records: list[SourceFile]) -> str:
    counts = {s: sum(r.status == s for r in records) for s in ("processed", "skipped", "duplicate", "failed")}
    labels = {"skipped": "skipped", "duplicate": "duplicate" if counts["duplicate"] == 1 else "duplicates", "failed": "failed"}
    parts = [f"{counts['processed']} processed"] + [f"{counts[s]} {label}" for s, label in labels.items() if counts[s]]
    return f"{len(records)} files: " + ", ".join(parts)


def _nothing_readable(collection: InputCollection) -> str:
    problems = collection.with_status("failed")
    if not problems:
        skipped = len(collection.with_status("skipped"))
        found = f" {skipped} unsupported file(s) were skipped." if skipped else ""
        return f"No supported documents found ({', '.join(SUPPORTED)}).{found}"
    listed = "; ".join(f"{r.path} ({r.reason})" for r in problems[:10])
    more = f"; and {len(problems) - 10} more" if len(problems) > 10 else ""
    return f"None of the documents could be read: {listed}{more}."
