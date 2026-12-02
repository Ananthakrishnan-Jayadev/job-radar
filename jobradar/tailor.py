"""A resume and cover letter tailored to one job, as Word and PDF files.

Your kit lives in data/apply-kit/ (git-ignored): your resume .docx files, your
source notes (.md, .txt) and instructions.md. Claude (levels.call_claude) picks a
resume and answers with text only; that text replaces paragraphs in your own .docx,
so fonts, spacing and layout stay exactly as you designed them. LibreOffice makes
the PDF and pdftotext measures it: if the resume runs past one page, leaves the
page short, or ends a bullet on a nearly empty line, Claude is asked to fix exactly
those, up to MAX_REVISIONS times.

The .docx is edited as text, paragraph by paragraph, never parsed and rewritten
whole, so Word's namespaces and everything we don't touch survive byte for byte.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import sqlite3
import statistics
import subprocess
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from html import unescape
from pathlib import Path
from xml.sax.saxutils import escape

from .config import Settings
from .levels import LevelsError, call_claude, plain_text

MAX_REVISIONS = 2
SHORT_LAST_LINE = 0.6  # a bullet's last line less full than this is flagged
CUT_LAST_LINE = 0.35  # ...and one less full than this is cut, not filled (a few words, not most of a line)
MAX_BULLET_LINES = 4
# The last fraction of a line is closed with spacing before section headings and
# the second company: at most SPACE_ADD points more or SPACE_CUT less per gap.
SPACE_ADD, SPACE_CUT = 10.0, 4.0
PROBE = 40.0  # points per gap tried when measuring how much room is left
TIMEOUT = 600  # seconds for one Claude answer (it writes a whole resume)

_SYSTEM = ("You tailor a candidate's resume and cover letter to one job, following the instructions "
           "exactly, using only facts from the candidate's files. Answer only with the JSON asked for.")

_PARA = re.compile(r"<w:p(?:\s[^>]*)?/>|<w:p(?:\s[^>]*)?>.*?</w:p>", re.S)
_RUN = re.compile(r"<w:r(?:\s[^>]*)?>.*?</w:r>", re.S)
_RPR = re.compile(r"<w:rPr>.*?</w:rPr>", re.S)
_TEXT = re.compile(r"<w:t(?:\s[^>]*)?>([^<]*)</w:t>")
_STYLE = re.compile(r'<w:pStyle w:val="([^"]+)"/>')
_BOLD_ON = re.compile(r'<w:b(?: w:val="(?:1|true|on)")?/>')
_BOLD_MARK = re.compile(r"\*\*(.+?)\*\*", re.S)


class TailorError(Exception):
    pass


@dataclass
class Slot:
    """A paragraph Claude may rewrite: the summary, a bullet, or a skills line."""
    id: str
    index: int  # paragraph number in document.xml
    text: str  # with **bold** marks; bullets without their "• "
    fixed: bool = False  # bullets of your latest job: reworded, never dropped
    lines: int | None = None  # measured in the PDF
    last_fill: float | None = None

    @property
    def is_skill(self) -> bool:
        return self.id.startswith("skill")

    @property
    def is_bullet(self) -> bool:
        return self.id != "summary" and not self.is_skill


@dataclass
class Resume:
    path: Path
    xml: str
    paragraphs: list[str]
    slots: list[Slot]

    @property
    def name(self) -> str:
        return paragraph_text(self.paragraphs[0]).strip()


@dataclass
class Layout:
    pages: int
    empty_lines: float  # free lines at the bottom of page 1 (footer space included)
    overflow_lines: int  # lines past page 1
    pitch: float = 12.0  # points from one line to the next
    free_lines: float = 0.0  # whole lines that still fit (measured by fit_page)
    extra_space: float = 0.0  # points added (or, negative, removed) before each gap
    closed: bool = False  # the spacing took up all the room left: the page is full


@dataclass
class Result:
    folder: Path
    resume_file: str
    match_percent: int | None
    pages: int
    revisions: int
    warnings: list[str] = field(default_factory=list)


# ---------- reading and writing the .docx ----------

def paragraph_text(p: str, marks: bool = False) -> str:
    """The paragraph's text; with marks, bold stretches wrapped in **."""
    out = []
    for run in _RUN.findall(p):
        text = unescape("".join(_TEXT.findall(run)))
        if marks and text.strip() and _BOLD_ON.search(_rpr(run)):
            out.append(f"**{text}**")
        else:
            out.append(text)
    joined = "".join(out)
    return re.sub(r"\*\*(\s*)\*\*", r"\1", joined) if marks else joined  # neighbouring bold runs join


