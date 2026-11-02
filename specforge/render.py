"""Builds the FRD document from the model output.

The LLM produces content; this module owns the template: section order and numbering, tables, identifiers,
priority definitions and traceability status. The same blocks render to Word, Markdown and the web preview.
Long documents are condensed step by step until they fit the page budget (see fit_blocks).
"""
import html
import math
import re
from dataclasses import dataclass
from pathlib import Path

from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.shared import Inches, Pt

from .models import FRD, NOT_SPECIFIED, PRIORITIES, OpenQuestion

NA = NOT_SPECIFIED
NFR_CATEGORIES = ["Performance", "Security", "Availability", "Scalability", "Reliability", "Usability",
                  "Accessibility", "Maintainability", "Auditability", "Data protection"]
UI_AREAS = ["Navigation", "Screens", "Forms", "Tables", "Filters", "Search", "Pagination", "Buttons and actions",
            "Role-based visibility", "Validation messages", "Common behaviour"]
PRIORITY_DEFINITIONS = {
    "Critical": "Essential. The solution cannot go live, or cannot meet a legal or regulatory obligation, without it.",
    "High": "Required for the initial release; a core business process depends on it.",
    "Medium": "Important, but can follow the core functionality or has an acceptable workaround.",
    "Low": "Desirable; can be deferred without significant business impact.",
    "To be confirmed": "The source material does not state a priority. It must be confirmed by stakeholders.",
}


@dataclass
class Block:
    kind: str  # heading | para | label | bullets | numbered | table | note
    text: str = ""
    level: int = 1
    items: list | None = None
    headers: list[str] | None = None
    widths: list[float] | None = None  # relative table column widths; equal when not set
    label: str = ""  # bold lead-in shown before a paragraph's text


@dataclass(frozen=True)
class Detail:
    """How far the document is condensed. Every level keeps every requirement, access rule and open question."""
    compact: bool = False  # Word layout: narrower margins, fixed column widths, 9 pt tables without spacing
    dense: bool = False  # 8 pt tables
    short_refs: bool = False  # sources cited as excerpt ID and page; Appendix A maps document IDs to files
    single_mention: bool = False  # descriptions in sections 8-9, sources in 19, acceptance criteria in 20, once each
    brief_use_cases: bool = False  # each use case as a few labelled paragraphs instead of label-and-list pairs
    use_case_table: bool = False  # one table row per use case instead of a subsection
    use_case_list: bool = False  # that row gives only the name, roles and linked requirements


def _or_na(value) -> str:
    if isinstance(value, (list, tuple)):
        value = "\n".join(str(v) for v in value if str(v).strip())
    return str(value).strip() or NA


def _numbered(items: list[str]) -> str:
    return "\n".join(f"{n}. {x}" for n, x in enumerate(items, 1)) if items else NA


class _Refs:
    def __init__(self, chunk_cites: dict[str, str], short: bool = False):
        self.cites = chunk_cites
        self.short = short

    def _short(self, source: str) -> str:
        _, found, page = self.cites.get(source, "").rpartition(", p.")
        return f"{source} p.{page}" if found else source

    def __call__(self, sources: list[str]) -> str:
        if self.short:
            return ", ".join(self._short(s) for s in sources) or NA
        return "\n".join(f"{self.cites.get(s, s)} [{s}]" for s in sources) or NA


def _paragraphs(text: str) -> list[Block]:
    parts = [p.strip() for p in re.split(r"\n\s*\n", text or "") if p.strip()]
    return [Block("para", p) for p in parts] or [Block("para", NA)]


def _list_or_na(items: list[str], kind: str = "bullets") -> Block:
    items = [i for i in items if str(i).strip()]
    return Block(kind, items=items) if items else Block("para", NA)


def _covered(names: list[str], found: list[str]) -> list[str]:
    """Template categories with no matching entry in the sources."""
    found_l = [f.lower() for f in found]
    return [n for n in names if not any(n.lower().split()[0] in f or f in n.lower() for f in found_l)]


