"""Builds the FRD document from the model output.

The LLM produces content; this module owns the template: the nine sections of the concise FRD (Introduction to
Open Questions), their tables, identifiers and source references. The same blocks render to Word, Markdown and the
web preview. A document longer than the page budget is set more compactly (see fit_blocks); nothing is left out.
"""
import html
import math
import re
from dataclasses import dataclass
from pathlib import Path

from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.shared import Inches, Pt

from .models import FRD, NOT_SPECIFIED

NA = NOT_SPECIFIED
NOT_STATED = "Not stated"
PRIORITY_NOTE = ("Priorities are given only where the sources state or clearly imply them, with the source wording "
                 "beneath; \"To be confirmed\" means the sources state none. Source references such as D1-004 identify "
                 "passages of the source documents listed in section 1.")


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
    """How far the document is condensed. Every level keeps every requirement, rule, validation and question."""
    compact: bool = False  # Word layout: narrower margins, fixed column widths, 9 pt tables without spacing
    dense: bool = False  # 8 pt tables
    short_refs: bool = False  # sources cited as ranges of excerpt IDs, without page numbers


def _or_na(value) -> str:
    if isinstance(value, (list, tuple)):
        value = "\n".join(str(v) for v in value if str(v).strip())
    return str(value).strip() or NA


def _numbered(items: list[str]) -> str:
    return "\n".join(f"{n}. {x}" for n, x in enumerate(items, 1)) if items else NOT_STATED


_ID = re.compile(r"([A-Z]+\d*)-(\d+)$")


def _ranges(ids: list[str]) -> str:
    """Runs of consecutive IDs written once: D1-001, D1-002, D1-003, D1-007 -> "D1-001–003, D1-007"."""
    parsed = sorted({(m.group(1), int(m.group(2)), len(m.group(2))) for i in ids if (m := _ID.match(i))},
                    key=lambda p: (len(p[0]), p[0], p[1]))
    out, i = [], 0
    while i < len(parsed):
        prefix, n, width = parsed[i]
        j = i
        while j + 1 < len(parsed) and parsed[j + 1][0] == prefix and parsed[j + 1][1] == parsed[j][1] + 1:
            j += 1
        first = f"{prefix}-{n:0{width}d}"
        out.append(first if j == i else f"{first}–{parsed[j][1]:0{parsed[j][2]}d}")
        i = j + 1
    return ", ".join(out + [i for i in dict.fromkeys(ids) if not _ID.match(i)])


class _Refs:
    """Source references: excerpt IDs, with page numbers when they are few and the layout is not condensed."""

    def __init__(self, chunk_cites: dict[str, str], short: bool = False):
        self.cites = chunk_cites
        self.short = short

    def __call__(self, sources: list[str]) -> str:
        if not sources:
            return NA
        if self.short or len(sources) > 4:
            return _ranges(sources)
        pages = [self.cites.get(s, "").rpartition(", p.") for s in sources]
        return ", ".join(f"{s} (p.{page})" if found else s for s, (_, found, page) in zip(sources, pages))


def _paragraphs(text: str) -> list[Block]:
    parts = [p.strip() for p in re.split(r"\n\s*\n", text or "") if p.strip()]
    return [Block("para", p) for p in parts] or [Block("para", NA)]


def _list_or_na(items: list[str], kind: str = "bullets") -> Block:
    items = [i for i in items if str(i).strip()]
    return Block(kind, items=items) if items else Block("para", NA)


def _priority(item) -> str:
    return f"{item.priority}\n({item.priority_basis})" if item.priority_basis and item.priority != "To be confirmed" \
        else item.priority


def _io(req) -> str:
    parts = [f"In: {'; '.join(req.inputs)}" if req.inputs else "", f"Out: {'; '.join(req.outputs)}" if req.outputs else ""]
    return "\n".join(p for p in parts if p) or NOT_STATED


def _data_items(reqs) -> list[list[str]]:
    """Section 7: every input and output named by the requirements, once, with the requirements that use it."""
    items: dict[str, list] = {}
    for r in reqs:
        for kind, names in (("Input", r.inputs), ("Output", r.outputs)):
            for name in names:
                entry = items.setdefault(" ".join(name.lower().split()), [name, set(), []])
                entry[1].add(kind)
                entry[2].append(r.id)
    return [[name, " / ".join(sorted(kinds)), _ranges(ids)] for name, kinds, ids in items.values()]


def _table(b: list[Block], headers: list[str], rows: list[list], widths: list[float], empty: str) -> None:
    b.append(Block("table", headers=headers, items=rows, widths=widths) if rows else Block("para", f"{NA}: {empty}"))