def _rpr(run: str) -> str:
    m = _RPR.search(run)
    return m.group(0) if m else ""


def read_resume(path: Path) -> Resume:
    with zipfile.ZipFile(path) as z:
        xml = z.read("word/document.xml").decode("utf-8")
    paragraphs = _PARA.findall(xml)
    slots: list[Slot] = []
    company = None
    counts: dict[str, int] = {}
    companies: list[str] = []
    after_summary = False
    for i, p in enumerate(paragraphs):
        style = (_STYLE.search(p) or [None, ""])[1]
        plain = paragraph_text(p).strip()
        if not plain:
            continue
        if style == "CompanyLine":
            company = paragraph_text(_RUN.findall(p)[0]).strip() if _RUN.findall(p) else plain
            companies.append(company)
        elif after_summary:
            slots.append(Slot("summary", i, paragraph_text(p, marks=True).strip()))
            after_summary = False
        elif plain.isupper() and "SUMMARY" in plain:
            after_summary = True
        elif plain.startswith("•") and company:
            prefix = company[0].lower()
            counts[prefix] = counts.get(prefix, 0) + 1
            text = paragraph_text(p, marks=True).strip().lstrip("•").strip()
            slots.append(Slot(f"{prefix}{counts[prefix]}", i, text, fixed=company == companies[0]))
        elif style == "SkillLine":
            counts["skill"] = counts.get("skill", 0) + 1
            slots.append(Slot(f"skill{counts['skill']}", i, paragraph_text(p, marks=True).strip()))
    if not any(s.id == "summary" for s in slots) or not any(s.is_skill for s in slots):
        raise TailorError(f"{path.name}: couldn't find the summary or the skills lines.")
    return Resume(path, xml, paragraphs, slots)


def _bold(rpr: str) -> str:
    if _BOLD_ON.search(rpr):
        return rpr
    rpr = re.sub(r'<w:bCs? w:val="(?:0|false|off)"/>', "", rpr) or "<w:rPr></w:rPr>"
    fonts = re.search(r"<w:rFonts[^>]*/>", rpr)
    at = fonts.end() if fonts else len("<w:rPr>")
    return rpr[:at] + "<w:b/><w:bCs/>" + rpr[at:]


def _plain(rpr: str) -> str:
    return re.sub(r'<w:bCs?(?: w:val="(?:1|true|on)")?/>', "", rpr)


def _run(rpr: str, text: str) -> str:
    return f'<w:r>{rpr}<w:t xml:space="preserve">{escape(text)}</w:t></w:r>'


def rewrite(p: str, text: str, bullet: bool) -> str:
    """Paragraph *p* with its text replaced by *text* (**bold** marked), keeping the
    paragraph's settings and the look of its bold and plain runs."""
    runs = [r for r in _RUN.findall(p) if _TEXT.search(r)]
    bold = next((_rpr(r) for r in runs if _BOLD_ON.search(_rpr(r))), None)
    plain = next((_rpr(r) for r in reversed(runs) if not _BOLD_ON.search(_rpr(r))), None)
    plain = plain if plain is not None else _plain(bold or "")
    bold = bold if bold is not None else _bold(plain)
    head = re.match(r"<w:p(?:\s[^>]*)?>", p).group(0)
    ppr = (re.search(r"<w:pPr>.*?</w:pPr>", p, re.S) or [""])[0]
    out = [_run(_rpr(runs[0]) if runs else plain, "• ")] if bullet else []
    for i, piece in enumerate(_BOLD_MARK.split(text)):
        if piece:
            out.append(_run(bold if i % 2 else plain, piece))
    return head + ppr + "".join(out) + "</w:p>"


def _replace_paragraphs(xml: str, changes: dict[int, str | None]) -> str:
    """xml with paragraph i replaced (or removed when None), by position."""
    out, last = [], 0
    for i, m in enumerate(_PARA.finditer(xml)):
        if i in changes:
            out += [xml[last:m.start()], changes[i] or ""]
            last = m.end()
    return "".join(out) + xml[last:]