def _status(req_id: str, sources: list[str], questions: list[OpenQuestion]) -> str:
    if not sources:
        return "No source: to be confirmed"
    if any(req_id in q.related_requirements for q in questions):
        return "Pending clarification"
    return "Confirmed"


def _priority(item) -> str:
    return f"{item.priority}\n({item.priority_basis})" if item.priority_basis and item.priority != "To be confirmed" \
        else item.priority


def _use_case(uc, trace: str) -> list[Block]:
    return [Block("label", "User Story:"), Block("para", _or_na(uc.user_story)),
            Block("label", "User Roles:"), Block("para", ", ".join(uc.roles) or NA),
            Block("label", "Preconditions:"), _list_or_na(uc.preconditions),
            Block("label", "Actions Performed:"), _list_or_na(uc.actions, "numbered"),
            Block("label", "Business Rules:"), _list_or_na(uc.business_rules),
            Block("label", "Expected Result:"), Block("para", _or_na(uc.expected_result)),
            Block("label", "Exception / Error Handling:"), _list_or_na(uc.exceptions),
            Block("label", "Source Traceability:"), Block("para", trace)]


def _brief_use_case(uc, trace: str) -> list[Block]:
    """The same fields as _use_case, run together; empty fields are named once instead of one line each."""
    joined = lambda items: "; ".join(str(i).strip() for i in items if str(i).strip())  # noqa: E731
    actions = " ".join(f"{n}) {a}" for n, a in enumerate([a for a in uc.actions if str(a).strip()], 1))
    fields = {"User Story:": uc.user_story.strip(), "User Roles:": ", ".join(uc.roles),
              "Preconditions:": joined(uc.preconditions), "Actions Performed:": actions,
              "Business Rules:": joined(uc.business_rules), "Expected Result:": uc.expected_result.strip(),
              "Exception / Error Handling:": joined(uc.exceptions)}
    blocks = [Block("para", value, label=name) for name, value in fields.items() if value]
    missing = [name.rstrip(":") for name, value in fields.items() if not value]
    if missing:
        blocks.append(Block("para", f"{NA}: {', '.join(missing)}."))
    return blocks + [Block("para", trace, label="Source Traceability:")]


