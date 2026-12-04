"""Runs the last two stages (consolidation, then the document) on a completed run's saved stage outputs.

Lets a template or consolidation change be tried on real data without repeating stages 1-8: the run's checkpoints
supply the scope, specification, review and refined requirements, exactly as stage 9 would receive them.

    python benchmarks/consolidate_saved_run.py runs/<job>/inputs output/<folder> [--run <run id prefix>]
"""
import argparse
import logging
import sys
import time
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from specforge import agents  # noqa: E402
from specforge.config import Settings  # noqa: E402
from specforge.ingest import chunk_documents, collect_inputs  # noqa: E402
from specforge.llm import LLM  # noqa: E402
from specforge.models import FRD, DocumentInfo, ProjectContext, Requirement, Review, Specification  # noqa: E402
from specforge.pipeline import write_outputs  # noqa: E402
from specforge.store import COMPLETED, Run, StageRun, open_store  # noqa: E402


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("inputs", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--run", default="", help="run id prefix (default: the latest completed run)")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    settings = Settings(llm_mode="ollama")
    with open_store(settings.database_url).session() as db:
        runs = db.scalars(select(Run).where(Run.status == COMPLETED).order_by(Run.created_at.desc()))
        run = next(r for r in runs if r.id.startswith(args.run))
        out = {st.stage: st.output for st in db.scalars(select(StageRun).where(StageRun.run_id == run.id))}
    ctx, spec = ProjectContext.model_validate(out[6]["ctx"]), Specification.model_validate(out[3]["spec"])
    review = Review.model_validate(out[7]["review"])
    reqs = [Requirement.model_validate(r) for r in out[8]["reqs"]]
    collection = collect_inputs(sorted(args.inputs.iterdir()))
    chunks = chunk_documents(collection, settings.chunk_words, settings.chunk_overlap)
    known = {c.id for c in chunks}
    logging.info(f"Run {run.id[:8]}: {len(reqs)} refined requirements, {len(review.open_questions)} review questions")

    llm = LLM(settings)
    llm.calibrate(agents.format_chunks(chunks))
    started = time.time()
    found, rules, checks, questions = agents.consolidate(llm, ctx, reqs, review)
    consolidated = time.time() - started
    summary = agents.writer(llm, ctx, found)
    agents.assign_ids(spec, rules, checks, known)
    frd = FRD(info=DocumentInfo(title=f"{ctx.title}: Functional Requirements Document", prepared_by="SpecForge",
                                date=date.today().isoformat()),
              context=ctx, summary=summary, specification=spec, requirements=found, business_rules=rules,
              validations=checks, open_questions=agents.collect_open_questions(ctx, spec, questions, found, known),
              sources={r.doc_id: r.path for r in collection.with_status("processed")}, files=collection.records)
    args.out.mkdir(parents=True, exist_ok=True)
    result = write_outputs(frd, chunks, args.out, settings)
    logging.info(f"Consolidation took {consolidated / 60:.1f} min and {llm.calls} model requests; "
                 f"{len(frd.open_questions)} open questions; {result}")


if __name__ == "__main__":
    main()