def write_docx(source: Path, xml: str, target: Path) -> None:
    with zipfile.ZipFile(source) as src, zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            data = xml.encode("utf-8") if item.filename == "word/document.xml" else src.read(item)
            dst.writestr(item, data)


def no_em_dashes(text: str) -> tuple[str, int]:
    return re.subn(r"\s*—\s*", ", ", text)


def tailored_xml(resume: Resume, answer: dict) -> tuple[str, list[str]]:
    """The resume's document.xml with Claude's answer in place, and warnings."""
    warnings: list[str] = []
    dashes = 0
    new: dict[str, str] = {"summary": answer.get("summary") or ""}
    new.update({b["id"]: b["text"] for b in answer.get("bullets", []) if b.get("id")})
    skills = answer.get("skills") or []
    for n, s in enumerate(skills[:5], 1):
        new[f"skill{n}"] = f"**{s['label'].strip().rstrip(':')}:** {s['items'].strip()}"
    changes: dict[int, str | None] = {}
    for slot in resume.slots:
        text = new.get(slot.id)
        if text is None:
            if slot.is_skill and skills:  # fewer skill groups than the resume has lines
                changes[slot.index] = None
            continue
        if not text.strip():
            if slot.fixed or not slot.is_bullet:
                warnings.append(f"{slot.id} came back empty; kept the original.")
            else:
                changes[slot.index] = None
            continue
        text, n = no_em_dashes(text.strip().lstrip("•").strip())
        dashes += n
        changes[slot.index] = rewrite(resume.paragraphs[slot.index], text, bullet=slot.is_bullet)
    if dashes:
        warnings.append(f"Replaced {dashes} em dash(es) with commas.")
    return _replace_paragraphs(resume.xml, changes), warnings


def cover_letter_xml(resume: Resume, company: str, paragraphs: list[str], today: date) -> str:
    """A cover letter with the resume's header (name, contact line), fonts and margins."""
    xml = resume.xml
    body_start = xml.index("<w:body>") + len("<w:body>")
    sect = xml.rindex("<w:sectPr")
    bullet = next((resume.paragraphs[s.index] for s in resume.slots if s.is_bullet),
                  resume.paragraphs[resume.slots[0].index])
    runs = [r for r in _RUN.findall(bullet) if _TEXT.search(r)]
    rpr = _plain(_rpr(runs[-1]) if runs else "")
    rpr = re.sub(r'<w:szCs? w:val="\d+"/>', "", rpr or "<w:rPr></w:rPr>")
    rpr = rpr.replace("</w:rPr>", '<w:sz w:val="22"/><w:szCs w:val="22"/></w:rPr>')  # 11 pt

    def para(text: str, after: int = 200) -> str:
        return (f'<w:p><w:pPr><w:spacing w:before="0" w:after="{after}" w:line="276" w:lineRule="auto"/>'
                f"</w:pPr>{_run(rpr, no_em_dashes(text)[0]) if text else ''}</w:p>")

    name = resume.name.title()
    body = [para(""), para(f"{today:%B} {today.day}, {today.year}"), para("Hiring Team", 0), para(company),
            para("Dear Hiring Manager,")]
    body += [para(p.strip()) for p in paragraphs if p.strip()]
    body += [para("Sincerely,", 0), para(name)]
    return xml[:body_start] + resume.paragraphs[0] + resume.paragraphs[1] + "".join(body) + xml[sect:]


# ---------- PDF and measuring ----------

def to_pdf(docx: Path, workdir: Path) -> Path:
    if not shutil.which("soffice"):
        raise TailorError("LibreOffice isn't installed here (no `soffice`), so no PDF can be made. "
                          "Generate on the laptop.")
    # Its own profile folder, so an open LibreOffice window doesn't block the conversion.
    profile = (workdir / "lo-profile").as_uri()
    done = subprocess.run(["soffice", "--headless", f"-env:UserInstallation={profile}", "--convert-to", "pdf",
                           "--outdir", str(docx.parent), str(docx)], capture_output=True, text=True, timeout=180)
    pdf = docx.with_suffix(".pdf")
    if not pdf.exists():
        raise TailorError(f"LibreOffice couldn't make a PDF: {(done.stderr or done.stdout).strip()[:300]}")
    return pdf


