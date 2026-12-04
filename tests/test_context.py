"""Context management: section-aware chunking, prompts that fit the local context, hierarchical summaries,
project context in every retrieval-based prompt, and duplicate detection."""

import json

from conftest import EXTRACT, SCOPE
from specforge import agents
from specforge.ingest import _split, _split_sections, chunk_documents, collect_inputs
from specforge.llm import LLM, generation_schema, strict_schema
from specforge.models import ProjectContext, Requirement, RequirementList, Review, Specification
from specforge.pipeline import build_frd

SECTIONED = """# Billing

## Invoices

The system shall issue an invoice when an order ships. Invoices are due in 30 days.

## Refunds

A finance user can refund a paid invoice within 90 days.

# Ordering

A clerk shall create orders for registered customers."""


def test_chunks_keep_their_section_and_never_cross_sections():
    pieces = _split_sections(SECTIONED, size=12, overlap=2)
    assert pieces[0].startswith("[Section: Billing > Invoices]")
    assert any(p.startswith("[Section: Billing > Refunds]") for p in pieces)
    assert any(p.startswith("[Section: Ordering]") for p in pieces)
    # No passage mixes the end of one section with unlabelled text from the next.
    assert not any("refund" in p.lower() and "[Section: Billing > Refunds]" not in p for p in pieces)


def test_small_sections_share_a_passage_with_their_labels():
    pieces = _split_sections(SECTIONED, size=200, overlap=20)
    assert len(pieces) == 1
    assert pieces[0].count("[Section:") == 3


def test_text_without_headings_is_split_as_before(tmp_path):
    text = "\n\n".join(" ".join(f"w{p}x{i}" for i in range(90)) for p in range(8))
    (tmp_path / "plain.txt").write_text(text, encoding="utf-8")
    chunks = chunk_documents(collect_inputs([tmp_path]), 220, 40)
    assert [c.text for c in chunks] == _split(text, 220, 40)


def test_near_duplicates_are_merged_without_the_model():
    reqs = [Requirement(id="FR-001", title="Create order", description="The clerk shall create an order for a customer."),
            Requirement(id="FR-002", title="Create an order", description="The clerk shall create an order for a customer."),
            Requirement(id="FR-003", title="Issue invoice", description="The system shall invoice shipped orders.")]
    merges = agents.near_duplicates(reqs)
    assert len(merges) == 1 and merges[0].keep == "FR-001" and merges[0].drop == ["FR-002"]


def test_large_documents_fit_the_local_context(tmp_path, settings, fake_model):
    # A small context window and ~9,000 words of input: the material must be read in parts and the notes merged.
    settings.ollama_num_ctx, settings.ollama_max_tokens = 6144, 1024
    docs = tmp_path / "big"
    docs.mkdir()
    for n in range(6):
        sections = "\n\n".join(f"## Rule {n}.{i}\n\nThe system shall apply rule {n}.{i} to every order. " * 12
                               for i in range(8))
        (docs / f"spec{n}.md").write_text(f"# Spec {n}\n\n{sections}", encoding="utf-8")
    original = fake_model.reply

    def wordy(prompt, schema):
        # Long notes per part, so that the notes together exceed the analysts' context and must be merged.
        if schema is None and "merging notes" not in prompt:
            return "Notes [D1-001] " + "The system shall apply the rule to every order. " * 70
        return original(prompt, schema)

    fake_model.reply = wordy
    build_frd([docs], tmp_path / "out", settings)
    budget = LLM(settings).prompt_budget()
    assert max(len(p) for p in fake_model.calls) <= budget
    assert any("merging notes" in p for p in fake_model.calls), "notes were not consolidated"


def test_retrieval_prompts_carry_the_project_context(docs, settings, fake_model, tmp_path):
    build_frd([docs], tmp_path / "out", settings)
    extraction = [p for p in fake_model.calls if EXTRACT in p]
    assert extraction and all("PROJECT CONTEXT: Order Desk" in p and "Purpose: Manage orders" in p for p in extraction)


