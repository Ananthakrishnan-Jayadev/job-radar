"""Tailoring: Claude's text goes into the candidate's own .docx, keeping its look;
the PDF is measured and Claude is asked to fix short last lines and overflow."""

import json
import xml.etree.ElementTree as ET
import zipfile
from datetime import date

import pytest

from jobradar import db, tailor
from jobradar.models import Location, RawJob
from test_levels import FakeClaude

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
FONT = '<w:rFonts w:asciiTheme="majorHAnsi" w:hAnsiTheme="majorHAnsi"/><w:sz w:val="19"/>'
PLAIN = f"<w:rPr>{FONT}</w:rPr>"
BOLD = '<w:rPr><w:rFonts w:asciiTheme="majorHAnsi" w:hAnsiTheme="majorHAnsi"/><w:b/><w:bCs/><w:sz w:val="19"/></w:rPr>'


def _p(style, *runs):
    body = "".join(f'<w:r>{rpr}<w:t xml:space="preserve">{text}</w:t></w:r>' for rpr, text in runs)
    return f'<w:p w14:paraId="1"><w:pPr><w:pStyle w:val="{style}"/></w:pPr>{body}</w:p>'


def make_resume(path):
    paragraphs = [
        _p("Name", (BOLD, "ALEX SAMPLE")),
        _p("ContactInfo", (PLAIN, "Toronto, ON")),
        _p("SectionHeader", (BOLD, "PROFESSIONAL SUMMARY")),
        _p("SectionHeader", (PLAIN, "AI engineer with 2+ years.")),
        _p("CompanyLine", (BOLD, "Genpact"), (PLAIN, "Toronto, ON")),
        _p("NoSpacing", (PLAIN, "• "), (BOLD, "QA Hub (Flask):"), (PLAIN, " Built 400+ tests.")),
        _p("CompanyLine", (BOLD, "AI Hub"), (PLAIN, "Oshawa, ON")),
        _p("NoSpacing", (PLAIN, "• "), (PLAIN, "Led delivery for 7+ clients.")),
        _p("NoSpacing", (PLAIN, "• "), (BOLD, "Old Project (Client):"), (PLAIN, " Did a thing.")),
        _p("SkillLine", (BOLD, "Languages: "), (PLAIN, "Python")),
        _p("SkillLine", (BOLD, "Cloud: "), (PLAIN, "AWS")),
    ]
    xml = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<w:document {W} '
           'xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml"><w:body>'
           + "".join(paragraphs) + '<w:sectPr><w:pgMar w:top="500" w:bottom="500"/></w:sectPr></w:body></w:document>')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", xml)
        z.writestr("word/styles.xml", "<styles/>")
    return path


def test_reads_slots_with_bold_marks(tmp_path):
    r = tailor.read_resume(make_resume(tmp_path / "cv.docx"))
    assert [(s.id, s.fixed) for s in r.slots] == [
        ("summary", False), ("g1", True), ("a1", False), ("a2", False), ("skill1", False), ("skill2", False)]
    assert r.slots[1].text == "**QA Hub (Flask):** Built 400+ tests."
    assert r.name == "ALEX SAMPLE"


def test_answer_goes_into_the_docx_keeping_its_look(tmp_path):
    source = make_resume(tmp_path / "cv.docx")
    r = tailor.read_resume(source)
    xml, warnings = tailor.tailored_xml(r, {
        "summary": "Engineer — ships RAG systems.",
        "bullets": [{"id": "g1", "text": ""},  # the latest job can't be dropped
                    {"id": "a1", "text": "Led delivery for 7+ clients in healthcare."},
                    {"id": "a2", "text": ""}],  # an AI Hub bullet can
        "skills": [{"label": "AI", "items": "RAG, LangGraph"}],
    })
    ET.fromstring(xml.encode())  # still well-formed, namespaces intact
    out = tmp_path / "out.docx"
    tailor.write_docx(source, xml, out)
    with zipfile.ZipFile(out) as z:
        assert z.read("word/styles.xml") == b"<styles/>"  # everything else untouched
    t = tailor.read_resume(out)
    texts = {s.id: s.text for s in t.slots}
    assert texts == {"summary": "Engineer, ships RAG systems.", "g1": "**QA Hub (Flask):** Built 400+ tests.",
                     "a1": "Led delivery for 7+ clients in healthcare.", "skill1": "**AI:** RAG, LangGraph"}
    assert "Old Project" not in xml and "Cloud" not in xml
    bullet = tailor._PARA.findall(xml)[7]
    assert '<w:pStyle w:val="NoSpacing"/>' in bullet and bullet.count("<w:sz w:val=\"19\"/>") == 2
    skill = tailor._PARA.findall(t.xml)[t.slots[-1].index]
    assert tailor._BOLD_ON.search(tailor._RUN.findall(skill)[0])  # label bold, made from the plain run
    assert any("g1 came back empty" in w for w in warnings) and any("em dash" in w for w in warnings)