def build_blocks(frd: FRD, chunk_cites: dict[str, str], detail: Detail = Detail()) -> list[Block]:
    ctx, spec, info = frd.context, frd.specification, frd.info
    refs = _Refs(chunk_cites, detail.short_refs)
    reqs, rbar, use_cases, questions = frd.requirements, frd.access.access_requirements, frd.use_cases, frd.open_questions
    signoff = [p for p in ctx.people if p.signoff_authority]
    team = [p for p in ctx.people if not p.signoff_authority]
    uc_by_req: dict[str, list[str]] = {}
    for uc in use_cases:
        for rid in uc.requirements:
            uc_by_req.setdefault(rid, []).append(uc.id if detail.use_case_list else f"{uc.id} {uc.name}")
    b: list[Block] = [Block("heading", info.title, 0)]

    b.append(Block("heading", "1. Document Information", 1))
    b.append(Block("table", headers=["Field", "Detail"], items=[
        ["Document Title", info.title], ["Prepared By", _or_na(info.prepared_by)],
        ["Date", info.date], ["Version", info.version]], widths=[1, 3]))

    b.append(Block("heading", "2. Stakeholder – Document Signoff Authority", 1))
    b.append(Block("table", headers=["Stakeholder Name", "Title", "Sign-off Date", "Contact Information"], items=[
        [p.name, _or_na(p.title), "Pending", _or_na([p.email, p.phone])] for p in signoff]
        or [[NA, NA, "Pending", NA]]))

    b.append(Block("heading", "3. Team Contact Information", 1))
    b.append(Block("table", headers=["Name", "Title", "Email"],
                   items=[[p.name, _or_na(p.title), _or_na(p.email)] for p in team] or [[NA, NA, NA]]))

    b.append(Block("heading", "4. Revision History", 1))
    b.append(Block("table", headers=["Version", "Date", "Author", "Description of Change"], items=[
        [info.version, info.date, _or_na(info.prepared_by),
         f"Initial draft generated from {len(frd.sources)} source document(s)."]]))

    b.append(Block("heading", "5. Objective", 1))
    b += _paragraphs(frd.summary.objective)

    b.append(Block("heading", "6. Overview", 1))
    b += _paragraphs(frd.summary.overview)
    b.append(Block("heading", "6.1 Purpose of the Initiative", 2))
    b += _paragraphs(frd.summary.initiative_purpose or ctx.purpose)
    b.append(Block("heading", "6.2 In-Scope", 2))
    b.append(_list_or_na(ctx.scope_in))
    b.append(Block("heading", "6.3 Out-of-Scope", 2))
    b.append(_list_or_na(ctx.scope_out))

    b.append(Block("heading", "7. End User Roles", 1))
    b.append(Block("table", headers=["Role", "Description", "Responsibilities", "Access / Restrictions", "Source Reference"],
                   items=[[r.role, _or_na(r.description), _or_na(r.responsibilities), _or_na(r.access), refs(r.sources)]
                          for r in ctx.roles] or [[NA, NA, NA, NA, NA]], widths=[1.2, 2, 2.5, 2, 1.5]))

    b.append(Block("heading", "8. Functional Requirements Summary", 1))
    if detail.single_mention:
        b.append(Block("para", "Acceptance criteria for each requirement are listed in section 20 and its source "
                               "references in section 19."))
        b.append(Block("table", headers=["Requirement ID", "Requirement Description", "Priority", "Module"],
                       items=[[r.id, r.description, _priority(r), r.module] for r in reqs] or [[NA, NA, NA, NA]],
                       widths=[0.9, 5, 1.1, 1.4]))
    else:
        b.append(Block("table", headers=["Requirement ID", "Requirement Description", "Priority", "Module",
                                         "Acceptance Criteria", "Source Reference"],
                       items=[[r.id, r.description, _priority(r), r.module, _numbered(r.acceptance_criteria),
                               refs(r.sources)] for r in reqs] or [[NA, NA, NA, NA, NA, NA]],
                       widths=[0.9, 3, 1.1, 1.1, 3, 1.6]))

    b.append(Block("heading", "9. Role-Based Access Summary", 1))
    if not rbar:
        b.append(Block("para", f"{NA}: no role-based access requirements could be derived from the sources."))
    elif detail.single_mention:
        b.append(Block("table", headers=["Requirement ID", "Authorization Requirement", "Priority", "Module"],
                       items=[[a.id, a.requirement, _priority(a), _or_na(a.module)] for a in rbar],
                       widths=[0.9, 5, 1.1, 1.4]))
    else:
        b.append(Block("table", headers=["Requirement ID", "Authorization Requirement", "Priority", "Module",
                                         "Acceptance Criteria", "Source Reference"],
                       items=[[a.id, a.requirement, _priority(a), _or_na(a.module), _numbered(a.acceptance_criteria),
                               refs(a.sources)] for a in rbar], widths=[0.9, 3, 1.1, 1.1, 3, 1.6]))

    b.append(Block("heading", "10. Detailed Functional Requirements", 1))
    if not use_cases:
        b.append(Block("para", NA))
    elif detail.use_case_list:
        b.append(Block("para", "Each use case is listed with the requirements it covers. User stories, steps, "
                               "preconditions, business rules, expected results and exception handling are in "
                               "FRD_full.docx."))
        b.append(Block("table", headers=["ID", "Use Case", "User Roles", "Requirements"],
                       items=[[uc.id, uc.name, ", ".join(uc.roles) or NA, ", ".join(uc.requirements)]
                              for uc in use_cases], widths=[0.8, 2.8, 3.2, 1.2]))
    elif detail.use_case_table:
        b.append(Block("para", "Each use case is summarised in one row. The steps, preconditions, business rules and "
                               "exception handling of every use case are in FRD_full.docx."))
        b.append(Block("table", headers=["ID", "Use Case", "User Roles", "User Story", "Expected Result", "Requirements"],
                       items=[[uc.id, uc.name, ", ".join(uc.roles) or NA, _or_na(uc.user_story),
                               _or_na(uc.expected_result), ", ".join(uc.requirements)] for uc in use_cases],
                       widths=[0.8, 1.6, 1.2, 2.6, 2.4, 1.1]))
    for i, uc in enumerate([] if detail.use_case_table else use_cases, 1):
        b.append(Block("heading", f"10.{i} Use Case: {uc.name} ({uc.id})", 2))
        if detail.single_mention:
            trace = f"Requirements: {', '.join(uc.requirements)} (sources in section 19)."
        else:
            trace = (f"Requirements: {', '.join(uc.requirements)}. Sources: "
                     + (refs(uc.sources).replace(chr(10), '; ') if uc.sources else NA) + ".")
        b += _brief_use_case(uc, trace) if detail.brief_use_cases else _use_case(uc, trace)

    b.append(Block("heading", "11. Role-Based Access Matrix", 1))
    b.append(Block("table", headers=["Role", "Access Scope", "Allowed Actions", "Expected Restrictions", "Source Reference"],
                   items=[[m.role, _or_na(m.scope), _or_na(m.allowed_actions), _or_na(m.restrictions), refs(m.sources)]
                          for m in frd.access.matrix] or [[NA, NA, NA, NA, NA]], widths=[1.2, 1.5, 2.6, 2.6, 1.5]))

    b.append(Block("heading", "12. Assumptions and Dependencies", 1))
    b.append(Block("heading", "12.1 Assumptions", 2))
    b.append(Block("table", headers=["ID", "Assumption", "Source Reference"],
                   items=[[a.id, a.assumption, refs(a.sources)] for a in spec.assumptions] or [[NA, NA, NA]],
                   widths=[0.9, 4.5, 1.7]))
    b.append(Block("heading", "12.2 Dependencies", 2))
    b.append(Block("table", headers=["ID", "Dependency", "Description", "Source Reference"],
                   items=[[d.id, d.dependency, _or_na(d.description), refs(d.sources)] for d in spec.dependencies]
                   or [[NA, NA, NA, NA]], widths=[0.9, 1.8, 3, 1.7]))

    b.append(Block("heading", "13. Status Definitions", 1))
    if spec.statuses:
        b.append(Block("table", headers=["Status", "Description", "Applicable Transition or Condition", "Source Reference"],
                       items=[[s.status, _or_na(s.description), _or_na(s.transition), refs(s.sources)]
                              for s in spec.statuses], widths=[1.2, 2.5, 2.5, 1.7]))
    else:
        b.append(Block("para", f"{NA}: the sources define no workflow statuses."))

    b.append(Block("heading", "14. Priority Definitions", 1))
    b.append(Block("table", headers=["Priority", "Definition", "Functional", "Access"], items=[
        [p, PRIORITY_DEFINITIONS[p], str(sum(r.priority == p for r in reqs)), str(sum(a.priority == p for a in rbar))]
        for p in PRIORITIES], widths=[1.2, 4.6, 1, 0.9]))
    b.append(Block("para", "Priorities are assigned only where the source material states or clearly implies them; "
                           "the source wording is shown beneath each priority. Source terms are mapped as follows: "
                           "critical, blocker or legally required to Critical; must have, mandatory or P1 to High; "
                           "should have or P2 to Medium; could have, nice to have or P3 to Low."))

    b.append(Block("heading", "15. Non-Functional Requirements", 1))
    if spec.non_functional:
        b.append(Block("table", headers=["ID", "Category", "Requirement", "Source Reference"],
                       items=[[n.id, n.category, n.requirement, refs(n.sources)] for n in spec.non_functional],
                       widths=[0.9, 1.3, 4, 1.7]))
    missing = _covered(NFR_CATEGORIES, [n.category for n in spec.non_functional])
    if missing:
        b.append(Block("para", f"{NA} for: {', '.join(missing)}."))

    b.append(Block("heading", "16. Integration Requirements", 1))
    if not spec.integrations:
        b.append(Block("para", f"{NA}: the sources describe no system integrations."))
    for i, g in enumerate(spec.integrations, 1):
        b.append(Block("heading", f"16.{i} {g.system}", 2))
        b.append(Block("table", headers=["Attribute", "Detail"], items=[
            ["Integrated System", g.system], ["Purpose", _or_na(g.purpose)], ["Data Exchanged", _or_na(g.data_exchanged)],
            ["Integration Direction", _or_na(g.direction)], ["Authentication / Authorization", _or_na(g.authentication)],
            ["Trigger or Frequency", _or_na(g.trigger)], ["Error Handling", _or_na(g.error_handling)],
            ["Dependency", _or_na(g.dependency)], ["Source Reference", refs(g.sources)]], widths=[1, 3]))

    b.append(Block("heading", "17. UI and Interaction Guidelines", 1))
    if spec.ui_standards:
        b.append(Block("para", f"Existing UI standards: {spec.ui_standards}"))
    if spec.ui_guidelines:
        b.append(Block("table", headers=["Area", "Guideline", "Source Reference"],
                       items=[[u.area, u.guideline, refs(u.sources)] for u in spec.ui_guidelines],
                       widths=[1.3, 4.5, 1.7]))
    missing = _covered(UI_AREAS, [u.area for u in spec.ui_guidelines])
    if missing:
        b.append(Block("para", f"{NA} for: {', '.join(missing)}."))

    b.append(Block("heading", "18. Open Questions and Clarifications", 1))
    if detail.single_mention and questions and all(q.status == "Open" for q in questions):
        # Columns that say the same thing on every row are stated once instead.
        owners = any(q.owner.strip() for q in questions)
        b.append(Block("para", "Every question below is open." + ("" if owners else " The sources name no owners.")))
        b.append(Block("table", headers=["ID", "Question / Clarification Required", "Related Requirement", "Source"]
                       + (["Owner"] if owners else []),
                       items=[[q.id, q.question, ", ".join(q.related_requirements) or "General", refs(q.sources)]
                              + ([_or_na(q.owner)] if owners else []) for q in questions],
                       widths=[0.8, 4.6, 1.1, 1.7] + ([1] if owners else [])))
    else:
        b.append(Block("table", headers=["ID", "Question / Clarification Required", "Related Requirement", "Source",
                                         "Status", "Owner"],
                       items=[[q.id, q.question, ", ".join(q.related_requirements) or "General", refs(q.sources),
                               q.status, _or_na(q.owner)] for q in questions]
                       or [["None", "No open questions were raised.", "", "", "", ""]],
                       widths=[0.8, 4, 1.1, 1.7, 0.8, 1]))

    b.append(Block("heading", "19. Requirements Traceability Matrix", 1))
    if detail.single_mention:
        b.append(Block("para", "Requirement descriptions are in sections 8 and 9 and acceptance criteria in section 20."))
        b.append(Block("table", headers=["Requirement ID", "Source Document / Source Reference", "Related Use Case",
                                         "Status"],
                       items=[[r.id, refs(r.sources), "\n".join(uc_by_req.get(r.id, [])) or "None",
                               _status(r.id, r.sources, questions)] for r in reqs]
                       + [[a.id, refs(a.sources), "None", _status(a.id, a.sources, questions)] for a in rbar],
                       widths=[0.9, 2.6, 3, 1.3]))
    else:
        b.append(Block("table", headers=["Requirement ID", "Requirement", "Source Document / Source Reference",
                                         "Related Use Case", "Acceptance Criteria", "Status"],
                       items=[[r.id, r.title, refs(r.sources), "\n".join(uc_by_req.get(r.id, [])) or "None",
                               f"{len(r.acceptance_criteria)} criteria (section 20)" if r.acceptance_criteria
                               else "To be defined", _status(r.id, r.sources, questions)] for r in reqs]
                       + [[a.id, a.requirement, refs(a.sources), "None",
                           f"{len(a.acceptance_criteria)} criteria (section 20)" if a.acceptance_criteria
                           else "To be defined", _status(a.id, a.sources, questions)] for a in rbar],
                       widths=[0.9, 2.2, 1.8, 1.8, 1.1, 1.1]))

    b.append(Block("heading", "20. Acceptance Criteria", 1))
    b.append(Block("para", "Each criterion describes observable system behaviour that testers and stakeholders can verify."))
    # Access requirements are full sentences; once they are in section 9, their ID is enough here.
    access_name = (lambda a: "See section 9") if detail.single_mention else (lambda a: a.requirement)
    b.append(Block("table", headers=["Requirement ID", "Requirement", "Acceptance Criteria"],
                   items=[[r.id, r.title, _numbered(r.acceptance_criteria)] for r in reqs]
                   + [[a.id, access_name(a), _numbered(a.acceptance_criteria)] for a in rbar], widths=[0.9, 1.8, 5.2]))

    b.append(Block("heading", "21. Document Signoff", 1))
    b.append(Block("table", headers=["Stakeholder Name", "Role / Title", "Approval Status", "Sign-off Date", "Comments"],
                   items=[[p.name, _or_na(p.title), "Pending", "", ""] for p in signoff] or [[NA, NA, "Pending", "", ""]]))

    b.append(Block("heading", "Appendix A. Source Documents", 1))
    processed = [f for f in frd.files if f.status == "processed"]
    b.append(Block("table", headers=["ID", "Document", "Type", "Passages"],
                   items=[[f.doc_id, f.path, f.type, str(f.passages)] for f in processed]
                   or [[k, v, "", ""] for k, v in frd.sources.items()], widths=[0.6, 4, 0.8, 0.8]))
    excluded = [f for f in frd.files if f.status in ("skipped", "duplicate", "failed")]
    if excluded:
        b.append(Block("heading", "Appendix B. Files Not Included", 1))
        b.append(Block("para", "These input files were not used to build this document."))
        b.append(Block("table", headers=["File", "Status", "Reason"],
                       items=[[f.path, f.status.capitalize(), f.reason] for f in excluded]))
    return b