@dataclass
class _Line:
    page: int
    x0: float
    y0: float
    x1: float
    y1: float
    text: str


def pdf_lines(pdf: Path) -> tuple[list[_Line], float]:
    """Every text line in the PDF, in reading order, and the page height."""
    if not shutil.which("pdftotext"):
        raise TailorError("pdftotext isn't installed here (it comes with poppler-utils).")
    html = subprocess.run(["pdftotext", "-bbox-layout", str(pdf), "-"], capture_output=True, text=True,
                          timeout=60).stdout
    lines, height = [], 0.0
    for n, page in enumerate(re.findall(r"<page (.*?)</page>", html, re.S), 1):
        height = float(re.search(r'height="([\d.]+)"', page).group(1))
        for attrs, body in re.findall(r"<line (.*?)>(.*?)</line>", page, re.S):
            box = dict(re.findall(r'(\w+)="([\d.]+)"', attrs))
            text = " ".join(unescape(w) for w in re.findall(r"<word[^>]*>(.*?)</word>", body))
            lines.append(_Line(n, float(box["xMin"]), float(box["yMin"]), float(box["xMax"]), float(box["yMax"]),
                               text))
    return lines, height


def _letters(text: str) -> str:
    return re.sub(r"[^0-9a-z]", "", text.lower())


def measure(resume: Resume, xml: str, pdf: Path) -> Layout:
    """Fill in each slot's line count and last-line fill from the PDF, and the page fit."""
    lines, height = pdf_lines(pdf)
    first = [ln for ln in lines if ln.page == 1]
    left, right = min(ln.x0 for ln in first), max(ln.x1 for ln in first)
    texts = {i: _BOLD_MARK.sub(r"\1", paragraph_text(p, marks=True)) for i, p in enumerate(_PARA.findall(xml))}
    at = 0
    for slot in resume.slots:
        want = _letters(texts.get(slot.index, ""))
        slot.lines = slot.last_fill = None
        start = next((k for k in range(at, len(lines)) if _letters(lines[k].text)
                      and want.startswith(_letters(lines[k].text))), None)
        if start is None or not want:
            continue
        got, k = 0, start
        while k < len(lines) and got < len(want):
            got += len(_letters(lines[k].text))
            k += 1
        slot.lines, slot.last_fill, at = k - start, (lines[k - 1].x1 - left) / (right - left), k
    margin = float((re.search(r'<w:pgMar [^>]*w:bottom="(\d+)"', xml) or [0, 720])[1]) / 20
    steps = [b.y0 - a.y0 for a, b in zip(first, first[1:]) if 0 < b.y0 - a.y0 < 30]
    pitch = statistics.median(steps) if steps else 12.0
    bottom = max(ln.y1 for ln in first)
    return Layout(pages=max(ln.page for ln in lines), empty_lines=max(0.0, (height - margin - bottom) / pitch),
                  overflow_lines=sum(1 for ln in lines if ln.page > 1), pitch=pitch)


# ---------- closing the last fraction of a line with spacing ----------

_AFTER_SPACING = ("w:ind", "w:contextualSpacing", "w:mirrorIndents", "w:suppressOverlap", "w:jc",
                  "w:textDirection", "w:textAlignment", "w:textboxTightWrap", "w:outlineLvl", "w:divId",
                  "w:cnfStyle", "w:rPr", "w:sectPr", "w:pPrChange")


def style_space_before(docx: Path) -> dict[str, int]:
    """Each paragraph style's space before, in twentieths of a point (following basedOn)."""
    with zipfile.ZipFile(docx) as z:
        styles = z.read("word/styles.xml").decode("utf-8")
    own, parent = {}, {}
    for sid, body in re.findall(r'<w:style [^>]*w:styleId="([^"]+)"[^>]*>(.*?)</w:style>', styles, re.S):
        m = re.search(r'<w:spacing [^>]*w:before="(\d+)"', body)
        if m:
            own[sid] = int(m.group(1))
        b = re.search(r'<w:basedOn w:val="([^"]+)"/>', body)
        if b:
            parent[sid] = b.group(1)

    def before(sid: str, depth: int = 0) -> int:
        if sid in own or depth > 10 or sid not in parent:
            return own.get(sid, 0)
        return before(parent[sid], depth + 1)

    return {sid: before(sid) for sid in set(own) | set(parent)}