def test_requirements_differing_in_a_value_or_negation_are_kept():
    reqs = [Requirement(id="FR-001", title="Flag late jobs", description="The system shall flag jobs late by 30 minutes."),
            Requirement(id="FR-002", title="Flag late jobs", description="The system shall flag jobs late by 60 minutes."),
            Requirement(id="FR-003", title="Delete records", description="Managers can delete completed service records."),
            Requirement(id="FR-004", title="Delete records", description="Managers cannot delete completed service records.")]
    assert agents.near_duplicates(reqs) == []


def test_table_like_documents_fit_the_local_context(tmp_path, settings, fake_model):
    # Spreadsheet rows have about twice as many characters per word as prose; batches must still fit.
    settings.ollama_num_ctx, settings.ollama_max_tokens = 6144, 1024
    docs = tmp_path / "sheets"
    docs.mkdir()
    rows = "\n\n".join(f"Elements, row {i}: XMLTag: <CdtTrfTxInf><PmtId><EndToEndId>; ISOName: "
                       f"FIToFICstmrCdtTrfV13.CreditTransferTransactionInformation{i}; Usage: Mandatory; "
                       f"FedNowRule: FNR-{i:04d} shall be validated" for i in range(400))
    (docs / "spec.txt").write_text(rows, encoding="utf-8")
    original = fake_model.reply
    fake_model.reply = lambda p, s: ("Notes [D1-001] " + "Rule text. " * 300) if s is None else original(p, s)
    build_frd([docs], tmp_path / "out", settings)
    budget = LLM(settings).prompt_budget()
    assert max(len(p) for p in fake_model.calls) <= budget


def test_structured_output_requires_every_field():
    # Optional fields let a small model skip them under Ollama's grammar; citations must always be written.
    schema = strict_schema(RequirementList)
    req = schema["$defs"]["Requirement"]
    assert set(req["required"]) == set(req["properties"]) and "sources" in req["required"]
    assert schema["required"] == ["requirements"]


def test_structured_output_writes_citations_last():
    # Ollama's grammar fixes the field order; citations come after the requirement, as in the prompts' examples.
    assert list(strict_schema(RequirementList)["$defs"]["Requirement"]["properties"])[-1] == "sources"


def test_generation_schema_leaves_out_only_fields_the_pipeline_overwrites():
    schema = generation_schema(RequirementList, {"Requirement": ("id", "module", "notes")})
    req = schema["$defs"]["Requirement"]
    assert not {"id", "module", "notes"} & set(req["properties"])
    assert set(req["required"]) == set(req["properties"]) and list(req["properties"])[-1] == "sources"
    # Identifiers that are always renumbered are dropped for every schema; other classes keep theirs.
    assert "id" not in generation_schema(Specification)["$defs"]["Assumption"]["properties"]
    assert "id" in generation_schema(RequirementList)["$defs"]["Requirement"]["properties"]
    # A reply written to the smaller schema still validates, with the defaults filled in.
    parsed = RequirementList.model_validate({"requirements": [{"title": "t", "description": "d"}]})
    assert parsed.requirements[0].id == "" and parsed.requirements[0].notes == []


def test_a_truncated_json_reply_is_asked_again_with_the_free_context(settings, monkeypatch):
    settings.ollama_num_ctx, settings.ollama_max_tokens = 16384, 1024
    sent = []

    def stream(self, request):
        body = json.loads(request.data)
        sent.append(body["options"]["num_predict"])
        if len(sent) == 1:
            return {"content": '{"requirements": [{"title": "Cut', "done_reason": "length"}
        return {"content": '{"requirements": [{"title": "Whole", "description": "The system shall x."}]}',
                "done_reason": "stop"}

    monkeypatch.setattr(LLM, "_stream_ollama", stream)
    result = LLM(settings).complete_json("short prompt", RequirementList, max_tokens=1024)
    assert result.requirements[0].title == "Whole"
    assert sent[0] == 1024 and sent[1] > 1024 * 1.2 and sent[1] + 512 <= settings.ollama_num_ctx