# --- Page budget -------------------------------------------------------------------------------

# Each level condenses more than the one before: layout first, then repetition, and only at the end detail.
LEVELS = [
    Detail(),
    Detail(compact=True),
    Detail(compact=True, short_refs=True),
    Detail(compact=True, short_refs=True, single_mention=True),
    Detail(compact=True, short_refs=True, single_mention=True, brief_use_cases=True),
    Detail(compact=True, short_refs=True, single_mention=True, brief_use_cases=True, use_case_table=True),
    Detail(compact=True, short_refs=True, single_mention=True, brief_use_cases=True, use_case_table=True,
           use_case_list=True),
    Detail(compact=True, dense=True, short_refs=True, single_mention=True, brief_use_cases=True, use_case_table=True,
           use_case_list=True),
]


@dataclass(frozen=True)
class _Page:
    """Word page geometry in points, for estimating length without opening Word."""
    width: float  # text width
    height: float  # text height
    line: float  # body text line height
    gap: float  # space after a paragraph
    cell_line: float  # table text line height
    cell_gap: float  # space after each table cell paragraph, plus cell padding
    cell_char: float  # average character width of table text


_FULL_PAGE = _Page(432, 648, 15.5, 10, 15.5, 11, 5.0)  # python-docx defaults: 1.25" side margins
_COMPACT_PAGE = _Page(504, 684, 13, 4, 11, 2, 4.3)  # 0.75" margins, 9 pt tables
_DENSE_PAGE = _Page(504, 684, 13, 4, 9.8, 2, 3.85)  # the same with 8 pt tables
_BODY_CHAR = 5.0  # average width of a 10.5 pt Calibri character
_HEADING = {0: 55, 1: 45, 2: 32}