def gaps(resume: Resume) -> list[int]:
    """Paragraphs whose space before can stretch: every section heading but the first,
    and every company line but the first."""
    headings = [i for i, p in enumerate(resume.paragraphs)
                if (_STYLE.search(p) or [None, ""])[1] == "SectionHeader" and paragraph_text(p).strip().isupper()]
    companies = [i for i, p in enumerate(resume.paragraphs) if (_STYLE.search(p) or [None, ""])[1] == "CompanyLine"]
    return sorted(headings[1:] + companies[1:])


def with_space(p: str, before_twips: int) -> str:
    """Paragraph *p* with its space before set to *before_twips*."""
    before_twips = max(0, round(before_twips))
    spacing = re.search(r"<w:spacing\b[^>]*/>", p)
    if spacing:
        tag = spacing.group(0)
        new = (re.sub(r'w:before="\d+"', f'w:before="{before_twips}"', tag) if "w:before=" in tag
               else tag.replace("<w:spacing", f'<w:spacing w:before="{before_twips}"', 1))
        return p.replace(tag, new, 1)
    element = f'<w:spacing w:before="{before_twips}"/>'
    if "<w:pPr>" not in p:
        head = re.match(r"<w:p(?:\s[^>]*)?>", p).group(0)
        return head + f"<w:pPr>{element}</w:pPr>" + p[len(head):]
    ppr = re.search(r"<w:pPr>.*?</w:pPr>", p, re.S)
    body = ppr.group(0)
    at = min((body.find("<" + tag) for tag in _AFTER_SPACING if body.find("<" + tag) > 0),
             default=len(body) - len("</w:pPr>"))
    return p[:ppr.start()] + body[:at] + element + body[at:] + p[ppr.end():]


def spaced(resume: Resume, xml: str, extra_points: float, style_before: dict[str, int]) -> str:
    """xml with *extra_points* more (or fewer) space before each gap paragraph."""
    if not extra_points:
        return xml
    paragraphs = _PARA.findall(xml)
    changes = {}
    for i in gaps(resume):
        p = paragraphs[i]
        own = re.search(r'<w:spacing\b[^>]*w:before="(\d+)"', p)
        base = int(own.group(1)) if own else style_before.get((_STYLE.search(p) or [None, ""])[1], 0)
        changes[i] = with_space(p, base + extra_points * 20)
    return _replace_paragraphs(xml, changes)


def fit_page(resume: Resume, xml: str, source: Path, folder: Path, work: Path) -> tuple[str, Layout]:
    """Stretch or shrink the gaps so the last line lands at the bottom of page 1.

    Renders a few times to find the most space that still fits one page: that is
    how much room is really left (footers and LibreOffice's own layout included).
    Uses at most SPACE_ADD more or SPACE_CUT less per gap; free_lines says how
    many whole lines were still free before stretching."""
    style_before = style_space_before(source)
    n = len(gaps(resume))
    tries = iter(range(1000))

    def render(extra: float) -> tuple[str, Path, int]:
        x = spaced(resume, xml, extra, style_before)
        docx = folder / f"fit-{next(tries)}.docx"
        write_docx(source, x, docx)
        pdf = to_pdf(docx, work)
        return x, pdf, max(ln.page for ln in pdf_lines(pdf)[0])

    x0, pdf0, pages = render(0.0)
    if not n:
        return x0, measure(resume, x0, pdf0)
    if pages > 1:  # a little too long: closing the gaps a bit may be enough
        x, pdf, pages = render(-SPACE_CUT)
        if pages > 1:
            return x0, measure(resume, x0, pdf0)  # really too long: Claude saves lines
        lo, hi, best = -SPACE_CUT, 0.0, (-SPACE_CUT, x, pdf)
    else:
        lo, hi, best = 0.0, PROBE, (0.0, x0, pdf0)
        x, pdf, pages = render(PROBE)
        if pages == 1:  # room for more than PROBE per gap: plenty of free lines
            lo, best = PROBE, (PROBE, x, pdf)
    while hi - lo > 0.75:  # binary search: the most space that still fits one page
        mid = (lo + hi) / 2
        x, pdf, pages = render(mid)
        if pages == 1:
            lo, best = mid, (mid, x, pdf)
        else:
            hi = mid
    fit = best[0]
    use = min(fit, SPACE_ADD)
    if use != fit:
        x, pdf, _ = render(use)
        best = (use, x, pdf)
    layout = measure(resume, best[1], best[2])
    layout.free_lines = max(0.0, fit) * n / layout.pitch
    layout.extra_space = use
    layout.closed = fit <= SPACE_ADD
    return best[1], layout


