"""The agent chain:

Document Reader -> Scope Analyst -> Specification Analyst -> Requirements Extractor (per module)
-> Coverage Sweep -> Reviewer -> Refiner -> Requirements Consolidator -> Writer.

The extractor works at the level of single behaviours and rules, so nothing in the sources is missed; the
consolidator then turns those into the concise FRD's capability-level requirements, business rules and validations.

Nothing here is domain-specific: modules, roles and search queries are all derived from the uploaded documents.
The prompt texts live in prompts/runtime/ (see specforge/prompts.py).
"""
import json
import logging
import math
import re
import unicodedata
from collections.abc import Callable

from . import prompts
from .config import Settings
from .ingest import Chunk
from .llm import CHARS_PER_WORD, LLM, LLMError
from .models import (PRIORITIES, BusinessRule, Consolidation, Merge, Module, OpenQuestion, ProjectContext, Requirement,
                     RequirementList, Review, Specification, Summary, ValidationRule)
from .retriever import HybridRetriever

log = logging.getLogger(__name__)


def format_chunks(chunks: list[Chunk]) -> str:
    return "\n\n".join(f"[{c.id}] ({c.cite()})\n{c.text}" for c in chunks)


def _compact(items, fields: tuple[str, ...]) -> str:
    return json.dumps([i.model_dump(include=set(fields)) for i in items], indent=1, ensure_ascii=False)


def _words(chunks: list[Chunk]) -> int:
    return sum(len(c.text.split()) for c in chunks)


def _shared() -> dict[str, str]:
    return {"grounding": prompts.text("grounding")}


def _by_module(reqs: list[Requirement]) -> dict[str, list[Requirement]]:
    """Requirements grouped by module name, modules in first-seen order, requirements in their original order."""
    groups: dict[str, list[Requirement]] = {}
    for r in reqs:
        groups.setdefault(r.module, []).append(r)
    return groups


PROJECT_CONTEXT_CHARS = 6000
SCOPE_ITEMS = 12


def project_context(ctx: ProjectContext) -> str:
    """A short, persistent summary of the whole project from the scope analysis. Agents that see only the passages
    retrieved for one module or batch get it too, so they interpret those passages in the project's terms."""
    lines = [f"PROJECT CONTEXT: {ctx.title}", f"- Purpose: {ctx.purpose}"]
    if ctx.scope_in:
        lines.append("- In scope: " + "; ".join(ctx.scope_in))
    if ctx.scope_out:
        lines.append("- Out of scope: " + "; ".join(ctx.scope_out))
    if ctx.roles:
        lines.append("- User roles: " + ", ".join(r.role for r in ctx.roles))
    lines.append("- Modules: " + "; ".join(f"{m.name} ({m.description})" if m.description else m.name
                                           for m in ctx.modules))
    text = "\n".join(lines)
    if len(text) <= PROJECT_CONTEXT_CHARS:
        return text
    # A large document set can yield dozens of modules and long scope lists, and this block goes into every
    # retrieval prompt. Past the limit, keep the names (what agents need to place a passage) and drop descriptions.
    compact = [f"PROJECT CONTEXT: {ctx.title}", f"- Purpose: {ctx.purpose}",
               "- In scope: " + _listed(ctx.scope_in), "- Out of scope: " + _listed(ctx.scope_out),
               "- User roles: " + ", ".join(r.role for r in ctx.roles),
               "- Modules: " + "; ".join(m.name for m in ctx.modules)]
    return "\n".join(compact)


def _listed(items: list[str]) -> str:
    shown = "; ".join(items[:SCOPE_ITEMS]) or "(none)"
    return shown + (f"; and {len(items) - SCOPE_ITEMS} more" if len(items) > SCOPE_ITEMS else "")


def _section_batches(chunks: list[Chunk], max_chars: int) -> list[list[Chunk]]:
    """Splits passages, in order, into batches whose formatted text stays within `max_chars`, preferring to start a
    new batch where a new document begins, so a part covers whole documents or runs of sections.

    Sizes are measured in characters of the text actually sent, not words: tables and spreadsheets have far more
    characters per word than prose, and a word count would let their batches overflow the context window."""
    batches, current, used = [], [], 0
    for c in chunks:
        size = len(format_chunks([c])) + 2
        new_document = bool(current) and c.id.split("-")[0] != current[-1].id.split("-")[0]
        if current and (used + size > max_chars or (new_document and used >= max_chars * 0.6)):
            batches.append(current)
            current, used = [], 0
        current.append(c)
        used += size
    return batches + [current] if current else batches


