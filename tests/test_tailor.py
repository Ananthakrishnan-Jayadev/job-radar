"""Tailoring: Claude's text goes into the candidate's own .docx, keeping its look;
the PDF is measured and Claude is asked to fix short last lines and overflow."""

import json
import re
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


def _measured(tmp_path):
    r = tailor.read_resume(make_resume(tmp_path / "cv.docx"))
    for s, (lines, fill) in zip(r.slots, [(3, 0.9), (3, 0.9), (2, 0.9), (4, 0.9), (1, 0.5), (1, 0.5)]):
        s.lines, s.last_fill = lines, fill
    return r


def test_too_long_names_how_many_lines_to_save_and_where(tmp_path):
    r = _measured(tmp_path)
    found = tailor.problems(r, tailor.Layout(pages=2, empty_lines=0, overflow_lines=3))
    assert found[0].startswith("The resume is 3 line(s) too long")
    assert "Save exactly 3 line(s)" in found[0] and "a2 (4 lines now) to" in found[0]
    assert "(3 lines" not in found[0]  # only 4-line project bullets are offered
    assert "aren't enough 4-line project bullets" in found[0]  # one offered for three lines


def test_free_lines_must_be_filled(tmp_path):
    r = _measured(tmp_path)
    r.slots[3].lines, r.slots[3].last_fill = 3, 0.45
    found = tailor.problems(r, tailor.Layout(1, 4.0, 0, free_lines=2.4))
    assert found[0].startswith("The page has 2 free line(s)") and "a2 (3 lines now) to" in found[0]
    assert found[1].startswith("a2: 3 lines, last line only 45% full. Fill its last line")
    assert tailor.problems(r, tailor.Layout(1, 4.0, 0, free_lines=0.6))[0].startswith("a2:")  # under a line: spacing
    r.slots[3].last_fill = 0.09  # one word on the last line: cut it, don't pad it
    assert "a2: 3 lines, last line only 9% full. Cut: rewrite it to" in tailor.problems(r, tailor.Layout(1, 0, 0))[0]
    r.slots[3].lines = 5
    assert tailor.problems(r, tailor.Layout(1, 0, 0))[0].startswith("a2: 5 lines; a bullet is at most 4. Cut")


def test_spacing_goes_into_the_paragraph_in_schema_order():
    p = '<w:p><w:pPr><w:pStyle w:val="CompanyLine"/><w:jc w:val="left"/><w:rPr><w:b/></w:rPr></w:pPr></w:p>'
    assert tailor.with_space(p, 180) == ('<w:p><w:pPr><w:pStyle w:val="CompanyLine"/><w:spacing w:before="180"/>'
                                         '<w:jc w:val="left"/><w:rPr><w:b/></w:rPr></w:pPr></w:p>')
    q = '<w:p><w:pPr><w:spacing w:after="30"/></w:pPr></w:p>'
    assert tailor.with_space(q, 100) == '<w:p><w:pPr><w:spacing w:before="100" w:after="30"/></w:pPr></w:p>'
    assert tailor.with_space(tailor.with_space(q, 100), 40).count("w:before=") == 1