def _full(slot: Slot, k: int) -> str:
    """The character range that puts *slot* on k lines with the last one at least 85% full."""
    chars = len(_BOLD_MARK.sub(r"\1", slot.text))
    per_line = chars / (slot.lines - 1 + slot.last_fill)
    return f"{math.ceil((k - 0.15) * per_line)} to {math.floor(k * per_line) - 3} characters"


def problems(resume: Resume, layout: Layout) -> list[str]:
    """What to fix, in words Claude can act on: how many lines to save or add, which
    bullets to change and the exact character range for each."""
    found = []
    projects = [s for s in resume.slots if s.is_bullet and not s.fixed and s.lines and "**" in s.text]
    if layout.pages > 1:
        n = layout.overflow_lines
        four = [s for s in projects if s.lines >= 4]
        found.append(
            f"The resume is {n} line(s) too long: they spill onto page 2. Save exactly {n} line(s), no more: "
            f"rewrite {n} of these {len(four)} AI Hub project bullets from {four[0].lines if four else 4} lines to "
            "one line fewer, all lines full, starting with the one least relevant to this job: "
            + ("; ".join(f"{s.id} ({s.lines} lines now) to {_full(s, s.lines - 1)}" for s in four) or "none")
            + ". Change nothing else."
            + (" There aren't enough 4-line project bullets: save the rest with 'When the page is too long, "
               "cut in this order'." if len(four) < n else ""))
    elif layout.free_lines >= 1:
        n = math.floor(layout.free_lines)
        three = [s for s in projects if s.lines <= 3]
        found.append(
            f"The page has {n} free line(s) at the bottom; it must have none. Add exactly {n} line(s), no more: "
            f"rewrite {n} of these AI Hub project bullets to one line more, all lines full, with real detail "
            "from the sources, starting with the one most relevant to this job: "
            + ("; ".join(f"{s.id} ({s.lines} lines now) to {_full(s, s.lines + 1)}" for s in three) or "none")
            + ". Change nothing else.")
    for s in resume.slots:
        if not s.lines or s.last_fill is None:
            continue
        if s.is_bullet and s.lines > MAX_BULLET_LINES:
            found.append(f"{s.id}: {s.lines} lines; a bullet is at most {MAX_BULLET_LINES}. Cut: rewrite it to "
                         f"{_full(s, MAX_BULLET_LINES)} ({MAX_BULLET_LINES} full lines).")
        elif s.lines > 1 and s.last_fill < SHORT_LAST_LINE:
            # Filling the last line never lengthens the page, so it's the default; a last line of
            # a few words is cut instead (and the page too long always cuts).
            k = s.lines - 1 if layout.pages > 1 or s.last_fill < CUT_LAST_LINE else s.lines
            how = "cut" if k < s.lines else "fill its last line"
            found.append(f"{s.id}: {s.lines} lines, last line only {s.last_fill:.0%} full. {how.capitalize()}: "
                         f"rewrite it to {_full(s, k)} ({k} full lines).")
    return found


def _score(layout: Layout, issues: list[str]) -> tuple:
    """Lower is better: fits one page, then no free lines, then fewest short last lines."""
    return (layout.pages > 1, layout.overflow_lines, math.floor(layout.free_lines), len(issues))


# ---------- the whole job ----------

def kit_folder(settings: Settings) -> Path:
    return settings.database.parent / "apply-kit"


def output_folder(settings: Settings, title: str, company: str) -> Path:
    name = re.sub(r'[\\/:*?"<>|]+', " ", f"{title} - {company}")
    return settings.database.parent / "applications" / re.sub(r"\s+", " ", name).strip()[:120]