def _page(detail: Detail) -> _Page:
    return _DENSE_PAGE if detail.dense else _COMPACT_PAGE if detail.compact else _FULL_PAGE


def _lines(text, chars: float) -> int:
    return sum(max(1, math.ceil(len(part) / chars)) for part in str(text).split("\n"))


def _fractions(blk: Block, fixed: bool = True) -> list[float]:
    widths = blk.widths if blk.widths and fixed else [1] * len(blk.headers)
    return [w / sum(widths) for w in widths]


def estimate_pages(blocks: list[Block], detail: Detail = Detail()) -> float:
    page = _page(detail)
    chars = page.width / _BODY_CHAR
    used = 0.0
    for blk in blocks:
        if blk.kind == "heading":
            used += _HEADING[min(blk.level, 2)]
        elif blk.kind in ("para", "label", "note"):
            used += _lines(f"{blk.label} {blk.text}", chars) * page.line + page.gap
        elif blk.kind in ("bullets", "numbered"):
            used += sum(_lines(item, chars - 6) * page.line + page.gap for item in blk.items)
        elif blk.kind == "table":
            cols = [max(3.0, f * page.width / page.cell_char - 2) for f in _fractions(blk, detail.compact)]
            for row in [blk.headers, *blk.items]:
                used += max(_lines(cell, n) for cell, n in zip(row, cols)) * page.cell_line + page.cell_gap
            used += page.line + page.gap  # the empty paragraph after each table
    return used / page.height