def test_problems_name_the_lines_to_fix(tmp_path):
    r = tailor.read_resume(make_resume(tmp_path / "cv.docx"))
    r.slots[2].lines, r.slots[2].last_fill = 3, 0.2
    r.slots[3].lines, r.slots[3].last_fill = 2, 0.9
    found = tailor.problems(r, tailor.Layout(pages=2, empty_lines=0, overflow_lines=3))
    assert found[0].startswith("The resume runs onto page 2: 3 line(s) too long")
    assert len(found) == 2 and found[1].startswith("a1:") and "last line only 20% full" in found[1]
    assert "Cut: rewrite it to" in found[1] and "(2 full lines)" in found[1]  # too long: cut a line
    roomy = tailor.problems(r, tailor.Layout(1, 4.0, 0), empty_ok=2.0)
    assert roomy[0].startswith("The page is 3 line(s) short")  # 4.0 free vs 1.0 on the original
    assert "Fill its last line: rewrite it to" in roomy[1] and "(3 full lines)" in roomy[1]


@pytest.fixture
def kit(settings, conn):
    folder = tailor.kit_folder(settings)
    folder.mkdir(parents=True)
    make_resume(folder / "cv.docx")
    (folder / "instructions.md").write_text("Tailor it.")
    (folder / "projects.md").write_text("Built 400+ tests. 7+ clients.")
    company = db.upsert_company(conn, "Bank", canadian=True)
    board = db.upsert_board(conn, company, "ashby", "bank")
    job = db.upsert_job(conn, board, RawJob("1", "AI Engineer", "https://x/1", [Location("Toronto", "ON", "CA")],
                                            description="Build RAG systems with Python. " * 20))[0]
    return job


def _answer(**changes):
    answer = {"resume": "cv.docx", "match_percent": 80, "summary": "AI engineer building RAG.",
              "bullets": [{"id": "a1", "text": "Led delivery for 9 clients."}],
              "skills": [{"label": "AI", "items": "RAG"}], "missing_skills": ["Kafka"],
              "cover_letter": ["Intro.", "Project one.", "Project two.", "Closing."], "notes": "## Shortlist"}
    return {"structured_output": {**answer, **changes}}


def test_tailor_job_revises_then_writes_the_folder(settings, conn, kit, monkeypatch):
    layouts = iter([tailor.Layout(2, 0, 4), tailor.Layout(1, 1.0, 0)])  # too long, then fine

    def fake_pdf(docx, work):
        pdf = docx.with_suffix(".pdf")
        pdf.write_bytes(b"%PDF")
        return pdf

    monkeypatch.setattr(tailor, "to_pdf", fake_pdf)
    monkeypatch.setattr(tailor, "measure", lambda r, xml, pdf: (
        tailor.Layout(1, 1.0, 0) if pdf.name.startswith("original") else next(layouts)))
    monkeypatch.setattr(tailor, "pdf_lines", lambda pdf: ([tailor._Line(1, 0, 0, 1, 1, "x")], 800))
    fake = FakeClaude(_answer(), _answer(summary="Shorter."))
    result = tailor.tailor_job(conn, settings, kit, runner=fake, today=date(2026, 12, 2))

    assert len(fake.calls) == 2  # asked once, revised once
    command, kwargs = fake.calls[1]
    assert "runs onto page 2" in kwargs["input"] and "Tailor it." in kwargs["input"]
    assert json.loads(command[command.index("--json-schema") + 1])["properties"]["resume"]["enum"] == ["cv.docx"]
    assert result.revisions == 1 and result.pages == 1 and result.match_percent == 80
    folder = settings.database.parent / "applications" / "AI Engineer - Bank"
    assert result.folder == folder
    assert sorted(p.name for p in folder.iterdir()) == [
        "Alex_Sample_Cover_Letter.docx", "Alex_Sample_Cover_Letter.pdf", "Alex_Sample_Resume.docx",
        "Alex_Sample_Resume.pdf", "notes.md"]
    notes = (folder / "notes.md").read_text()
    assert "Kafka" in notes and "Match: 80%" in notes and "## Shortlist" in notes
    assert "Numbers not found in your files (check them): 9" in notes  # "9 clients" isn't in the sources
    letter = zipfile.ZipFile(folder / "Alex_Sample_Cover_Letter.docx")
    text = letter.read("word/document.xml").decode()
    assert "ALEX SAMPLE" in text and "Dear Hiring Manager," in text and "Project two." in text
    assert "December 2, 2026" in text and "Alex Sample" in text and "Did a thing" not in text


def test_tailor_needs_a_description_and_a_kit(settings, conn):
    company = db.upsert_company(conn, "Bank", canadian=True)
    board = db.upsert_board(conn, company, "ashby", "bank")
    job = db.upsert_job(conn, board, RawJob("1", "AI Engineer", "https://x/1", []))[0]
    with pytest.raises(tailor.TailorError, match="no description"):
        tailor.tailor_job(conn, settings, job)