def _schema(resumes: list[Resume]) -> dict:
    text = {"type": "string"}
    return {
        "type": "object",
        "properties": {
            "resume": {"type": "string", "enum": [r.path.name for r in resumes]},
            "match_percent": {"type": "integer"},
            "summary": text,
            "bullets": {"type": "array", "items": {"type": "object", "properties": {"id": text, "text": text},
                                                   "required": ["id", "text"]}},
            "skills": {"type": "array", "maxItems": 5,
                       "items": {"type": "object", "properties": {"label": text, "items": text},
                                 "required": ["label", "items"]}},
            "missing_skills": {"type": "array", "items": text},
            "cover_letter": {"type": "array", "items": text},
            "notes": text,
        },
        "required": ["resume", "match_percent", "summary", "bullets", "skills", "missing_skills",
                     "cover_letter", "notes"],
    }


def _resume_for_prompt(r: Resume) -> str:
    by_index = {s.index: s for s in r.slots}
    out = [f"## {r.path.name}", "Lines marked {id} are yours to rewrite; the rest is fixed. "
           "(n lines, last line x% full) is how the current text sits in the PDF."]
    for i, p in enumerate(r.paragraphs):
        slot = by_index.get(i)
        if slot:
            size = (f" ({slot.lines} lines, last line {slot.last_fill:.0%} full, "
                    f"{len(_BOLD_MARK.sub(r'\1', slot.text))} characters)") if slot.lines else ""
            fixed = " [latest job: reword only]" if slot.fixed else ""
            out.append(f"{{{slot.id}}}{fixed}{size} {slot.text}")
        elif paragraph_text(p).strip():
            out.append(paragraph_text(p).strip())
    return "\n".join(out)


def _numbers_not_in_sources(answer: dict, sources: str) -> list[str]:
    texts = [answer.get("summary", "")] + [b.get("text", "") for b in answer.get("bullets", [])]
    found = {n.rstrip(".,") for t in texts for n in re.findall(r"\d[\d,.]*\+?%?", t)}
    return sorted(n for n in found if n not in sources)