def _room(llm: LLM, template: str, limit_chars: int, **values) -> int:
    """Characters of source text a prompt can carry: `limit_chars`, lowered to what fits the local model's context
    next to the prompt's own instructions."""
    budget = llm.prompt_budget()
    if budget is None:
        return limit_chars
    return max(2000, min(limit_chars, budget - len(prompts.render(template, **values))))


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
    """Returns material for the Scope and Specification Analysts: the full text when it fits their context,
    otherwise a hierarchical summary. Level 1 writes notes on each part (whole documents or runs of sections, sized to
    the model's context); level 2 and up merge groups of notes until they fit. Every note keeps its excerpt IDs, and
    later stages retrieve the original passages, so the summary steers the analysis without replacing the sources."""
    text = format_chunks(chunks)
    # The analysts' prompts are the largest consumers of this material; size it for the larger of the two.
    full = min(_room(llm, t, settings.full_context_words * CHARS_PER_WORD, title_hint="", title="", material="",
                     **_shared()) for t in ("scope_analyst", "specification_analyst"))
    if len(text) <= full:
        log.info(f"Reading all {len(chunks)} excerpts ({_words(chunks):,} words) in full")
        return "SOURCE EXCERPTS:\n" + text
    part_chars = _room(llm, "document_reader", full // 2 if llm.prompt_budget() is None else full, part=1, parts=1,
                       excerpts="", **_shared())
    parts = _section_batches(chunks, part_chars)
    log.info(f"Reading {len(parts)} parts of up to {part_chars:,} characters ({_words(chunks):,} words in all)")
    notes = llm.map(llm.complete, [prompts.render("document_reader", part=i, parts=len(parts),
                                                  excerpts=format_chunks(part), **_shared())
                                   for i, part in enumerate(parts, 1)])
    digests = [f"--- Notes on part {i} ---\n{text}" for i, text in enumerate(notes, 1)]
    return "NOTES FROM READING THE SOURCE DOCUMENTS:\n" + _consolidate(llm, digests, full)


MAX_SUMMARY_LEVELS = 6
MIN_SUMMARY_CHARS = 3000  # a merged set of notes is never asked to be shorter than this


