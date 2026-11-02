"""The agent chain:

Document Reader -> Scope Analyst -> Specification Analyst -> Requirements Extractor (per module)
-> Coverage Sweep -> Reviewer -> Refiner -> Access Analyst -> Use Case Writer -> Writer.

Nothing here is domain-specific: modules, roles and search queries are all derived from the uploaded documents.
The prompt texts live in prompts/runtime/ (see specforge/prompts.py).
"""
import json
import logging
import re
import unicodedata
from collections.abc import Callable

from . import prompts
from .config import Settings
from .ingest import Chunk
from .llm import LLM, LLMError
from .models import (AccessEntry, AccessModel, AccessRequirement, Module, OpenQuestion, ProjectContext, Requirement, RequirementList, Review,
                     Specification, Summary, UseCase, UseCaseList)
from .retriever import HybridRetriever

log = logging.getLogger(__name__)


def format_chunks(chunks: list[Chunk]) -> str:
    return "\n\n".join(f"[{c.id}] ({c.cite()})\n{c.text}" for c in chunks)


def _compact(items, fields: tuple[str, ...]) -> str:
    return json.dumps([i.model_dump(include=set(fields)) for i in items], indent=1, ensure_ascii=False)


def _words(chunks: list[Chunk]) -> int:
    return sum(len(c.text.split()) for c in chunks)


def _batches(chunks: list[Chunk], max_words: int) -> list[list[Chunk]]:
    batches, current = [], []
    for c in chunks:
        if current and _words(current) + len(c.text.split()) > max_words:
            batches.append(current)
            current = []
        current.append(c)
    return batches + [current] if current else batches


def _shared() -> dict[str, str]:
    return {"grounding": prompts.text("grounding")}


def _fit_prompt(render: Callable[[list[Chunk]], str], ranked: list[Chunk], budget: int | None) -> str:
    """Renders with every excerpt, dropping the least relevant (the end of `ranked`) while over the budget."""
    keep = list(ranked)
    prompt = render(keep)
    while budget is not None and len(prompt) > budget and len(keep) > 1:
        keep.pop()
        prompt = render(keep)
    if len(keep) < len(ranked):
        log.info(f"Dropped {len(ranked) - len(keep)} of {len(ranked)} excerpts to fit the local model's context")
    return prompt


# --- Agent 1: Document Reader ------------------------------------------------------------------