def build_blocks(frd: FRD, chunk_cites: dict[str, str], detail: Detail = Detail()) -> list[Block]:
    """The concise FRD: nine sections, each item stated once, every item with its source references."""
    ctx, spec, info, summary = frd.context, frd.specification, frd.info, frd.summary
    refs = _Refs(chunk_cites, detail.short_refs)
    reqs, questions = frd.requirements, frd.open_questions
    processed = [f for f in frd.files if f.status == "processed"]
    excluded = [f for f in frd.files if f.status in ("skipped", "duplicate", "failed")]
    groups: dict[str, list] = {}
    for r in reqs:
        groups.setdefault(r.module, []).append(r)
    descriptions = {m.name: m.description for m in ctx.modules}
    b: list[Block] = [Block("heading", info.title, 0)]

    b.append(Block("heading", "1. Introduction", 1))
    b += _paragraphs(summary.objective)
    sources = [f"{f.doc_id}: {f.path}" for f in processed] or [f"{k}: {v}" for k, v in frd.sources.items()]
    b.append(Block("table", headers=["Field", "Detail"], items=[
        ["Document", info.title], ["Prepared By", _or_na(info.prepared_by)], ["Date", info.date],
        ["Version", info.version], ["Source Documents", _or_na(sources)]], widths=[1, 3]))
    if excluded:
        b.append(Block("para", "; ".join(f"{f.path} ({f.status}: {f.reason})" for f in excluded) + ".",
                       label="Files not used:"))

    b.append(Block("heading", "2. Purpose and Scope", 1))
    b += _paragraphs(summary.initiative_purpose or ctx.purpose)
    b.append(Block("heading", "2.1 In Scope", 2))
    b.append(_list_or_na(ctx.scope_in))
    b.append(Block("heading", "2.2 Out of Scope", 2))
    b.append(_list_or_na(ctx.scope_out))

    b.append(Block("heading", "3. System Overview", 1))
    b += _paragraphs(summary.overview)
    b.append(Block("heading", "3.1 Modules", 2))
    _table(b, ["Module", "Description", "Requirements"],
           [[name, _or_na(descriptions.get(name, "")), _ranges([r.id for r in group])] for name, group in groups.items()],
           [1.6, 4.6, 1.2], "no modules were identified.")
    if ctx.roles:
        b.append(Block("heading", "3.2 User Roles", 2))
        b.append(Block("table", headers=["Role", "Description", "Source"],
                       items=[[r.role, _or_na(r.description), refs(r.sources)] for r in ctx.roles], widths=[1.4, 4.8, 1.2]))
    if spec.integrations:
        b.append(Block("heading", f"3.{3 if ctx.roles else 2} External Interfaces", 2))
        b.append(Block("table", headers=["System", "Purpose", "Direction", "Source"],
                       items=[[g.system, _or_na(g.purpose), _or_na(g.direction), refs(g.sources)]
                              for g in spec.integrations], widths=[1.4, 3.8, 1, 1.2]))

    b.append(Block("heading", "4. Functional Requirements", 1))
    b.append(Block("para", PRIORITY_NOTE))
    if not reqs:
        b.append(Block("para", NA))
    for i, (name, group) in enumerate(groups.items(), 1):
        b.append(Block("heading", f"4.{i} {name}", 2))
        b.append(Block("table", headers=["ID", "Requirement", "Inputs / Outputs", "Expected Results", "Priority", "Source"],
                       items=[[r.id, f"{r.title}\n{r.description}", _io(r), _numbered(r.acceptance_criteria),
                               _priority(r), refs(r.sources)] for r in group], widths=[0.7, 2.9, 1.5, 2.4, 0.9, 1.1]))

    b.append(Block("heading", "5. Business Rules", 1))
    _table(b, ["ID", "Business Rule", "Applies To", "Source"],
           [[r.id, r.rule, _ranges(r.requirements) or NA, refs(r.sources)] for r in frd.business_rules],
           [0.7, 5, 1, 1.1], "the sources state no business rules.")

    b.append(Block("heading", "6. Validation and Exception Handling", 1))
    _table(b, ["ID", "Validation", "On Failure", "Applies To", "Source"],
           [[v.id, v.check, v.on_failure or NOT_STATED, _ranges(v.requirements) or NA, refs(v.sources)]
            for v in frd.validations], [0.7, 3.4, 1.9, 1, 1.1], "the sources state no validations.")

    b.append(Block("heading", "7. Input and Output Specifications", 1))
    _table(b, ["Data", "Type", "Used By"], _data_items(reqs), [4.4, 1.2, 1.8],
           "the requirements name no inputs or outputs.")

    b.append(Block("heading", "8. Assumptions and Dependencies", 1))
    b.append(Block("heading", "8.1 Assumptions", 2))
    _table(b, ["ID", "Assumption", "Source"], [[a.id, a.assumption, refs(a.sources)] for a in spec.assumptions],
           [0.8, 5.5, 1.2], "the sources state no assumptions.")
    b.append(Block("heading", "8.2 Dependencies", 2))
    _table(b, ["ID", "Dependency", "Description", "Source"],
           [[d.id, d.dependency, _or_na(d.description), refs(d.sources)] for d in spec.dependencies],
           [0.8, 1.8, 3.7, 1.2], "the sources state no dependencies.")

    b.append(Block("heading", "9. Open Questions", 1))
    owners = any(q.owner.strip() for q in questions)
    _table(b, ["ID", "Question", "Related", "Source"] + (["Owner"] if owners else []),
           [[q.id, q.question, _ranges(q.related_requirements) or "General", refs(q.sources)]
            + ([_or_na(q.owner)] if owners else []) for q in questions],
           [0.8, 4.8, 1, 1.1] + ([1] if owners else []), "no open questions were raised.")
    return b


# --- Page budget -------------------------------------------------------------------------------

# Each level condenses more than the one before; none leaves anything out.
LEVELS = [
    Detail(),
    Detail(compact=True),
    Detail(compact=True, short_refs=True),
    Detail(compact=True, dense=True, short_refs=True),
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
        changes.append("sources are cited by excerpt ID without page numbers")
    return (f"This document is condensed to about {max_pages} pages: {'; '.join(changes)}. Every requirement, rule, "
            "validation and open question is included. The uncondensed version is FRD_full.docx.")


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
        cell_style_id = cell_style.style_id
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
                        # The same markup as `paragraph.style = cell_style`, without python-docx searching every
                        # style for the default one on each cell (three quarters of the export time on large FRDs).
                        cell.paragraphs[0]._p.style = cell_style_id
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