def _consolidate(llm: LLM, digests: list[str], limit_chars: int) -> str:
    """Merges notes level by level until they fit `limit_chars`. Groups are consecutive, so each merged set still
    covers one stretch of the documents. Nothing is cut: if the notes cannot be merged further they are returned
    whole and the analyst's request reports that it is too large, instead of silently losing the end.

    Each merged set has a length target: an equal share of `limit_chars`, and never more than half a merge prompt,
    so the next level can always combine at least two sets. Without a target a model rewrites notes at full
    length and the levels stop shrinking."""
    room = _room(llm, "document_consolidator", limit_chars, groups=2, notes="", max_words=0, **_shared())
    for level in range(2, MAX_SUMMARY_LEVELS + 2):
        if sum(len(d) + 2 for d in digests) <= limit_chars:
            break
        groups, current, used = [], [], 0
        for d in digests:
            if current and used + len(d) + 2 > room:
                groups.append(current)
                current, used = [], 0
            current.append(d)
            used += len(d) + 2
        groups.append(current)
        if len(groups) == len(digests):
            # No two sets fit one merge prompt, and a model asked to rewrite a set alone keeps it as long as it was.
            # The analysts then read the notes in batches (see _material_batches) instead.
            log.info(f"Notes merged to {len(digests)} sets; the analysts will read them in batches")
            break
        target = max(MIN_SUMMARY_CHARS, min(room // 2, limit_chars // len(groups)))
        # A set already within the target is carried over as it is; rewriting it alone would not shrink anything.
        todo = [i for i, g in enumerate(groups) if len(g) > 1 or len(g[0]) > target]
        log.info(f"Summary level {level}: merging {len(digests)} sets of notes into {len(groups)} "
                 f"of up to {target:,} characters")
        # The word target guides the model; no tighter reply cap, because small models overshoot it and a cap would
        # cut off the notes on the last parts of every group. Shrinking comes from merging several sets per group.
        merged = llm.map(lambda i: llm.complete(prompts.render(
            "document_consolidator", groups=len(groups[i]), notes="\n\n".join(groups[i]),
            max_words=target // CHARS_PER_WORD, **_shared())), todo)
        texts = dict(zip(todo, merged))
        digests = [f"--- Notes on parts {level}.{i} ---\n{texts[i - 1]}" if i - 1 in texts else groups[i - 1][0]
                   for i in range(1, len(groups) + 1)]
    else:
        log.info(f"Notes merged to {len(digests)} sets after {MAX_SUMMARY_LEVELS} summary levels; the analysts will "
                 "read them in batches")
    return "\n\n".join(digests)


def _material_batches(llm: LLM, template: str, material: str, **values) -> list[str]:
    """Splits material too large for one analyst prompt at its note boundaries into batches that fit, so every
    note is read; the analyst runs once per batch and the results are merged. One batch when it all fits."""
    room = _room(llm, template, 10 ** 9, material="", **values)
    if len(material) <= room:
        return [material]
    header, _, body = material.partition("\n")
    batches, current = [], ""
    for note in re.split(r"\n\n(?=--- Notes on )", body):
        if current and len(header) + len(current) + len(note) + 3 > room:
            batches.append(current)
            current = note
        else:
            current = f"{current}\n\n{note}" if current else note
    batches.append(current)
    return [f"{header}\n{b}" for b in batches]


def _union(items: list, key) -> list:
    """Keeps the first of items with the same key, adding the citations of the others to it."""
    kept: dict = {}
    for item in items:
        k = key(item)
        if k in kept:
            if hasattr(item, "sources"):
                kept[k].sources = list(dict.fromkeys(kept[k].sources + item.sources))
        else:
            kept[k] = item
    return list(kept.values())


def _text_key(item) -> str:
    return json.dumps(item.model_dump(exclude={"sources", "id"}), sort_keys=True).lower()


def _merge_contexts(parts: list[ProjectContext]) -> ProjectContext:
    ctx = parts[0].model_copy(deep=True)
    for p in parts[1:]:
        ctx.purpose = ctx.purpose or p.purpose
        ctx.scope_in += p.scope_in
        ctx.scope_out += p.scope_out
        ctx.roles += p.roles
        ctx.people += p.people
        ctx.modules += p.modules
        ctx.open_questions += p.open_questions
    ctx.scope_in = list(dict.fromkeys(ctx.scope_in))
    ctx.scope_out = list(dict.fromkeys(ctx.scope_out))
    ctx.roles = _union(ctx.roles, lambda r: r.role.strip().lower())
    ctx.people = _union(ctx.people, lambda p: p.name.strip().lower())
    ctx.open_questions = _union(ctx.open_questions, _text_key)
    return ctx


# --- Agent 2: Scope Analyst --------------------------------------------------------------------

def scope_analyst(llm: LLM, material: str, title: str | None) -> ProjectContext:
    hint = f'\nThe project is called "{title}"; use that as the title.\n' if title else ""
    batches = _material_batches(llm, "scope_analyst", material, title_hint=hint, **_shared())
    if len(batches) > 1:
        log.info(f"Defining scope from {len(batches)} batches of notes")
    ctx = _merge_contexts(llm.map(lambda m: llm.complete_json(
        prompts.render("scope_analyst", title_hint=hint, material=m, **_shared()), ProjectContext), batches))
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

SPEC_LISTS = ("assumptions", "dependencies", "statuses", "non_functional", "integrations", "ui_guidelines",
              "open_questions")


def specification_analyst(llm: LLM, material: str, title: str | None) -> Specification:
    """Runs alongside the Scope Analyst, so it uses the title the user gave, if any."""
    name = title or "the system in the source material"
    batches = _material_batches(llm, "specification_analyst", material, title=name, **_shared())
    if len(batches) > 1:
        log.info(f"Capturing specifications from {len(batches)} batches of notes")
    parts = llm.map(lambda m: llm.complete_json(
        prompts.render("specification_analyst", title=name, material=m, **_shared()), Specification), batches)
    spec = parts[0].model_copy(deep=True)
    for p in parts[1:]:
        for field in SPEC_LISTS:
            getattr(spec, field).extend(getattr(p, field))
        spec.ui_standards = spec.ui_standards or p.ui_standards
    for field in SPEC_LISTS:
        setattr(spec, field, _union(getattr(spec, field), _text_key))
    return spec


# --- Agent 4: Requirements Extractor (one run per module) --------------------------------------

def requirements_extractor(llm: LLM, retriever: HybridRetriever, settings: Settings,
                           ctx: ProjectContext) -> list[Requirement]:
    requests = []
    budget = llm.prompt_budget()
    # Identical in every request; built once rather than on each render.
    fixed = dict(title=ctx.title, fields=prompts.text("requirement_fields"),
                 priority_rules=prompts.text("priority_rules"), project_context=project_context(ctx), **_shared())
    for module in ctx.modules:
        queries = module.search_queries or [module.name]
        chunks = retriever.search([f"{module.name}: {module.description}", *queries],
                                  settings.top_k, settings.max_context_chunks)
        # A module rich in rules can hold more requirements than one reply fits; extracting from a few excerpts at a
        # time keeps every reply whole. Repeats across the parts are merged by the Reviewer's duplicate check.
        size = max(1, settings.extract_batch)
        parts = [chunks[i:i + size] for i in range(0, len(chunks), size)] or [[]]
        log.info(f"Extracting {module.name} from {len(chunks)} excerpts"
                 + (f" in {len(parts)} requests" if len(parts) > 1 else ""))
        others = ", ".join(m.name for m in ctx.modules if m is not module) or "none"

        def render(keep: list[Chunk], module=module, others=others) -> str:
            return prompts.render("requirements_extractor", module=module.name, description=module.description,
                                  others=others, excerpts=format_chunks(keep), **fixed)

        # Excerpts come ranked by relevance; the least relevant are dropped if the prompt would not fit.
        requests += [(module, _fit_prompt(render, part, budget)) for part in parts]
    found: dict[str, list[Requirement]] = {m.name: [] for m in ctx.modules}
    # The module is set here, notes are cleared and IDs are numbered later, so the model does not write them.
    omit = {"Requirement": ("id", "module", "notes")}
    for (module, _), result in zip(requests, llm.map(lambda r: llm.complete_json(r[1], RequirementList, omit=omit),
                                                     requests)):
        for req in result.requirements:
            req.module = module.name
            # The extractor is not asked for notes; anything a model writes there (often a quote of the source) would
            # surface as an open question. Notes come from the citation check and the Refiner only.
            req.notes = []
        found[module.name] += result.requirements
    all_reqs: list[Requirement] = []
    for module in ctx.modules:
        log.info(f"{module.name}: {len(found[module.name])} requirements")
        all_reqs += found[module.name]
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
    values = dict(title=ctx.title, modules=", ".join(names.values()), fields=prompts.text("requirement_fields"),
                  priority_rules=prompts.text("priority_rules"), project_context=project_context(ctx), **_shared())
    existing = "\n".join(f"- [{r.module}] {r.title}: {r.description}" for r in reqs) or "(none)"
    room = _room(llm, "coverage_sweep", settings.sweep_batch_words * CHARS_PER_WORD * 2, existing="", excerpts="",
                 **values)
    share = room // 3
    if len(existing) > share:
        # Titles alone still let the model recognise what is covered; the Reviewer merges anything repeated.
        existing = "\n".join(f"- [{r.module}] {r.title}" for r in reqs)
    # With hundreds of requirements even the titles do not fit: each batch then sees the ones closest to its passages,
    # which are the ones it could repeat.
    titled = ([(f"- [{r.module}] {r.title}", _content_words(f"{r.title} {r.description}")) for r in reqs]
              if len(existing) > share else None)

    def existing_for(excerpts: str) -> str:
        if titled is None:
            return existing
        words = _content_words(excerpts)
        shown, used = [], 0
        for line, _ in sorted(titled, key=lambda item: -len(item[1] & words)):
            if used + len(line) + 1 > share:
                break
            shown.append(line)
            used += len(line) + 1
        return "\n".join(shown)

    batch_chars = max(2000, min(settings.sweep_batch_words * CHARS_PER_WORD, room - min(len(existing), share)))
    found: list[Requirement] = []
    batches = _section_batches(uncited, batch_chars)
    log.info(f"Checking {len(uncited)} uncited excerpts for missed requirements ({len(batches)} batches)")
    requests = [prompts.render("coverage_sweep", existing=existing_for(text), excerpts=text, **values)
                for text in map(format_chunks, batches)]
    omit = {"Requirement": ("id", "notes")}  # cleared below and numbered later; the module is the model's choice
    for result in llm.map(lambda p: llm.complete_json(p, RequirementList, omit=omit), requests):
        for req in result.requirements:
            req.module = names.get(req.module.strip().lower(), GENERAL_MODULE)
            req.notes = []
        found += result.requirements
    if any(r.module == GENERAL_MODULE for r in found) and GENERAL_MODULE.lower() not in names:
        ctx.modules.append(Module(name=GENERAL_MODULE, description="Requirements that fit no other module."))
    log.info(f"Coverage sweep found {len(found)} additional requirements")
    return reqs + found


OUT_OF_SCOPE_MATCH = 0.8


def set_aside_out_of_scope(ctx: ProjectContext, reqs: list[Requirement]) -> list[Requirement]:
    """Requirements that restate something the scope analysis lists as out of scope (e.g. a roadmap feature) would
    contradict the document's own scope section. They are taken out of the requirements and raised as open
    questions, so nothing is lost and a stakeholder decides. A requirement matches when nearly all the content words
    of an out-of-scope item (at least three, IDs ignored) appear in its title and description."""
    items = []
    for item in ctx.scope_out:
        words = _content_words(re.sub(r"\([^)]*\)|\b\w+-\d+\b", " ", item))
        if len(words) >= 3:
            items.append((item, words))
    kept: list[Requirement] = []
    for r in reqs:
        words = _content_words(f"{r.title} {r.description}")
        item = next((item for item, w in items if len(w & words) / len(w) >= OUT_OF_SCOPE_MATCH), None)
        if item is None:
            kept.append(r)
            continue
        ctx.open_questions.append(OpenQuestion(
            question=f'"{r.title}" ({r.description}) matches the out-of-scope item "{item}", so it is not listed as a '
                     "requirement. Confirm whether it belongs in this release.", sources=r.sources))
    if len(kept) < len(reqs):
        log.info(f"Set aside {len(reqs) - len(kept)} requirements that match out-of-scope items (see open questions)")
    return kept


# --- Numbering and citation checks -------------------------------------------------------------

def known_sources(sources: list[str], known: set[str]) -> list[str]:
    # Excerpts appear as "[D1-004]" in prompts, and models sometimes copy the brackets into their citations.
    return [s for s in dict.fromkeys(c.strip(" []") for c in sources) if s in known]


def _keep_valid_sources(req: Requirement, known: set[str]) -> None:
    valid = known_sources(req.sources, known)
    unknown = sorted({c.strip(" []") for c in req.sources} - known)
    if unknown:
        log.warning(f"{req.id}: dropped citations to unknown excerpts {unknown}")
    req.sources = valid
    if not valid and not any("No traceable source" in n for n in req.notes):
        req.notes.append("No traceable source; confirm with stakeholders.")


def number_requirements(ctx: ProjectContext, reqs: list[Requirement], known: set[str]) -> list[Requirement]:
    """Orders requirements by module and numbers them FR-001, FR-002, ..."""
    groups = _by_module(reqs)
    ordered = [r for m in ctx.modules for r in groups.get(m.name, [])]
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
    context = project_context(ctx)

    def render(batch: list[Requirement]) -> str:
        return prompts.render("reviewer", title=ctx.title, requirements=_compact(batch, fields),
                              project_context=context)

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
    # Batches are reviewed separately, so a duplicate split across two batches is invisible to the model.
    found = near_duplicates(reqs, {rid for m in review.merges for rid in [m.keep, *m.drop]})
    if found:
        log.info(f"Found {len(found)} near-duplicate requirements by comparing wording")
        review.merges += found
    return review


DUPLICATE_SIMILARITY = 0.8
# Share of the shorter requirement's (stemmed) words found in the other. Measured on four benchmark FRDs: true
# duplicates written by two modules' extractors score 0.85-1.0; distinct neighbours ("Create final invoice" /
# "View and download final invoice") score up to 0.80.
DUPLICATE_CONTAINMENT = 0.85


def _stems(words: set[str]) -> set[str]:
    """Crude plural and tense folding ("sends", "reminders", "approved" -> "send", "reminder", "approv") so two
    phrasings of one rule compare equal; short words are left alone."""
    return {re.sub(r"(ing|ed|es|s)$", "", w) if len(w) > 4 else w for w in words}


def near_duplicates(reqs: list[Requirement], already: set[str] = frozenset()) -> list[Merge]:
    """Requirements that say the same thing, found without another model request:
    - title and description share at least 80% of their content words (Jaccard similarity), or
    - the titles are the same and one description's content words are nearly all in the other, or
    - at least 85% of the shorter requirement's word stems (five or more) appear in the other.
    The last two catch a more detailed copy of the same rule, typically from two modules' extractors; the more
    detailed one is kept.
    Requirements that differ in a value ("30 minutes" / "60 minutes") or a negation are never merged."""
    words = {r.id: _content_words(f"{r.title} {r.description}") for r in reqs}
    titles = {r.id: frozenset(_content_words(r.title)) for r in reqs}
    details = {r.id: _content_words(r.description) for r in reqs}
    stems = {r.id: _stems(words[r.id]) for r in reqs}
    facts = {r.id: (frozenset(re.findall(r"\d+(?:\.\d+)?", r.description)),
                    bool(re.search(r"\b(not|cannot|never|no)\b|n't", r.description.lower()))) for r in reqs}

    def same(a: Requirement, b: Requirement) -> bool:
        if facts[a.id] != facts[b.id] or len(words[a.id]) < 4 or len(words[b.id]) < 4:
            return False
        if len(words[a.id] & words[b.id]) / len(words[a.id] | words[b.id]) >= DUPLICATE_SIMILARITY:
            return True
        da, db = details[a.id], details[b.id]
        if (titles[a.id] and titles[a.id] == titles[b.id] and min(len(da), len(db)) >= 3
                and len(da & db) / min(len(da), len(db)) >= DUPLICATE_SIMILARITY):
            return True
        sa, sb = stems[a.id], stems[b.id]
        return min(len(sa), len(sb)) >= 5 and len(sa & sb) / min(len(sa), len(sb)) >= DUPLICATE_CONTAINMENT

    merges: list[Merge] = []
    dropped: set[str] = set(already)
    for i, a in enumerate(reqs):
        if a.id in dropped:
            continue
        group = [a] + [b for b in reqs[i + 1:] if b.id not in dropped and same(a, b)]
        if len(group) > 1:
            # Ties go to the earliest requirement.
            _, keep = max(enumerate(group), key=lambda ir: (len(details[ir[1].id]), len(ir[1].acceptance_criteria),
                                                            -ir[0]))
            drop = [r.id for r in group if r is not keep]
            dropped.update(drop)
            merges.append(Merge(keep=keep.id, drop=drop, reason="Near-identical wording (automatic check)"))
    return merges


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
            reqs: list[Requirement], review: Review, ctx: ProjectContext | None = None) -> list[Requirement]:
    notes: dict[str, list[str]] = {}
    for issue in review.issues:
        notes.setdefault(issue.req_id, []).append(f"{issue.type}: {issue.note}")
    flagged = [r for r in reqs if r.id in notes]
    if not flagged:
        return reqs
    by_id = {r.id: r for r in reqs}
    known = set(retriever.by_id)
    budget = llm.prompt_budget()
    fixed = dict(priority_rules=prompts.text("priority_rules"), project_context=project_context(ctx) if ctx else "",
                 **_shared())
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
            return prompts.render("refiner", flagged=payload, excerpts=format_chunks(sorted(chunks, key=lambda c: c.id)),
                                  **fixed)

        if budget is not None and len(batch) > 1 and len(render(ranked)) > budget:
            queue[:0] = [batch[:len(batch) // 2], batch[len(batch) // 2:]]
            continue
        requests.append((batch, _fit_prompt(render, ranked, budget)))
    log.info(f"Refining {len(flagged)} flagged requirements ({len(requests)} batches)")
    # The ID matches each rewrite to its requirement and notes are kept; the module is restored from the original.
    results = llm.map(lambda request: llm.complete_json(request[1], RequirementList,
                                                        omit={"Requirement": ("module",)}), requests)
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


# --- Agent 8: Requirements Consolidator ---------------------------------------------------------

CONSOLIDATE_BATCH = 40  # detailed requirements per request at most, so a reply stays well inside the output limit
DETAIL_PER_REQUIREMENT = 15  # roughly this many detailed requirements become one capability-level requirement
CONSOLIDATE_FIELDS = ("title", "description", "inputs", "outputs", "business_rules", "acceptance_criteria", "notes")
RULE_SIMILARITY = 0.8


def _even_batches(items: list, sizes: list[int], max_count: int, max_size: int | None) -> list[list]:
    """Splits items, in order, into the fewest batches within both limits, of about equal size, so a module of 45
    becomes 23 + 22 rather than 40 + 5."""
    total = sum(sizes)
    n = max(1, math.ceil(len(items) / max_count), math.ceil(total / max_size) if max_size else 1)
    target_count, target_size = len(items) / n, total / n
    batches, current, used = [], [], 0
    for item, size in zip(items, sizes):
        full = len(current) >= max_count or (max_size is not None and used + size > max_size)
        even = len(batches) < n - 1 and (len(current) >= target_count or used + size / 2 > target_size)
        if current and (full or even):
            batches.append(current)
            current, used = [], 0
        current.append(item)
        used += size
    return batches + [current] if current else batches


def _best_priority(parts: list[Requirement]) -> tuple[str, str]:
    """The highest priority the sources state for any of the merged requirements, with its basis."""
    stated = [r for r in parts if r.priority != "To be confirmed"]
    if not stated:
        return "To be confirmed", ""
    best = min(stated, key=lambda r: PRIORITIES.index(r.priority))
    return best.priority, best.priority_basis


def _sources(parts) -> list[str]:
    return list(dict.fromkeys(s for p in parts for s in p.sources))


def _same_rule(a: str, b: str) -> bool:
    """Rules that say the same thing in other words; any difference in a number keeps them apart."""
    if re.findall(r"\d+(?:\.\d+)?", a) != re.findall(r"\d+(?:\.\d+)?", b):
        return False
    wa, wb = _content_words(a), _content_words(b)
    return bool(wa and wb) and len(wa & wb) / len(wa | wb) >= RULE_SIMILARITY


def _merge_rules(items: list, text) -> list:
    """Keeps the first of rules that repeat each other (across batches and modules), with all their references."""
    kept: list = []
    for item in items:
        same = next((k for k in kept if _same_rule(text(k), text(item))), None)
        if same is None:
            kept.append(item)
        else:
            same.sources = list(dict.fromkeys(same.sources + item.sources))
            same.requirements = list(dict.fromkeys(same.requirements + item.requirements))
    return kept


def consolidate(llm: LLM, ctx: ProjectContext, reqs: list[Requirement], review: Review
                ) -> tuple[list[Requirement], list[BusinessRule], list[ValidationRule], list[OpenQuestion]]:
    """Condenses the detailed requirements into a concise FRD's content, module by module: capability-level
    functional requirements, business rules, validations and merged open questions.

    The model refers to the detailed requirements by batch IDs (R1, R2, ...) and never writes citations: each item's
    sources are those of the detailed requirements it covers, and a requirement's priority is the highest one they
    state. Nothing is dropped silently: a detailed requirement no capability covers is kept as it is, business rules
    and open questions the model left out are kept word for word, and items that cover nothing are discarded as
    untraceable."""
    by_id = {r.id: r for r in reqs}
    asked: dict[str, list[str]] = {}  # earlier open questions, attached to the first requirement they concern
    general: list[OpenQuestion] = []
    for q in review.open_questions:
        owner = next((rid for rid in q.related_requirements if rid in by_id), None)
        if owner is None:
            general.append(q)
        else:
            asked.setdefault(owner, []).append(q.question)
    context = project_context(ctx)
    descriptions = {m.name: m.description for m in ctx.modules}

    def row(r: Requirement, n: int) -> dict:
        data = {"id": f"R{n}", **{k: v for k, v in r.model_dump(include=set(CONSOLIDATE_FIELDS)).items() if v}}
        return {**data, "open_questions": asked[r.id]} if r.id in asked else data

    def render(module: str, batch: list[Requirement]) -> str:
        rows = [row(r, n) for n, r in enumerate(batch, 1)]
        return prompts.render("requirements_consolidator", title=ctx.title, project_context=context, module=module,
                              description=descriptions.get(module) or "no description",
                              max_requirements=max(1, round(len(batch) / DETAIL_PER_REQUIREMENT)),
                              requirements=json.dumps(rows, indent=1, ensure_ascii=False), **_shared())

    budget = llm.prompt_budget()
    requests: list[tuple[str, list[Requirement]]] = []
    for module, group in _by_module(reqs).items():
        room = budget - len(render(module, [])) if budget is not None else None
        sizes = [len(json.dumps(row(r, 99), indent=1, ensure_ascii=False)) + 4 for r in group]
        pending = [(module, batch) for batch in _even_batches(group, sizes, CONSOLIDATE_BATCH, room)]
        # The estimate above is per requirement; the prompt holds them as one indented list, so check the real text
        # and halve any batch that still does not fit.
        while pending:
            name, batch = pending.pop(0)
            if budget is not None and len(batch) > 1 and len(render(name, batch)) > budget:
                pending[:0] = [(name, batch[:len(batch) // 2]), (name, batch[len(batch) // 2:])]
            else:
                requests.append((name, batch))
    log.info(f"Consolidating {len(reqs)} detailed requirements in {len(requests)} batches")
    results = llm.map(lambda request: llm.complete_json(render(*request), Consolidation), requests)

    merged: list[Requirement] = []  # temporary IDs T1, T2, ... until the final numbering
    rules: list[BusinessRule] = []
    checks: list[ValidationRule] = []
    questions: list[OpenQuestion] = list(general)
    kept = untraceable = verbatim_rules = 0
    for (module, batch), result in zip(requests, results):
        local = {f"R{n}": r for n, r in enumerate(batch, 1)}
        owner: dict[str, str] = {}  # detailed requirement -> the merged requirement that covers it first

        def parts(item) -> list[Requirement]:
            ids = dict.fromkeys(c.strip(" []").upper() for c in item.covers)
            return [local[i] for i in ids if i in local]

        def targets(found: list[Requirement]) -> list[str]:
            return list(dict.fromkeys(owner[r.id] for r in found if r.id in owner))

        for item in result.requirements:
            found = parts(item)
            if not found:
                untraceable += 1
                continue
            priority, basis = _best_priority(found)
            new = Requirement(id=f"T{len(merged) + 1}", module=module, title=item.title, description=item.description,
                              inputs=item.inputs, outputs=item.outputs, acceptance_criteria=item.expected_results,
                              priority=priority, priority_basis=basis, sources=_sources(found),
                              actor=next((r.actor for r in found if r.actor), ""))
            merged.append(new)
            for r in found:
                owner.setdefault(r.id, new.id)
        for r in batch:
            if r.id not in owner:  # not covered by any capability: kept as it is rather than lost
                kept += 1
                merged.append(r.model_copy(update={"id": f"T{len(merged) + 1}"}))
                owner[r.id] = merged[-1].id
        ruled: set[str] = set()
        for item in result.business_rules:
            found = parts(item)
            if found:
                ruled.update(r.id for r in found)
                rules.append(BusinessRule(rule=item.rule, sources=_sources(found), requirements=targets(found)))
            else:
                untraceable += 1
        for item in result.validations:
            found = parts(item)
            if found:
                ruled.update(r.id for r in found)
                checks.append(ValidationRule(check=item.check, on_failure=item.on_failure, sources=_sources(found),
                                             requirements=targets(found)))
            else:
                untraceable += 1
        for r in batch:
            if r.business_rules and r.id not in ruled:  # rules the model did not carry over keep their own words
                verbatim_rules += len(r.business_rules)
                rules += [BusinessRule(rule=text, sources=r.sources, requirements=[owner[r.id]])
                          for text in r.business_rules]
        raised: set[str] = set()
        for item in result.open_questions:
            found = parts(item)
            raised.update(r.id for r in found)
            questions.append(OpenQuestion(question=item.question, related_requirements=targets(found),
                                          sources=_sources(found)))
        for r in batch:
            if r.id not in raised:  # questions and notes the model did not carry over are asked as they were
                texts = [*asked.get(r.id, []), *(f"{r.title}: {n}" for n in r.notes if "No traceable source" not in n)]
                questions += [OpenQuestion(question=text, related_requirements=[owner[r.id]], sources=r.sources)
                              for text in texts]

    # Batches and modules are consolidated separately, so the same capability can come out of two of them.
    renamed: dict[str, str] = {}
    by_temp = {r.id: r for r in merged}

    def survivor(rid: str) -> str:
        # A requirement merged into one that is itself merged later follows the chain to the one that remains.
        while rid in renamed:
            rid = renamed[rid]
        return rid

    for m in near_duplicates(merged):
        keep = survivor(m.keep)
        for rid in m.drop:
            victim = survivor(rid)
            if victim != keep:
                renamed[victim] = keep
                by_temp[keep].sources = list(dict.fromkeys(by_temp[keep].sources + by_temp[victim].sources))
    merged = [r for r in merged if r.id not in renamed]
    # Final numbering in module order; references follow the merges and the new IDs.
    groups = _by_module(merged)
    ordered = [r for m in ctx.modules for r in groups.pop(m.name, [])] + [r for g in groups.values() for r in g]
    final = {r.id: f"FR-{n:03d}" for n, r in enumerate(ordered, 1)}
    final.update({old: final[survivor(old)] for old in renamed})
    for r in ordered:
        r.id = final[r.id]
    for item in [*rules, *checks]:
        item.requirements = list(dict.fromkeys(final.get(rid, rid) for rid in item.requirements))
    for q in questions:
        q.related_requirements = list(dict.fromkeys(final.get(rid, rid) for rid in q.related_requirements))
    position = {r.id: n for n, r in enumerate(ordered)}

    def order(item) -> int:
        return min((position.get(rid, len(position)) for rid in item.requirements), default=len(position))

    rules = sorted(_merge_rules(rules, lambda r: r.rule), key=order)
    checks = sorted(_merge_rules(checks, lambda c: f"{c.check} {c.on_failure}"), key=order)
    log.info(f"Consolidated into {len(ordered)} functional requirements ({kept} kept as written, {len(renamed)} "
             f"near-duplicates merged), {len(rules)} business rules ({verbatim_rules} carried over verbatim), "
             f"{len(checks)} validations; {untraceable} items covering no requirement were discarded")
    return ordered, rules, checks, questions


# --- Agent 9: Writer --------------------------------------------------------------------------

def writer(llm: LLM, ctx: ProjectContext, reqs: list[Requirement]) -> Summary:
    def render(detailed: bool, limit: int | None = None) -> str:
        grouped: dict[str, list[str]] = {m.name: [] for m in ctx.modules}
        for r in reqs:
            grouped.setdefault(r.module, []).append(f"{r.title}: {r.description}" if detailed else r.title)
        if limit is not None:
            grouped = {name: items[:limit] + ([f"and {len(items) - limit} more"] if len(items) > limit else [])
                       for name, items in grouped.items()}
        scope = "; ".join(ctx.scope_in) if detailed else _listed(ctx.scope_in)
        return prompts.render("writer", title=ctx.title, purpose=ctx.purpose, scope=scope or "not stated",
                              requirements=json.dumps(grouped, indent=1, ensure_ascii=False))

    # The summary needs the shape of the system, not every detail: with hundreds of requirements it gets their titles,
    # then the first few per module, whichever is the most that fits.
    budget = llm.prompt_budget()
    prompt = render(True)
    for limit in (None, 20, 10, 5, 3, 1):
        if budget is None or len(prompt) <= budget:
            break
        prompt = render(False, limit)
    return llm.complete_json(prompt, Summary)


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


def assign_ids(spec: Specification, rules: list[BusinessRule], validations: list[ValidationRule],
               known: set[str]) -> None:
    """Gives every supporting item a stable identifier in document order and drops unknown citations."""
    for prefix, items in (("AS", spec.assumptions), ("DEP", spec.dependencies), ("NFR", spec.non_functional),
                          ("BR", rules), ("VR", validations)):
        for n, item in enumerate(items, 1):
            item.id = f"{prefix}-{n:03d}"
    for item in [*spec.assumptions, *spec.dependencies, *spec.statuses, *spec.non_functional, *spec.integrations,
                 *spec.ui_guidelines]:
        item.sources = known_sources(item.sources, known)


def collect_open_questions(ctx: ProjectContext, spec: Specification, consolidated: list[OpenQuestion],
                           reqs: list[Requirement], known: set[str]) -> list[OpenQuestion]:
    """Merges the open questions of every agent (the requirement-level ones already merged by the consolidator) with
    gaps found in the final requirements, without duplicates."""
    req_ids = {r.id for r in reqs}
    questions: list[OpenQuestion] = [*ctx.open_questions, *spec.open_questions, *consolidated]
    for r in reqs:
        if not r.sources:
            questions.append(OpenQuestion(
                question=f"{r.id} ({r.title}) has no traceable source in the material; confirm it with stakeholders.",
                related_requirements=[r.id]))
        questions += [OpenQuestion(question=f"{r.id} ({r.title}): {note}", related_requirements=[r.id],
                                   sources=r.sources) for note in r.notes if "No traceable source" not in note]
        if not r.acceptance_criteria:
            questions.append(OpenQuestion(question=f"Expected results for {r.id} ({r.title}) need to be defined.",
                                          related_requirements=[r.id], sources=r.sources))
    unique: list[OpenQuestion] = []
    keys: list[set[str]] = []
    for q in questions:
        words = _content_words(q.question)
        if not words:
            continue
        related = set(q.related_requirements)
        # Questions about entirely different requirements stay separate even when worded alike
        # (e.g. "Expected results for FR-002 ..." and "... for FR-004 ...").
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