def _condensed_note(detail: Detail, max_pages: int) -> str:
    changes = ["set in a compact layout" + (" with 8 pt tables" if detail.dense else "")]
    if detail.short_refs:
        changes.append("sources are cited by excerpt ID and page (Appendix A lists the documents)")
    if detail.single_mention:
        changes.append("acceptance criteria are listed once (section 20) and source references once (section 19)")
    if detail.brief_use_cases and not detail.use_case_table:
        changes.append("use case fields are run together")
    if detail.use_case_list:
        changes.append("use cases are listed with the requirements they cover")
    elif detail.use_case_table:
        changes.append("each use case is summarised in one row")
    return (f"This document is condensed to about {max_pages} pages: {'; '.join(changes)}. Every requirement, access "
            "rule and open question is included. The uncondensed version is FRD_full.docx.")


def fit_blocks(frd: FRD, chunk_cites: dict[str, str], max_pages: int | None) -> tuple[list[Block], Detail, float]:
    """The least condensed document estimated to fit `max_pages` (no limit when 0 or None).
    When even the last level is longer, that level is returned; the caller can compare the estimate."""
    for detail in LEVELS:
        blocks = build_blocks(frd, chunk_cites, detail)
        pages = estimate_pages(blocks, detail)
        if not max_pages or pages <= max_pages:
            break
    if detail != LEVELS[0]:
        blocks.insert(1, Block("note", _condensed_note(detail, max_pages)))
    return blocks, detail, pages