def tailor_job(conn: sqlite3.Connection, settings: Settings, job_id: int, *, model: str | None = None,
               runner=subprocess.run, progress: Callable[[int, int], None] | None = None,
               today: date | None = None) -> Result:
    """Write the tailored resume and cover letter (.docx and .pdf) and notes.md for
    *job_id* into data/applications/<title> - <company>/."""
    step = progress or (lambda done, total: None)
    total = 3 + MAX_REVISIONS
    row = conn.execute("SELECT j.title, c.name AS company, j.description FROM jobs j "
                       "JOIN boards b ON b.id = j.board_id JOIN companies c ON c.id = b.company_id "
                       "WHERE j.id = ?", (job_id,)).fetchone()
    if not row:
        raise TailorError(f"No job {job_id}.")
    description = plain_text(row["description"] or "")
    if len(description) < 200:
        raise TailorError("This job has no description saved, so there's nothing to tailor to.")
    kit = kit_folder(settings)
    instructions = kit / "instructions.md"
    if not instructions.exists():
        raise TailorError(f"No instructions.md in {kit}.")
    resumes = [read_resume(p) for p in sorted(kit.glob("*.docx")) if not p.name.startswith("~$")]
    if not resumes:
        raise TailorError(f"No resume .docx in {kit}.")
    sources = {p.name: p.read_text(encoding="utf-8") for p in sorted(kit.iterdir())
               if p.suffix in (".md", ".txt") and p.name != "instructions.md"}

    with tempfile.TemporaryDirectory(prefix="jobradar-tailor-") as tmp:
        work = Path(tmp)
        step(0, total)
        for n, r in enumerate(resumes):  # how the current bullets sit, so swaps keep their size
            copy = work / f"original-{n}.docx"
            shutil.copy(r.path, copy)
            measure(r, r.xml, to_pdf(copy, work))
        all_text = "\n".join(sources.values()) + "\n".join(paragraph_text(p) for r in resumes for p in r.paragraphs)
        base = "\n\n".join([
            instructions.read_text(encoding="utf-8"),
            "# The candidate's files",
            *(f"## {name}\n{text}" for name, text in sources.items()),
            *(_resume_for_prompt(r) for r in resumes),
            f"# The job\nTitle: {row['title']}\nCompany: {row['company']}\n\n{description}",
        ])
        prompt, best = base, None
        for round_ in range(MAX_REVISIONS + 1):
            step(1 + round_, total)
            try:
                answer = call_claude(settings, prompt, _schema(resumes), _SYSTEM, model=model, timeout=TIMEOUT,
                                     runner=runner)
            except (LevelsError, subprocess.TimeoutExpired) as exc:
                if best is None:
                    raise TailorError(str(exc) or "Claude took too long to answer.") from exc
                best[5].append(f"Revision {round_} stopped: {exc or 'Claude took too long'}; kept the best so far.")
                break
            if "result" in answer:
                raise TailorError("Claude's answer wasn't in the expected shape; try again.")
            resume = next(r for r in resumes if r.path.name == answer["resume"])
            xml, warnings = tailored_xml(resume, answer)
            folder_ = work / f"round-{round_}"
            folder_.mkdir()
            draft = folder_ / "draft.docx"
            write_docx(resume.path, xml, draft)
            tailored = read_resume(draft)
            xml, layout = fit_page(tailored, xml, resume.path, folder_, work)
            docx = folder_ / "resume.docx"
            write_docx(resume.path, xml, docx)
            to_pdf(docx, work)
            issues = problems(tailored, layout)
            if best is None or _score(layout, issues) < _score(best[1], best[2]):
                best = (answer, layout, issues, docx, resume, warnings, round_)
            if not issues:
                break
            prompt = "\n\n".join([base, "# Your previous answer", json.dumps(answer, ensure_ascii=False),
                                  "# Measured in the PDF of that answer",
                                  "\n".join(f"- {i}" for i in issues),
                                  "Answer again in full with exactly these fixed, following the layout rules. "
                                  "Count characters exactly (letters, spaces and punctuation, not the ** marks) "
                                  "and land inside each target range. Keep everything else as it was."])
        answer, layout, issues, docx, resume, warnings, rounds = best

        step(total - 1, total)
        folder = output_folder(settings, row["title"], row["company"])
        folder.mkdir(parents=True, exist_ok=True)
        stem = "_".join(w.capitalize() for w in resume.name.split())
        shutil.copy(docx, folder / f"{stem}_Resume.docx")
        shutil.copy(docx.with_suffix(".pdf"), folder / f"{stem}_Resume.pdf")
        letter = folder / f"{stem}_Cover_Letter.docx"
        write_docx(resume.path, cover_letter_xml(resume, row["company"], answer["cover_letter"],
                                                 today or date.today()), letter)
        letter_pages = pdf_lines(to_pdf(letter, work))[0][-1].page

    if layout.closed:  # free lines left by Claude were taken up by the spacing: nothing to fix
        issues = [i for i in issues if not i.startswith("The page has")]
    warnings += [f"Still to fix by hand: {i}" for i in issues]
    if letter_pages > 1:
        warnings.append(f"The cover letter runs to {letter_pages} pages.")
    if unknown := _numbers_not_in_sources(answer, all_text):
        warnings.append("Numbers not found in your files (check them): " + ", ".join(unknown))
    missing = answer.get("missing_skills") or []
    notes = [f"# {row['title']} at {row['company']}", "",
             f"- Match: {answer['match_percent']}%", f"- Resume used: {answer['resume']}",
             f"- Resume: {layout.pages} page(s), "
             + (f"full to the bottom ({layout.extra_space:+.1f} pt before each section heading"
                + (f", taking up {layout.free_lines:.1f} free line(s)" if layout.free_lines >= 1 else "") + ")"
                if layout.closed else f"{math.floor(layout.free_lines)} free line(s) left")
             + f", {rounds} revision(s)", ""]
    if missing:
        notes += ["## Skills added that you don't have yet", "",
                  "Remove any you can't pick up before applying:", "", *(f"- {s}" for s in missing), ""]
    if warnings:
        notes += ["## Check these", "", *(f"- {w}" for w in warnings), ""]
    notes += [answer.get("notes", "").strip(), ""]
    (folder / "notes.md").write_text("\n".join(notes), encoding="utf-8")
    step(total, total)
    return Result(folder, answer["resume"], answer.get("match_percent"), layout.pages, rounds, warnings)
