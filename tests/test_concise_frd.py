"""The concise FRD: consolidation keeps everything traceable and nothing is lost; the document has nine sections."""
import json
import re

from specforge import agents
from specforge.llm import LLM
from specforge.models import (FRD, DocumentInfo, Module, OpenQuestion, ProjectContext, Requirement, Review,
                              Specification, Summary)
from specforge.render import _ranges, build_blocks, fit_blocks, to_markdown


def _detailed() -> tuple[ProjectContext, list[Requirement]]:
    ctx = ProjectContext(title="Payments", purpose="Process payment messages",
                         modules=[Module(name="Addresses", description="postal address data"), Module(name="Amounts")])
    reqs = [
        Requirement(id="FR-001", module="Addresses", title="Validate street name", sources=["D1-001"],
                    description="The system shall validate Street Name.", business_rules=["Street Name max 70 characters"]),
        Requirement(id="FR-002", module="Addresses", title="Validate town name", sources=["D1-002"], priority="High",
                    priority_basis="Mandatory (row 12)", description="The system shall validate Town Name.",
                    business_rules=["Town Name max 35 characters"], notes=["Two sources give different lengths."]),
        Requirement(id="FR-003", module="Addresses", title="Store care-of line", sources=["D1-007"],
                    description="The system shall store the care-of line.", business_rules=["Care Of is optional"]),
        Requirement(id="FR-004", module="Amounts", title="Validate currency", sources=["D1-010"],
                    description="The system shall accept USD only.", business_rules=["Currency must be USD"]),
    ]
    return ctx, reqs


def _consolidate(settings, fake_model, reply):
    fake_model.reply = lambda prompt, schema: json.dumps(reply(re.findall(r'"id": "(R\d+)"', prompt), prompt))
    ctx, reqs = _detailed()
    review = Review(open_questions=[OpenQuestion(question="Is Town Name mandatory?", related_requirements=["FR-002"]),
                                    OpenQuestion(question="Who maintains the code lists?")])
    return ctx, reqs, agents.consolidate(LLM(settings), ctx, reqs, review)


def test_consolidated_items_cite_exactly_the_sources_of_what_they_cover(settings, fake_model):
    def reply(local, prompt):
        if 'module "Amounts"' in prompt:
            return {"requirements": [{"title": "Accept USD", "description": "The system shall accept USD only.",
                                      "covers": ["R1"]}], "validations": [{"check": "Currency is USD", "covers": ["R1"]}]}
        return {"requirements": [{"title": "Validate postal address", "description": "The system shall validate it.",
                                  "covers": ["R1", "R2"]}],
                "business_rules": [{"rule": "Maximum lengths: Street Name 70, Town Name 35", "covers": ["R1", "r2"]}],
                "open_questions": [{"question": "Which length applies to Town Name?", "covers": ["R2"]}]}

    ctx, reqs, (found, rules, checks, questions) = _consolidate(settings, fake_model, reply)
    address = found[0]
    assert address.id == "FR-001" and address.sources == ["D1-001", "D1-002"]
    # The priority is the highest one the covered requirements state, with its basis; never the model's guess.
    assert (address.priority, address.priority_basis) == ("High", "Mandatory (row 12)")
    # FR-003 was covered by no capability, so it is kept as written instead of being lost.
    assert found[1].title == "Store care-of line" and found[1].sources == ["D1-007"]
    assert [r.id for r in found] == ["FR-001", "FR-002", "FR-003"] and found[2].module == "Amounts"
    merged_rule = next(r for r in rules if r.rule.startswith("Maximum lengths"))
    assert merged_rule.sources == ["D1-001", "D1-002"] and merged_rule.requirements == ["FR-001"]
    # FR-003's rule was not carried over by the model, so it is kept word for word.
    assert any(r.rule == "Care Of is optional" and r.requirements == ["FR-002"] for r in rules)
    # FR-004's only rule became a validation, so it is not repeated as a business rule.
    assert not any(r.rule == "Currency must be USD" for r in rules) and checks[0].sources == ["D1-010"]
    texts = [q.question for q in questions]
    assert "Who maintains the code lists?" in texts  # a general question passes through
    assert "Which length applies to Town Name?" in texts
    # FR-002's earlier question and note were covered by the merged question, so they are not asked again.
    assert "Is Town Name mandatory?" not in texts and not any("different lengths" in t for t in texts)


def test_items_that_cover_nothing_are_discarded_and_uncovered_questions_kept(settings, fake_model):
    def reply(local, prompt):
        return {"requirements": [{"title": "Invented capability", "description": "The system shall fly.", "covers": []}],
                "business_rules": [{"rule": "Invented rule", "covers": ["R99"]}]}

    ctx, reqs, (found, rules, checks, questions) = _consolidate(settings, fake_model, reply)
    assert [r.title for r in found] == [r.title for r in reqs]  # every detailed requirement kept as written
    assert not any("Invented" in r.title for r in found) and not any("Invented" in r.rule for r in rules)
    assert {r.rule for r in rules} == {rule for r in reqs for rule in r.business_rules}
    texts = [q.question for q in questions]
    assert "Is Town Name mandatory?" in texts and "Validate town name: Two sources give different lengths." in texts


def test_large_modules_are_split_into_even_batches_within_the_context(tmp_path, settings, fake_model):
    settings.ollama_num_ctx, settings.ollama_max_tokens = 8192, 1024
    ctx = ProjectContext(title="Large", purpose="p", modules=[Module(name="Core")])
    reqs = [Requirement(id=f"FR-{i:03d}", module="Core", title=f"Validate element {i}", sources=[f"D1-{i:03d}"],
                        description=f"The system shall validate element {i} against its rule of {i} characters.")
            for i in range(1, 101)]
    llm = LLM(settings)
    found, rules, checks, _ = agents.consolidate(llm, ctx, reqs, Review())
    sizes = [len(re.findall(r'"id": "R\d+"', p)) for p in fake_model.calls]
    assert sum(sizes) == 100 and max(sizes) <= agents.CONSOLIDATE_BATCH and max(sizes) - min(sizes) <= 2
    assert max(map(len, fake_model.calls)) <= llm.prompt_budget()
    # Each batch's capability cites the excerpts of the requirements it covers.
    assert {s for r in found for s in r.sources} == {f"D1-{i:03d}" for i in range(1, 101)}


def test_ranges_compress_consecutive_ids():
    assert _ranges(["D1-003", "D1-001", "D1-002", "D1-007", "D2-010", "D2-011"]) == "D1-001–003, D1-007, D2-010–011"
    assert _ranges(["FR-001", "FR-002", "X"]) == "FR-001–002, X"


def test_the_document_has_the_nine_sections_and_states_items_once():
    ctx, reqs = _detailed()
    frd = FRD(info=DocumentInfo(title="Payments: FRD", date="2026-11-14"), context=ctx,
              summary=Summary(objective="Validate payments.", overview="One message flow."),
              specification=Specification(), requirements=reqs, open_questions=[], sources={"D1": "spec.xlsx"})
    blocks = build_blocks(frd, {})
    sections = [b.text for b in blocks if b.kind == "heading" and b.level == 1]
    assert sections == ["1. Introduction", "2. Purpose and Scope", "3. System Overview", "4. Functional Requirements",
                        "5. Business Rules", "6. Validation and Exception Handling",
                        "7. Input and Output Specifications", "8. Assumptions and Dependencies", "9. Open Questions"]
    text = to_markdown(blocks)
    assert text.count("The system shall validate Street Name.") == 1
    _, _, pages = fit_blocks(frd, {}, 15)
    assert pages <= 15