# --- Markdown ----------------------------------------------------------------------------------

def _md_cell(text: str) -> str:
    return html.escape(str(text), quote=False).replace("|", "\\|").replace("\n", "<br>")


def to_markdown(blocks: list[Block]) -> str:
    out: list[str] = []
    for blk in blocks:
        if blk.kind == "heading":
            out.append(f"{'#' * (blk.level + 1)} {blk.text}")
        elif blk.kind == "para":
            out.append(f"**{blk.label}** {blk.text}" if blk.label else blk.text)
        elif blk.kind == "label":
            out.append(f"**{blk.text}**")
        elif blk.kind == "note":
            out.append(f"> {blk.text}")
        elif blk.kind == "bullets":
            out.append("\n".join(f"- {x}" for x in blk.items))
        elif blk.kind == "numbered":
            out.append("\n".join(f"{n}. {x}" for n, x in enumerate(blk.items, 1)))
        elif blk.kind == "table":
            rows = [blk.headers, ["---"] * len(blk.headers), *blk.items]
            out.append("\n".join("| " + " | ".join(c if c == "---" else _md_cell(c) for c in row) + " |" for row in rows))
    return "\n\n".join(out) + "\n"


# --- Word --------------------------------------------------------------------------------------

def to_docx(blocks: list[Block], path: Path, detail: Detail = Detail()) -> None:
    doc = Document()
    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(10.5)
    compact = detail.compact
    cell_style = None
    if compact:
        for section in doc.sections:
            section.left_margin = section.right_margin = section.top_margin = section.bottom_margin = Inches(0.75)
        normal.paragraph_format.space_after = Pt(4)
        normal.paragraph_format.line_spacing = 1.0
        cell_style = doc.styles.add_style("Table Text", WD_STYLE_TYPE.PARAGRAPH)
        cell_style.base_style = normal
        cell_style.font.size = Pt(8 if detail.dense else 9)
        cell_style.paragraph_format.space_after = Pt(0)
    section = doc.sections[0]
    text_width = section.page_width - section.left_margin - section.right_margin
    for blk in blocks:
        if blk.kind == "heading":
            doc.add_heading(blk.text, level=blk.level)
        elif blk.kind == "para" and blk.label:
            p = doc.add_paragraph()
            p.add_run(f"{blk.label} ").bold = True
            p.add_run(blk.text)
        elif blk.kind == "para":
            doc.add_paragraph(blk.text)
        elif blk.kind == "label":
            doc.add_paragraph().add_run(blk.text).bold = True
        elif blk.kind == "note":
            doc.add_paragraph().add_run(blk.text).italic = True
        elif blk.kind == "bullets":
            for item in blk.items:
                doc.add_paragraph(str(item), style="List Bullet")
        elif blk.kind == "numbered":
            # Word's "List Number" style keeps counting across lists, so number explicitly.
            for n, item in enumerate(blk.items, 1):
                doc.add_paragraph(f"{n}. {item}")
        elif blk.kind == "table":
            table = doc.add_table(rows=1, cols=len(blk.headers))
            table.style = "Table Grid"
            for cell, h in zip(table.rows[0].cells, blk.headers):
                cell.text = h
                cell.paragraphs[0].runs[0].bold = True
            for row in blk.items:
                for cell, value in zip(table.add_row().cells, row):
                    cell.text = str(value)
            if compact:
                # Fixed widths keep the page estimate close to Word; the full layout leaves sizing to Word.
                table.autofit = False
                widths = [int(text_width * f) for f in _fractions(blk)]
                for row in table.rows:
                    for cell, width in zip(row.cells, widths):
                        cell.width = width
                        cell.paragraphs[0].style = cell_style
            doc.add_paragraph()
    doc.save(path)


