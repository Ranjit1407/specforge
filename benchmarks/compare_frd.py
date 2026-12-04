"""Compares FRDs generated from the same inputs, e.g. by two models or two versions of SpecForge.

    python benchmarks/compare_frd.py INPUTS OUT_DIR [OUT_DIR ...] [--log RUN_LOG ...]

For each output folder it reports:
- coverage: the share of requirement-like source statements (sentences with "shall"/"must"/"will", or lines
  starting with an ID such as FR-001 or BR-002) that the FRD restates somewhere. A statement counts as covered when
  at least 60% of its content words appear in one FRD item: a requirement (with its rules and criteria), an
  assumption, dependency, non-functional requirement, integration, status, business rule, validation, scope line or
  open question.
- valid citations: the share of requirement citations that point to a real passage of the inputs.
- cited requirements: how many requirements cite at least one source passage.
- near-duplicates: requirements that repeat another one almost word for word (agents.near_duplicates).
- size: requirements, business rules, validations, open questions.
- from the run log, when given: wall time, model requests, JSON repair requests and mean tokens/s.

Coverage is a recall proxy, not a quality score: it checks that source statements survive, not that they are
well written. Read the FRDs side by side for that.
"""
import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from specforge.agents import _content_words, near_duplicates  # noqa: E402
from specforge.ingest import chunk_documents, collect_inputs  # noqa: E402
from specforge.models import FRD  # noqa: E402

STATEMENT = re.compile(r"\b(shall|must|will|should|cannot|can not|is required to)\b", re.I)
LABELLED = re.compile(r"^(?:\[Section: [^\]]*\]\s*)?[A-Z]{2,4}-\d{2,4}\b")


def source_statements(inputs: Path) -> list[str]:
    chunks = chunk_documents(collect_inputs([inputs]), 220, 40)
    text = "\n".join(re.sub(r"\[Section: [^\]]*\]", "\n", c.text) for c in chunks)
    sentences = [s.strip() for s in re.split(r"(?<=[.;])\s+|\n+|(?=\b[A-Z]{2,4}-\d{3}\b)", text) if s.strip()]
    found = [s for s in sentences if STATEMENT.search(s) or LABELLED.match(s)]
    return list(dict.fromkeys(s for s in found if len(words_of(s)) >= 3))


FILLER = {"shall", "must", "will", "should", "able", "system", "high", "medium", "low", "allow", "provide", "support"}


def words_of(text: str) -> set[str]:
    """Content words, without ID labels such as "FR-001 [High]:" or modal verbs that every requirement shares."""
    text = re.sub(r"\b[A-Z]{2,4}-\d{2,4}\b|\[(High|Medium|Low)\]", " ", text)
    return {w for w in _content_words(text) if w not in FILLER and not w.isdigit()}


def frd_items(frd: FRD) -> list[str]:
    """Every statement the FRD makes: requirements with their rules and criteria, and the supporting sections."""
    items = [" ".join([r.title, r.description, *r.business_rules, *r.acceptance_criteria]) for r in frd.requirements]
    spec = frd.specification
    for group in (spec.assumptions, spec.dependencies, spec.non_functional, spec.integrations, spec.statuses,
                  spec.ui_guidelines, frd.business_rules, frd.validations, frd.open_questions):
        items += [" ".join(str(v) for v in item.model_dump(exclude={"id", "sources"}).values() if v) for item in group]
    items += frd.context.scope_in + frd.context.scope_out
    return items


def covered(statement: set[str], items: list[set[str]]) -> bool:
    return any(len(statement & r) / len(statement) >= 0.6 for r in items)


def from_log(path: Path) -> dict:
    text = path.read_text(encoding="utf-8", errors="replace")
    speeds = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?) tokens/s", text)]
    took = re.search(r"exit \d+ after (\d+)s", text) or re.search(r"LLM calls, (\d+)s", text)
    return {"wall_s": int(took.group(1)) if took else None,
            "model_requests": len(re.findall(r"answered in", text)),
            "json_repairs": len(re.findall(r"asking the model to repair", text)),
            "tokens_per_s": round(sum(speeds) / len(speeds), 1) if speeds else None}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("inputs", type=Path)
    p.add_argument("outputs", type=Path, nargs="+")
    p.add_argument("--log", type=Path, nargs="*", default=[])
    args = p.parse_args()

    statements = source_statements(args.inputs)
    words = [words_of(s) for s in statements]
    known = {c.id for c in chunk_documents(collect_inputs([args.inputs]), 220, 40)}
    rows = []
    for i, out in enumerate(args.outputs):
        frd = FRD.model_validate_json((out / "frd.json").read_text(encoding="utf-8"))
        reqs = [words_of(item) for item in frd_items(frd)]
        cites = [s for r in frd.requirements for s in r.sources]
        hit = [covered(w, reqs) for w in words]
        row = {"output": str(out), "requirements": len(frd.requirements), "business_rules": len(frd.business_rules),
               "validations": len(frd.validations), "open_questions": len(frd.open_questions),
               "coverage": f"{sum(hit)}/{len(hit)} ({sum(hit) / max(1, len(hit)):.0%})",
               # A run whose requirements cite nothing must not look like one with no invalid citations.
               "cited_requirements": f"{sum(bool(r.sources) for r in frd.requirements)}/{len(frd.requirements)}",
               "valid_citations": f"{sum(c in known for c in cites) / max(1, len(cites)):.0%}"
                                  if known and cites else "none cited",
               "near_duplicates": sum(len(m.drop) for m in near_duplicates(frd.requirements)),
               "missed": [s[:110] for s, h in zip(statements, hit) if not h]}
        if i < len(args.log):
            row.update(from_log(args.log[i]))
        rows.append(row)
    print(json.dumps(rows, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