def test_fit_page_finds_the_most_space_that_still_fits(tmp_path, monkeypatch):
    source = make_resume(tmp_path / "cv.docx")
    r = tailor.read_resume(source)
    assert tailor.gaps(r) == [6]  # the second company line (the only heading is the first)

    def fake_pdf(docx, work):  # one page while the second company has at most 7 pt before it
        before = re.findall(r'w:before="(\d+)"', zipfile.ZipFile(docx).read("word/document.xml").decode())
        pdf = docx.with_suffix(".pdf")
        pdf.write_text("2" if before and int(before[0]) > 140 else "1")
        return pdf

    monkeypatch.setattr(tailor, "to_pdf", fake_pdf)
    monkeypatch.setattr(tailor, "pdf_lines",
                        lambda pdf: ([tailor._Line(int(pdf.read_text()), 0, 0, 1, 1, "x")], 800))
    monkeypatch.setattr(tailor, "measure", lambda resume, xml, pdf: tailor.Layout(1, 0, 0, pitch=12))
    xml, layout = tailor.fit_page(r, r.xml, source, tmp_path, tmp_path)
    assert 6.25 <= layout.extra_space <= 7  # within the search's 0.75 pt
    assert layout.free_lines < 1
    assert 'w:before="1' in tailor._PARA.findall(xml)[6]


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
    layouts = iter([tailor.Layout(2, 0, 4), tailor.Layout(1, 1.0, 0, free_lines=0.4)])  # too long, then fits

    def fake_pdf(docx, work):
        pdf = docx.with_suffix(".pdf")
        pdf.write_bytes(b"%PDF")
        return pdf

    monkeypatch.setattr(tailor, "to_pdf", fake_pdf)
    monkeypatch.setattr(tailor, "measure", lambda r, xml, pdf: tailor.Layout(1, 1.0, 0))
    monkeypatch.setattr(tailor, "fit_page", lambda r, xml, *a: (xml, next(layouts)))
    monkeypatch.setattr(tailor, "pdf_lines", lambda pdf: ([tailor._Line(1, 0, 0, 1, 1, "x")], 800))
    fake = FakeClaude(_answer(), _answer(summary="Shorter."))
    result = tailor.tailor_job(conn, settings, kit, runner=fake, today=date(2026, 12, 2))

    assert len(fake.calls) == 2  # asked once, revised once
    command, kwargs = fake.calls[1]
    assert "4 line(s) too long" in kwargs["input"] and "Tailor it." in kwargs["input"]
    assert json.loads(command[command.index("--json-schema") + 1])["properties"]["resume"]["enum"] == ["cv.docx"]
    assert result.revisions == 1 and result.pages == 1 and result.match_percent == 80
    folder = settings.database.parent / "applications" / "AI Engineer - Bank"
    assert result.folder == folder
    assert sorted(p.name for p in folder.iterdir()) == [
        "Alex_Sample_Cover_Letter.docx", "Alex_Sample_Cover_Letter.pdf", "Alex_Sample_Resume.docx",
        "Alex_Sample_Resume.pdf", "notes.md"]
    notes = (folder / "notes.md").read_text()
    assert "Kafka" in notes and "Match: 80%" in notes and "## Shortlist" in notes and "0 free line(s) left" in notes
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


def test_jobs_are_tailored_in_parallel(settings, tmp_path, monkeypatch):
    import threading

    from fastapi.testclient import TestClient

    from jobradar.web import app as web_app

    db_path = tmp_path / "web.db"
    db.connect(db_path).close()
    started, release = [], threading.Event()

    def fake_tailor(conn, settings_, job_id, progress=None):
        started.append(job_id)
        release.wait(5)
        return tailor.Result(tmp_path / f"job-{job_id}", "cv.docx", 70, 1, 1)

    monkeypatch.setattr(tailor, "tailor_job", fake_tailor)
    client = TestClient(web_app.create_app(settings, db_path))
    assert client.post("/api/jobs/1/tailor").status_code == 202
    assert client.post("/api/jobs/2/tailor").status_code == 202  # another job: runs alongside
    assert client.post("/api/jobs/1/tailor").status_code == 409  # the same job twice: no
    for _ in range(100):
        if len(started) == 2:
            break
        threading.Event().wait(0.02)
    assert sorted(started) == [1, 2]  # both running at once
    assert client.get("/api/jobs/1/tailor").json()["running"] is True
    release.set()
    for _ in range(100):
        if not client.get("/api/jobs/2/tailor").json()["running"]:
            break
        threading.Event().wait(0.02)
    assert "job-2" in client.get("/api/jobs/2/tailor").json()["result"]
    assert client.get("/api/jobs/3/tailor").json()["name"] is None  # never asked