# --- HTML preview ------------------------------------------------------------------------------

def to_html(blocks: list[Block]) -> str:
    """A fragment for the web preview. Every piece of text is escaped; sections get ids for navigation."""
    e = lambda t: html.escape(str(t)).replace("\n", "<br>")  # noqa: E731
    out: list[str] = []
    section = 0
    open_section = False
    for blk in blocks:
        if blk.kind == "heading" and blk.level == 0:
            continue
        if blk.kind == "heading" and blk.level == 1:
            if open_section:
                out.append("</section>")
            section += 1
            out.append(f'<section id="sec-{section}"><h2>{e(blk.text)}</h2>')
            open_section = True
        elif blk.kind == "heading":
            out.append(f"<h{blk.level + 1}>{e(blk.text)}</h{blk.level + 1}>")
        elif blk.kind == "para":
            cls = ' class="na"' if blk.text.startswith(NA) else ""
            lead = f"<strong>{e(blk.label)}</strong> " if blk.label else ""
            out.append(f"<p{cls}>{lead}{e(blk.text)}</p>")
        elif blk.kind == "label":
            out.append(f'<p class="label">{e(blk.text)}</p>')
        elif blk.kind == "note":
            out.append(f'<p class="note">{e(blk.text)}</p>')
        elif blk.kind in ("bullets", "numbered"):
            tag = "ul" if blk.kind == "bullets" else "ol"
            out.append(f"<{tag}>" + "".join(f"<li>{e(x)}</li>" for x in blk.items) + f"</{tag}>")
        elif blk.kind == "table":
            head = "".join(f"<th>{e(h)}</th>" for h in blk.headers)
            rows = "".join("<tr>" + "".join(f"<td>{e(c)}</td>" for c in row) + "</tr>" for row in blk.items)
            out.append(f'<div class="table-wrap"><table><thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table></div>')
    if open_section:
        out.append("</section>")
    return "\n".join(out)