def test_same_title_copies_merge_into_the_more_detailed_one():
    reqs = [Requirement(id="FR-001", title="View and download final invoice",
                        description="Customers shall be able to view and download their final invoice."),
            Requirement(id="FR-002", title="View and download final invoice",
                        description="The system shall allow customers to view and download their final invoice "
                                    "with labour, parts, taxes, discounts and the total amount."),
            Requirement(id="FR-003", title="View and download final invoice",
                        description="Customers shall be able to view and download their final invoice within 30 days.")]
    merges = agents.near_duplicates(reqs)
    # FR-003 states a value the others do not, so it is a different rule.
    assert [(m.keep, m.drop) for m in merges] == [("FR-002", ["FR-001"])]


def test_notes_written_by_the_extractor_do_not_become_open_questions(docs, settings, fake_model, tmp_path):
    reply = fake_model.reply

    def with_notes(prompt, schema):
        text = reply(prompt, schema)
        if EXTRACT in prompt:
            data = json.loads(text)
            for r in data["requirements"]:
                r["notes"] = ["FR-100 states: 'quoted source text'"]
            text = json.dumps(data)
        return text

    fake_model.reply = with_notes
    frd = build_frd([docs], tmp_path / "out", settings)
    assert any(EXTRACT in c for c in fake_model.calls) and frd.requirements
    assert not any("quoted source text" in q.question for q in frd.open_questions)


def test_requirements_matching_out_of_scope_items_become_open_questions():
    ctx = ProjectContext(title="Workshop", purpose="Run a vehicle workshop", modules=[{"name": "Service"}],
                         scope_out=["Predictive maintenance needs based on history/mileage (FE-201)", "Mobile app"])
    reqs = [Requirement(id="FR-001", title="Predictive maintenance needs", sources=["D3-001"],
                        description="The system shall predict vehicle maintenance needs based on service history "
                                    "and mileage."),
            # "Mobile app" has too few words to match reliably, so a requirement mentioning it is kept.
            Requirement(id="FR-002", title="Push reminders", description="The system shall send reminders to the mobile app."),
            Requirement(id="FR-003", title="Record mileage", description="The advisor shall record the vehicle mileage.")]
    kept = agents.set_aside_out_of_scope(ctx, reqs)
    assert [r.id for r in kept] == ["FR-002", "FR-003"]
    assert len(ctx.open_questions) == 1 and "out-of-scope" in ctx.open_questions[0].question
    assert ctx.open_questions[0].sources == ["D3-001"]


def test_rephrased_copies_from_two_modules_are_merged_but_neighbours_are_not():
    reqs = [Requirement(id="FR-001", title="Create additional-work request",
                        description="The system shall allow service advisors to submit additional-work requests with "
                                    "description, estimated cost, and reason."),
            Requirement(id="FR-002", title="System allows additional work requests",
                        description="Service advisors shall be able to submit additional-work requests with "
                                    "description, estimated cost, and reason."),
            Requirement(id="FR-003", title="Create final invoice",
                        description="The billing team shall create a final invoice with labor, parts, taxes and discounts."),
            Requirement(id="FR-004", title="View and download final invoice",
                        description="Customers shall be able to view and download their final invoice.")]
    assert [(m.keep, m.drop) for m in agents.near_duplicates(reqs)] == [("FR-001", ["FR-002"])]


def test_prompt_sizes_follow_the_measured_characters_per_token(settings, monkeypatch):
    # A spreadsheet of codes and XPaths tokenizes at ~2.3 characters per token, not 3: budgets must shrink to match.
    class Reply:
        def __init__(self, body):
            self.body = body
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return self.body

    sent = {}

    def urlopen(request, timeout=None):
        sent.update(json.loads(request.data))
        return Reply(json.dumps({"prompt_eval_count": int(len(sent["prompt"]) / 2.3)}).encode())

    monkeypatch.setattr("specforge.llm.urllib.request.urlopen", urlopen)
    client = LLM(settings)
    before = client.prompt_budget()
    client.calibrate("pacs.008 /Document/FIToFICstmrCdtTrf/GrpHdr/MsgId Max35Text [1..1] " * 2000)
    assert sent["options"]["num_predict"] == 1 and sent["options"]["num_ctx"] == settings.ollama_num_ctx
    assert abs(client.chars_per_token - 2.3 * 0.95) < 0.05
    assert client.prompt_budget() < before * 0.8