def document_reader(llm: LLM, chunks: list[Chunk], settings: Settings) -> str:
    """Returns material for the analysts: the full text when it fits the context budget, otherwise digests."""
    if _words(chunks) <= settings.full_context_words:
        log.info(f"Reading all {len(chunks)} excerpts ({_words(chunks):,} words) in full")
        return "SOURCE EXCERPTS:\n" + format_chunks(chunks)
    parts = _batches(chunks, settings.full_context_words // 2)
    log.info(f"Reading {len(parts)} parts ({_words(chunks):,} words)")
    notes = llm.map(llm.complete, [prompts.render("document_reader", part=i, parts=len(parts),
                                                  excerpts=format_chunks(part), **_shared())
                                   for i, part in enumerate(parts, 1)])
    digests = [f"--- Notes on part {i} ---\n{text}" for i, text in enumerate(notes, 1)]
    return "NOTES FROM READING THE SOURCE DOCUMENTS:\n" + "\n\n".join(digests)


# --- Agent 2: Scope Analyst --------------------------------------------------------------------

def scope_analyst(llm: LLM, material: str, title: str | None) -> ProjectContext:
    hint = f'\nThe project is called "{title}"; use that as the title.\n' if title else ""
    ctx = llm.complete_json(prompts.render("scope_analyst", title_hint=hint, material=material, **_shared()),
                            ProjectContext)
    if title:
        ctx.title = title
    seen: set[str] = set()
    unique = []
    for module in ctx.modules:
        key = module.name.strip().lower()
        if key and key not in seen:
            seen.add(key)
            module.name = module.name.strip()
            unique.append(module)
    ctx.modules = unique
    if not ctx.modules:
        raise LLMError("the scope analysis did not identify any modules")
    return ctx


# --- Agent 3: Specification Analyst ------------------------------------------------------------

def specification_analyst(llm: LLM, material: str, title: str | None) -> Specification:
    """Runs alongside the Scope Analyst, so it uses the title the user gave, if any."""
    return llm.complete_json(prompts.render("specification_analyst", title=title or "the system in the source material",
                                            material=material, **_shared()), Specification)


# --- Agent 4: Requirements Extractor (one run per module) --------------------------------------

def requirements_extractor(llm: LLM, retriever: HybridRetriever, settings: Settings,
                           ctx: ProjectContext) -> list[Requirement]:
    requests = []
    for module in ctx.modules:
        queries = module.search_queries or [module.name]
        chunks = retriever.search([f"{module.name}: {module.description}", *queries],
                                  settings.top_k, settings.max_context_chunks)
        log.info(f"Extracting {module.name} from {len(chunks)} excerpts")
        others = ", ".join(m.name for m in ctx.modules if m is not module) or "none"
        requests.append(prompts.render(
            "requirements_extractor", module=module.name, title=ctx.title, description=module.description,
            others=others, fields=prompts.text("requirement_fields"), priority_rules=prompts.text("priority_rules"),
            excerpts=format_chunks(chunks), **_shared()))
    all_reqs: list[Requirement] = []
    for module, result in zip(ctx.modules, llm.map(lambda p: llm.complete_json(p, RequirementList), requests)):
        for req in result.requirements:
            req.module = module.name
        log.info(f"{module.name}: {len(result.requirements)} requirements")
        all_reqs += result.requirements
    return all_reqs


# --- Agent 5: Coverage Sweep -------------------------------------------------------------------

GENERAL_MODULE = "General"


def coverage_sweep(llm: LLM, retriever: HybridRetriever, settings: Settings, ctx: ProjectContext,
                   reqs: list[Requirement]) -> list[Requirement]:
    cited = {s for r in reqs for s in r.sources}
    uncited = [c for c in retriever.chunks if c.id not in cited]
    if not uncited:
        log.info("Every excerpt is already cited")
        return reqs
    names = {m.name.lower(): m.name for m in ctx.modules}
    existing = "\n".join(f"- [{r.module}] {r.title}: {r.description}" for r in reqs) or "(none)"
    found: list[Requirement] = []
    batches = _batches(uncited, settings.sweep_batch_words)
    log.info(f"Checking {len(uncited)} uncited excerpts for missed requirements ({len(batches)} batches)")
    requests = [prompts.render(
        "coverage_sweep", title=ctx.title, modules=", ".join(names.values()),
        fields=prompts.text("requirement_fields"), priority_rules=prompts.text("priority_rules"),
        existing=existing, excerpts=format_chunks(batch), **_shared()) for batch in batches]
    for result in llm.map(lambda p: llm.complete_json(p, RequirementList), requests):
        for req in result.requirements:
            req.module = names.get(req.module.strip().lower(), GENERAL_MODULE)
        found += result.requirements
    if any(r.module == GENERAL_MODULE for r in found) and GENERAL_MODULE.lower() not in names:
        ctx.modules.append(Module(name=GENERAL_MODULE, description="Requirements that fit no other module."))
    log.info(f"Coverage sweep found {len(found)} additional requirements")
    return reqs + found


# --- Numbering and citation checks -------------------------------------------------------------

def known_sources(sources: list[str], known: set[str]) -> list[str]:
    return [s for s in dict.fromkeys(sources) if s in known]


def _keep_valid_sources(req: Requirement, known: set[str]) -> None:
    valid = known_sources(req.sources, known)
    if len(valid) < len(req.sources):
        log.warning(f"{req.id}: dropped citations to unknown excerpts {sorted(set(req.sources) - known)}")
    req.sources = valid
    if not valid and not any("No traceable source" in n for n in req.notes):
        req.notes.append("No traceable source; confirm with stakeholders.")


def number_requirements(ctx: ProjectContext, reqs: list[Requirement], known: set[str]) -> list[Requirement]:
    """Orders requirements by module and numbers them FR-001, FR-002, ..."""
    ordered = [r for m in ctx.modules for r in reqs if r.module == m.name]
    for n, req in enumerate(ordered, 1):
        req.id = f"FR-{n:03d}"
        _keep_valid_sources(req, known)
    return ordered


# --- Agent 6: Reviewer -------------------------------------------------------------------------

def _fit_batches(reqs: list[Requirement], fields: tuple[str, ...], room: int) -> list[list[Requirement]]:
    """Splits requirements, in order, into batches whose compact JSON stays within `room` characters."""
    batches, current, used = [], [], 0
    for req in reqs:
        size = len(_compact([req], fields))
        if current and used + size > room:
            batches.append(current)
            current, used = [], 0
        current.append(req)
        used += size
    return batches + [current] if current else batches


def reviewer(llm: LLM, ctx: ProjectContext, reqs: list[Requirement]) -> Review:
    fields = ("id", "module", "title", "description", "business_rules", "acceptance_criteria", "sources")

    def render(batch: list[Requirement]) -> str:
        return prompts.render("reviewer", title=ctx.title, requirements=_compact(batch, fields))

    budget = llm.prompt_budget()
    batches = [reqs]
    if budget is not None and len(render(reqs)) > budget:
        batches = _fit_batches(reqs, fields, budget - len(render([])))
    if len(batches) > 1:
        log.info(f"Reviewing {len(reqs)} requirements in {len(batches)} batches")
    review = Review()
    for part in llm.map(lambda b: llm.complete_json(render(b), Review), batches):
        review.merges += part.merges
        review.issues += part.issues
        review.open_questions += part.open_questions
    ids = {r.id for r in reqs}
    review.issues = [i for i in review.issues if i.req_id in ids]
    review.merges = [m for m in review.merges if m.keep in ids]
    return review


def apply_merges(reqs: list[Requirement], review: Review) -> list[Requirement]:
    by_id = {r.id: r for r in reqs}
    dropped: set[str] = set()
    for merge in review.merges:
        if merge.keep in dropped:
            continue
        keep = by_id[merge.keep]
        for rid in merge.drop:
            if rid in by_id and rid != merge.keep and rid not in dropped:
                keep.sources = list(dict.fromkeys(keep.sources + by_id[rid].sources))
                dropped.add(rid)
    if dropped:
        log.info(f"Merged away duplicates: {', '.join(sorted(dropped))}")
    return [r for r in reqs if r.id not in dropped]


# --- Agent 7: Refiner --------------------------------------------------------------------------

REFINE_BATCH = 12


def refiner(llm: LLM, retriever: HybridRetriever, settings: Settings,
            reqs: list[Requirement], review: Review) -> list[Requirement]:
    notes: dict[str, list[str]] = {}
    for issue in review.issues:
        notes.setdefault(issue.req_id, []).append(f"{issue.type}: {issue.note}")
    flagged = [r for r in reqs if r.id in notes]
    if not flagged:
        return reqs
    by_id = {r.id: r for r in reqs}
    known = set(retriever.by_id)
    budget = llm.prompt_budget()
    queue = [flagged[start:start + REFINE_BATCH] for start in range(0, len(flagged), REFINE_BATCH)]
    requests: list[tuple[list[Requirement], str]] = []
    while queue:
        batch = queue.pop(0)
        cited = [retriever.by_id[s] for r in batch for s in r.sources]
        related = retriever.search([r.description for r in batch], 2, settings.max_context_chunks)
        ranked = list({c.id: c for c in cited + related}.values())
        payload = json.dumps([{**r.model_dump(exclude={"module", "notes"}), "reviewer_notes": notes[r.id]}
                              for r in batch], indent=1, ensure_ascii=False)

        def render(chunks: list[Chunk]) -> str:
            return prompts.render("refiner", priority_rules=prompts.text("priority_rules"), flagged=payload,
                                  excerpts=format_chunks(sorted(chunks, key=lambda c: c.id)), **_shared())

        if budget is not None and len(batch) > 1 and len(render(ranked)) > budget:
            queue[:0] = [batch[:len(batch) // 2], batch[len(batch) // 2:]]
            continue
        requests.append((batch, _fit_prompt(render, ranked, budget)))
    log.info(f"Refining {len(flagged)} flagged requirements ({len(requests)} batches)")
    results = llm.map(lambda request: llm.complete_json(request[1], RequirementList), requests)
    for (batch, _), result in zip(requests, results):
        batch_ids = {r.id for r in batch}
        for new in result.requirements:
            if new.id not in batch_ids:
                continue
            old = by_id[new.id]
            new.module = old.module
            new.notes = old.notes + new.notes
            new.sources = new.sources or old.sources
            _keep_valid_sources(new, known)
            by_id[new.id] = new
    return [by_id[r.id] for r in reqs]


# --- Agent 8: Access Analyst -------------------------------------------------------------------

ACCESS_QUERIES = ["access rights permissions authorization", "approve approval sign off",
                  "administrator manage users", "view edit delete restricted"]
ACCESS_BATCH = 20


def _merge_access(model: AccessModel) -> AccessModel:
    """Combines the access models of several batches: one matrix row per role and scope, no repeated rules."""
    rows: dict[tuple[str, str], AccessEntry] = {}
    for entry in model.matrix:
        row = rows.setdefault((entry.role.strip().lower(), entry.scope.strip().lower()), entry)
        if row is not entry:
            row.allowed_actions = list(dict.fromkeys(row.allowed_actions + entry.allowed_actions))
            row.restrictions = list(dict.fromkeys(row.restrictions + entry.restrictions))
            row.sources = list(dict.fromkeys(row.sources + entry.sources))
    rules: dict[str, AccessRequirement] = {}
    for rule in model.access_requirements:
        rules.setdefault(rule.requirement.strip().lower(), rule)
    model.access_requirements = list(rules.values())
    model.matrix = list(rows.values())
    return model


def access_analyst(llm: LLM, retriever: HybridRetriever, settings: Settings, ctx: ProjectContext,
                   reqs: list[Requirement]) -> AccessModel:
    queries = [f"{r.role} access permissions" for r in ctx.roles] + ACCESS_QUERIES
    chunks = retriever.search(queries, settings.top_k, settings.max_context_chunks)
    log.info(f"Defining role-based access for {len(ctx.roles)} roles from {len(chunks)} excerpts")

    fields = ("id", "module", "title", "description", "actor", "business_rules")

    def render(batch: list[Requirement]) -> str:
        return prompts.render(
            "access_analyst", title=ctx.title,
            roles=_compact(ctx.roles, ("role", "description", "responsibilities", "access")),
            requirements=_compact(batch, fields), priority_rules=prompts.text("priority_rules"),
            excerpts=format_chunks(chunks), **_shared())

    budget = llm.prompt_budget()
    # Small batches keep each reply well inside the local model's output limit; every excerpt still goes into each call.
    batches = [reqs[start:start + ACCESS_BATCH] for start in range(0, len(reqs), ACCESS_BATCH)]
    if budget is not None:
        batches = [part for batch in batches for part in _fit_batches(batch, fields, budget - len(render([])))]
    model = AccessModel()
    for part in llm.map(lambda b: llm.complete_json(render(b), AccessModel), batches):
        model.access_requirements += part.access_requirements
        model.matrix += part.matrix
        model.open_questions += part.open_questions
    if len(batches) > 1:
        model = _merge_access(model)
    known = set(retriever.by_id)
    for item in [*model.access_requirements, *model.matrix]:
        item.sources = known_sources(item.sources, known)
    return model


# --- Agent 9: Use Case Writer ------------------------------------------------------------------

USE_CASE_BATCH = 12
USE_CASE_EXCERPTS = 24


def _module_batches(reqs: list[Requirement], size: int) -> list[list[Requirement]]:
    """Packs whole modules into batches of about `size` requirements, so a use case never spans two calls."""
    batches, current = [], []
    for module in dict.fromkeys(r.module for r in reqs):
        group = [r for r in reqs if r.module == module]
        if current and len(current) + len(group) > size:
            batches.append(current)
            current = []
        current += group
    return batches + [current] if current else batches


def use_case_writer(llm: LLM, retriever: HybridRetriever, ctx: ProjectContext, spec: Specification,
                    reqs: list[Requirement]) -> list[UseCase]:
    roles = ", ".join(r.role for r in ctx.roles) or "not stated"
    statuses = "; ".join(f"{s.status}: {s.description}".rstrip(": ") for s in spec.statuses) or "none stated"
    by_id = {r.id: r for r in reqs}
    known = set(retriever.by_id)
    use_cases: list[UseCase] = []
    budget = llm.prompt_budget()
    queue = _module_batches(reqs, USE_CASE_BATCH)
    requests: list[tuple[list[Requirement], str]] = []
    while queue:
        batch = queue.pop(0)
        cited_ids = list(dict.fromkeys(s for r in batch for s in r.sources))[:USE_CASE_EXCERPTS]
        cited = [retriever.by_id[s] for s in cited_ids]
        requirements = _compact(batch, ("id", "module", "title", "description", "actor", "inputs", "outputs",
                                        "business_rules", "acceptance_criteria", "sources"))

        def render(chunks: list[Chunk]) -> str:
            return prompts.render("use_case_writer", title=ctx.title, roles=roles, statuses=statuses,
                                  requirements=requirements, excerpts=format_chunks(chunks), **_shared())

        if budget is not None and len(batch) > 1 and len(render(cited)) > budget:
            queue[:0] = [batch[:len(batch) // 2], batch[len(batch) // 2:]]
            continue
        requests.append((batch, _fit_prompt(render, cited, budget)))
    log.info(f"Writing use cases for {len(reqs)} requirements ({len(requests)} batches)")
    results = llm.map(lambda request: llm.complete_json(request[1], UseCaseList), requests)
    for (batch, _), result in zip(requests, results):
        batch_ids = {r.id for r in batch}
        for uc in result.use_cases:
            uc.requirements = [rid for rid in dict.fromkeys(uc.requirements) if rid in batch_ids]
            if not uc.requirements:
                continue
            uc.module = uc.module if uc.module in {r.module for r in batch} else by_id[uc.requirements[0]].module
            linked = [s for rid in uc.requirements for s in by_id[rid].sources]
            uc.sources = known_sources(uc.sources + linked, known)
            use_cases.append(uc)
    covered = {rid for uc in use_cases for rid in uc.requirements}
    missing = [r.id for r in reqs if r.id not in covered]
    if missing:
        log.warning(f"Requirements without a use case: {', '.join(missing)}")
    log.info(f"{len(use_cases)} use cases")
    return use_cases


# --- Agent 10: Writer --------------------------------------------------------------------------

def writer(llm: LLM, ctx: ProjectContext, reqs: list[Requirement]) -> Summary:
    grouped: dict[str, list[str]] = {m.name: [] for m in ctx.modules}
    for r in reqs:
        grouped.setdefault(r.module, []).append(f"{r.title}: {r.description}")
    return llm.complete_json(prompts.render(
        "writer", title=ctx.title, purpose=ctx.purpose, scope="; ".join(ctx.scope_in) or "not stated",
        requirements=json.dumps(grouped, indent=1, ensure_ascii=False)), Summary)


# --- Identifiers and open questions ------------------------------------------------------------

_STOP_WORDS = set("a an the of to for in on or and be is are should what which when does do can by with from per it "
                  "its this that than vs versus".split())


def _content_words(text: str) -> set[str]:
    text = re.sub(r"[‐-―-]", " ", unicodedata.normalize("NFKC", text).lower())
    return {w for w in re.findall(r"[a-z0-9]+", text) if w not in _STOP_WORDS and not re.fullmatch(r"(fr|d\d+)\d*", w)}


def _same_question(a: set[str], b: set[str]) -> bool:
    # Agents phrase the same open issue differently; a large shared core of content words means one question.
    shared = len(a & b)
    return shared >= 3 and shared / min(len(a), len(b)) >= 0.6


def assign_ids(spec: Specification, access: AccessModel, use_cases: list[UseCase], known: set[str]) -> None:
    """Gives every supporting item a stable identifier in document order and drops unknown citations."""
    for prefix, items in (("AS", spec.assumptions), ("DEP", spec.dependencies), ("NFR", spec.non_functional),
                          ("RBAR", access.access_requirements), ("UC", use_cases)):
        for n, item in enumerate(items, 1):
            item.id = f"{prefix}-{n:03d}"
    for item in [*spec.assumptions, *spec.dependencies, *spec.statuses, *spec.non_functional, *spec.integrations,
                 *spec.ui_guidelines]:
        item.sources = known_sources(item.sources, known)


def collect_open_questions(ctx: ProjectContext, spec: Specification, review: Review, access: AccessModel,
                           reqs: list[Requirement], known: set[str]) -> list[OpenQuestion]:
    """Merges questions from every agent with gaps found in the requirements, without duplicates."""
    req_ids = {r.id for r in reqs}
    questions: list[OpenQuestion] = [*ctx.open_questions, *spec.open_questions, *review.open_questions,
                                     *access.open_questions]
    for r in reqs:
        for note in r.notes:
            text = (f"{r.id} ({r.title}) has no traceable source in the material; confirm it with stakeholders."
                    if "No traceable source" in note else f"{r.id} ({r.title}): {note}")
            questions.append(OpenQuestion(question=text, related_requirements=[r.id], sources=r.sources))
        if not r.acceptance_criteria:
            questions.append(OpenQuestion(question=f"Acceptance criteria for {r.id} ({r.title}) need to be defined.",
                                          related_requirements=[r.id], sources=r.sources))
    if not any(p.signoff_authority for p in ctx.people):
        questions.append(OpenQuestion(
            question="Who are the sign-off authorities for this document? The source material does not name them."))
    unique: list[OpenQuestion] = []
    keys: list[set[str]] = []
    for q in questions:
        words = _content_words(q.question)
        if not words:
            continue
        related = set(q.related_requirements)
        # Questions about entirely different requirements stay separate even when worded alike
        # (e.g. "Acceptance criteria for FR-002 ..." and "... for FR-004 ...").
        match = next((i for i, k in enumerate(keys) if _same_question(k, words)
                      and not (related and unique[i].related_requirements
                               and related.isdisjoint(unique[i].related_requirements))), None)
        if match is None:
            unique.append(q)
            keys.append(words)
            continue
        # The same question raised by several agents: keep the first wording, with everything each of them knew.
        first = unique[match]
        first.related_requirements += q.related_requirements
        first.sources += q.sources
        first.owner = first.owner or q.owner
    for q in unique:
        q.related_requirements = [rid for rid in dict.fromkeys(q.related_requirements) if rid in req_ids]
        q.sources = known_sources(q.sources, known)
    for n, q in enumerate(unique, 1):
        q.id = f"OQ-{n:03d}"
        q.status = q.status or "Open"
    return unique