def test_notes_too_large_for_one_prompt_are_analysed_in_batches(settings, fake_model):
    # Notes that no longer shrink when merged must still all be read: the analysts run once per batch and their
    # results are merged, instead of failing with a prompt that does not fit.
    settings.ollama_num_ctx, settings.ollama_max_tokens = 6144, 1024
    note = "Payment rules [D1-001] " + "The agent identifier must be nine digits. " * 160
    material = "NOTES FROM READING THE SOURCE DOCUMENTS:\n" + "\n\n".join(
        f"--- Notes on parts 5.{i} ---\n{note}" for i in range(1, 5))
    llm = LLM(settings)
    ctx = agents.scope_analyst(llm, material, None)
    spec = agents.specification_analyst(llm, material, None)
    scope_calls = [c for c in fake_model.calls if SCOPE in c]
    assert len(scope_calls) > 1 and all("--- Notes on parts" in c for c in scope_calls)
    assert sum(c.count("--- Notes on parts") for c in scope_calls) == 4  # every note read exactly once
    assert [m.name for m in ctx.modules] == ["Ordering", "Billing"]  # merged without duplicates
    assert len(spec.assumptions) == 1


def test_extraction_prompts_fit_even_with_dozens_of_modules(tmp_path, settings, fake_model):
    # Batched scope analysis of a large workbook produced 29 modules and long scope lists; the extractor's prompt
    # (16 excerpts + project context) then exceeded the context window and the run failed.
    from specforge.models import Module, ProjectContext
    from specforge.retriever import HybridRetriever
    settings.ollama_num_ctx, settings.ollama_max_tokens = 8192, 1024
    docs = tmp_path / "wide"
    docs.mkdir()
    (docs / "spec.md").write_text("\n\n".join(f"## Element {i}\n\n" + f"Element {i} shall carry value {i}. " * 40
                                              for i in range(40)), encoding="utf-8")
    chunks = chunk_documents(collect_inputs([docs]), 220, 40)
    ctx = ProjectContext(title="Wide", purpose="Many modules", scope_in=[f"Scope item {i} " * 8 for i in range(40)],
                         modules=[Module(name=f"Module {i}", description="Handles element data " * 12)
                                  for i in range(30)])
    llm = LLM(settings)
    agents.requirements_extractor(llm, HybridRetriever(chunks, settings), settings, ctx)
    extract = [c for c in fake_model.calls if EXTRACT in c]
    assert len(extract) == 30 and max(map(len, extract)) <= llm.prompt_budget()
    assert len(agents.project_context(ctx)) <= agents.PROJECT_CONTEXT_CHARS


def test_a_module_with_many_excerpts_is_extracted_in_parts(tmp_path, settings, fake_model):
    # 16 dense excerpts can hold more requirements than one 6K-token reply: they are extracted a few at a time.
    from specforge.models import Module, ProjectContext
    from specforge.retriever import HybridRetriever
    settings.extract_batch = 4
    docs = tmp_path / "rich"
    docs.mkdir()
    (docs / "spec.md").write_text("\n\n".join(f"## Rule {i}\n\n" + f"The order rule {i} shall apply. " * 40
                                              for i in range(20)), encoding="utf-8")
    chunks = chunk_documents(collect_inputs([docs]), 220, 40)
    ctx = ProjectContext(title="Rich", purpose="p", modules=[Module(name="Ordering", description="order rules")])
    retriever = HybridRetriever(chunks, settings)
    ranked = retriever.search(["Ordering: order rules", "Ordering"], settings.top_k, settings.max_context_chunks)
    reqs = agents.requirements_extractor(LLM(settings), retriever, settings, ctx)
    calls = [c for c in fake_model.calls if EXTRACT in c]
    assert len(ranked) > 4 and len(calls) == -(-len(ranked) // 4)
    assert reqs and all(r.module == "Ordering" for r in reqs)


def _large_project(tmp_path, settings):
    """A project with hundreds of requirements and dozens of roles, on a small context window."""
    from specforge.models import Module, ProjectContext, UserRole
    from specforge.retriever import HybridRetriever
    settings.ollama_num_ctx, settings.ollama_max_tokens = 8192, 1024
    docs = tmp_path / "large"
    docs.mkdir()
    (docs / "spec.md").write_text("\n\n".join(f"## Element {i}\n\n" + f"Element {i} shall carry value {i}. " * 40
                                              for i in range(30)), encoding="utf-8")
    chunks = chunk_documents(collect_inputs([docs]), 220, 40)
    ctx = ProjectContext(title="Large", purpose="Many requirements", modules=[Module(name="Core")],
                         roles=[UserRole(role=f"Role {i}", description="Handles the element data " * 6) for i in range(30)])
    reqs = [Requirement(id=f"FR-{i:03d}", module="Core", title=f"Validate message element number {i} against its rule",
                        description=f"The system shall validate element {i} of every message against its rule.")
            for i in range(1, 601)]
    return ctx, reqs, HybridRetriever(chunks, settings), LLM(settings)


def test_the_coverage_sweep_fits_with_hundreds_of_requirements(tmp_path, settings, fake_model):
    # 616 requirements: even their titles exceeded the context window, and the run failed at step 6.
    ctx, reqs, retriever, llm = _large_project(tmp_path, settings)
    agents.coverage_sweep(llm, retriever, settings, ctx, reqs)
    assert fake_model.calls and max(map(len, fake_model.calls)) <= llm.prompt_budget()
    # Each batch is shown the existing requirements closest to its passages.
    first = next(c for c in fake_model.calls if "Element 0 shall" in c)
    assert "element number 1 against" in first or "- [Core]" in first


def test_the_summary_and_consolidation_prompts_fit_with_hundreds_of_requirements(tmp_path, settings, fake_model):
    ctx, reqs, retriever, llm = _large_project(tmp_path, settings)
    agents.writer(llm, ctx, reqs)
    agents.consolidate(llm, ctx, reqs, Review())
    assert len(fake_model.calls) > 1 and max(map(len, fake_model.calls)) <= llm.prompt_budget()


def test_citations_copied_with_brackets_are_kept():
    assert agents.known_sources(["[D1-004]", "D1-004", " D1-005 ", "D9-999"], {"D1-004", "D1-005"}) == ["D1-004", "D1-005"]


def test_a_cut_off_list_keeps_its_complete_items_without_another_request(settings, fake_model):
    whole = '{"title": "One {brace} \\"quoted\\"", "description": "The system shall x.", "sources": ["D1-001"]}'
    fake_model.reply = lambda prompt, schema: '{"requirements": [' + whole + ", " + whole + ', {"title": "Cut off, mid'
    result = LLM(settings).complete_json("short prompt", RequirementList)
    assert len(result.requirements) == 2 and result.requirements[1].sources == ["D1-001"]
    assert len(fake_model.calls) == 1


def test_a_reply_with_no_complete_item_is_still_repaired(settings, fake_model):
    replies = iter(['{"requirements": [{"title": "Cut', '{"requirements": []}'])
    fake_model.reply = lambda prompt, schema: next(replies)
    assert LLM(settings).complete_json("short prompt", RequirementList).requirements == []
    assert len(fake_model.calls) == 2



def test_a_local_run_waits_for_ollama_to_start_instead_of_failing(settings, monkeypatch):
    # Right after a reboot the job can start before Ollama's server: its first requests failed as retried attempts.
    import urllib.error
    from specforge import llm as llm_module
    answers = iter([urllib.error.URLError("refused"), urllib.error.URLError("refused"), None])

    class Up:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def urlopen(url, timeout):
        answer = next(answers)
        if answer is not None:
            raise answer
        return Up()

    monkeypatch.setattr(llm_module.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(llm_module.time, "sleep", lambda s: None)
    LLM(settings).wait_for_ollama(timeout=60)
    assert next(answers, "done") == "done"  # it asked until Ollama answered, then returned
