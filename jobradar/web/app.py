"""FastAPI app: the JSON API under /api, and the built React UI for every other path.

Run with `jobradar serve`. The UI is built from frontend/ into ./static
(`npm run build`); until then, non-API paths show how to build it.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing
from datetime import date
from pathlib import Path
from urllib.parse import quote_plus

import httpx
from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel

from .. import backup, candidates, dashboard, db, enrich, levels, manual, queries, removal, resumes, scan, tailor, tracking
from ..apply.browser import playwright_ready
from ..apply.greenhouse import ApplyError
from ..apply.run import plan_application
from ..profile import ProfileError, load_profile
from ..boards import BoardError, board_page, normalize_board
from ..detect import Detected, detect_company
from ..http import FetchError, HttpClient
from ..config import Settings
from ..connectors import CONNECTORS
from ..export import jobs_csv
from ..locations import PROVINCE_NAMES
from ..models import COMPANY_STATUSES, JOB_STATUSES, SIZE_BANDS, UNKNOWN_SIZE, WORKPLACES, Location, size_band
from ..roles import rules_for, sync_roles
from .applier import ApplyRunner
from .scanner import ScanRunner
from .tasks import TaskRunner

TAILOR_AT_ONCE = 4  # tailored applications made at the same time; more wait their turn

STATIC_DIR = Path(__file__).parent / "static"

PROVINCES = [
    ("ON", "Ontario"), ("QC", "Quebec"), ("BC", "British Columbia"), ("AB", "Alberta"),
    ("MB", "Manitoba"), ("SK", "Saskatchewan"), ("NS", "Nova Scotia"), ("NB", "New Brunswick"),
    ("NL", "Newfoundland and Labrador"), ("PE", "Prince Edward Island"), ("YT", "Yukon"),
    ("NT", "Northwest Territories"), ("NU", "Nunavut"),
]
assert {code for code, _ in PROVINCES} <= set(PROVINCE_NAMES.values())

MAX_PAGE_SIZE = 200

NOT_BUILT = """<!doctype html><meta charset="utf-8"><title>Job Radar</title>
<body style="font-family:system-ui;max-width:40rem;margin:4rem auto;line-height:1.5">
<h1>Job Radar</h1><p>The API is running, but the web UI hasn't been built yet. In the project folder:</p>
<pre>cd frontend
npm install
npm run build</pre><p>Then reload this page.</p></body>"""


# --- request bodies (fields left out are not changed) ----------------------------------

class JobPatch(BaseModel):
    status: str | None = None
    notes: str | None = None
    applied_at: str | None = None


class CompanyPatch(BaseModel):
    status: str | None = None
    notes: str | None = None
    employee_count: int | None = None
    canadian: bool | None = None
    careers_url: str | None = None


class CompaniesRemove(BaseModel):
    ids: list[int]
    include_tracked: bool = False


class BoardIn(BaseModel):
    system: str
    slug_or_url: str


class CompanyIn(BaseModel):
    name: str
    canadian: bool = True
    careers_url: str | None = None
    board: BoardIn | None = None


class BoardPatch(BaseModel):
    enabled: bool | None = None
    confirmed: bool | None = None


class SavedSearchIn(BaseModel):
    name: str
    query: str = ""
    filters: dict = {}
    use_for_sources: bool = False


class SavedSearchPatch(BaseModel):
    name: str | None = None
    use_for_sources: bool | None = None


class ScanIn(BaseModel):
    company_id: int | None = None


class ApproveIn(BaseModel):
    system: str | None = None
    slug_or_url: str | None = None


class DetectIn(BaseModel):
    name: str
    careers_url: str | None = None
    canadian: bool = True


class LinkIn(BaseModel):
    url: str


class ManualJobIn(BaseModel):
    url: str
    title: str
    company: str = ""
    company_id: int | None = None
    city: str = ""
    province: str = ""
    remote: bool = False
    description: str = ""
    posted_at: str | None = None
    employment_type: str = ""
    salary: str = ""
    status: str = "saved"


class ApplyIn(BaseModel):
    resume: str


class EnrichIn(BaseModel):
    company_id: int | None = None


def _given(model: BaseModel) -> dict:
    """Only the fields the client actually sent (null included)."""
    return {name: getattr(model, name) for name in model.model_fields_set}


# --- serialization -----------------------------------------------------------------

def _location(loc: Location) -> dict:
    return {"label": loc.label(), "city": loc.city, "province": loc.province, "country": loc.country,
            "remote": loc.remote, "in_canada": loc.in_canada}


def _job_summary(row: dict) -> dict:
    return {
        "id": row["id"], "title": row["title"], "url": row["url"],
        "company_id": row["company_id"], "company": row["company"], "company_status": row["company_status"],
        "employee_count": row["employee_count"], "size_band": size_band(row["employee_count"]),
        "system": row["system"], "board_confirmed": bool(row["board_confirmed"]),
        "location": queries.location_label(row["locations"]),
        "provinces": queries.provinces_of(row["locations"]),
        "workplace": row["workplace"], "posted_at": row["posted_at"], "salary": row["salary_text"],
        "status": row["status"], "notes": row["notes"], "applied_at": row["applied_at"],
        "first_seen": row["first_seen"], "last_seen": row["last_seen"], "closed_at": row["closed_at"],
        "roles": [c for c in (row.get("role_categories") or "").split(",") if c],
        "level": row.get("experience_level"), "min_years": row.get("min_years"),
        "level_source": row.get("level_source"),
        # The same job posted for other places, this one included (None when it's the only one).
        "group": [{
            "id": m["id"], "url": m["url"], "status": m["status"], "applied_at": m["applied_at"],
            "closed_at": m["closed_at"], "location": queries.location_label(m["locations"]),
        } for m in row["group"]] if row.get("group") else None,
    }


def _careers_page(row: dict) -> str | None:
    """Where to see the company's jobs: its careers page if known, else its job board's public page
    (an enabled, confirmed board first)."""
    if row["careers_url"]:
        return row["careers_url"]
    boards = sorted(row["boards"], key=lambda b: (not b["enabled"], not b["confirmed"]))
    return next((page for b in boards if (page := board_page(b["system"], b["slug_or_url"]))), None)


def _company(row: dict) -> dict:
    return {
        "careers_page": _careers_page(row),
        "id": row["id"], "name": row["name"], "canadian": bool(row["canadian"]), "status": row["status"],
        "notes": row["notes"], "careers_url": row["careers_url"], "employee_count": row["employee_count"],
        "size_band": size_band(row["employee_count"]), "size_source": row["size_source"],
        "size_suggestion": json.loads(row["size_suggestion"]) if row["size_suggestion"] else None,
        "hq": ", ".join(p for p in (row["hq_city"], row["hq_province"], row["hq_country"]) if p) or None,
        "canada_open": row["canada_open"], "wanted_open": row["wanted_open"], "total_open": row["total_open"],
        "boards": [{
            "id": b["id"], "system": b["system"], "slug_or_url": b["slug_or_url"],
            "confirmed": bool(b["confirmed"]), "enabled": bool(b["enabled"]),
            "last_scanned_at": b["last_scanned_at"], "last_error": b["last_error"], "total_open": b["total_open"],
            "failures": b.get("failures", 0),
        } for b in row["boards"]],
    }


def _detected(d: Detected) -> dict:
    return {"system": d.system, "slug_or_url": d.slug_or_url, "how": d.how, "confidence": d.confidence,
            "note": d.note, "jobs_canada": d.jobs_canada, "jobs_total": d.jobs_total}


def _candidate(row: dict) -> dict:
    keys = ("id", "name", "tagline", "employees", "hq_country", "hq_province", "hq_city", "jobs_url",
            "detected_system", "detected_slug", "detect_note", "company_id", "company_name", "decision",
            "first_seen", "gone_at")
    return {k: row.get(k) for k in keys} | {"size_band": size_band(row.get("employees"))}


def linkedin_search_url(title: str, company: str) -> str:
    """A plain link to LinkedIn's job search (no automation; see docs/02)."""
    return f"https://www.linkedin.com/jobs/search/?keywords={quote_plus(f'{title} {company}')}&location=Canada"


# --- filters from the query string -----------------------------------------------------

def _list(request: Request, name: str) -> list[str]:
    value = request.query_params.get(name, "")
    return [v.strip() for v in value.split(",") if v.strip()]


def _flag(request: Request, name: str) -> bool:
    return request.query_params.get(name, "").lower() in ("1", "true", "yes", "on")


def _int(request: Request, name: str, default: int | None = None) -> int | None:
    value = request.query_params.get(name)
    if value in (None, ""):
        return default
    try:
        return int(value)
    except ValueError:
        raise HTTPException(400, f"{name} must be a whole number") from None


def job_filter(request: Request, max_age_days: int = 0) -> queries.JobFilter:
    return queries.JobFilter(
        max_age_days=max_age_days,
        query=request.query_params.get("q") or None,
        title_only=_flag(request, "title_only"),
        provinces=_list(request, "provinces"),
        size_bands=_list(request, "sizes"),
        company_ids=[int(v) for v in _list(request, "company") if v.isdigit()],
        statuses=_list(request, "status"),
        company_statuses=_list(request, "company_status"),
        include_ignored=_flag(request, "include_ignored"),
        posted_within_days=_int(request, "posted_within"),
        posted_before_days=_int(request, "posted_before"),
        systems=_list(request, "systems"),
        workplaces=_list(request, "workplaces"),
        has_salary=_flag(request, "has_salary"),
        include_closed=_flag(request, "include_closed"),
        new_since=request.query_params.get("new_since") or None,
        all_roles=_flag(request, "all_roles"),
        role_categories=_list(request, "roles"),
        levels=_list(request, "levels"),
        years=_list(request, "years"),
    )


# --- the app -------------------------------------------------------------------------

def create_app(settings: Settings, db_path: Path | None = None,
               transport: httpx.AsyncBaseTransport | None = None, apply_filler=None) -> FastAPI:
    db_path = db_path or settings.database
    with closing(db.connect(db_path)) as c:  # create / migrate before the first request
        sync_roles(c, settings.root)
    runner = ScanRunner(settings, db_path, transport=transport)
    tasks = TaskRunner()
    applier = ApplyRunner(db_path, filler=apply_filler)
    app = FastAPI(title="Job Radar", docs_url="/api/docs", openapi_url="/api/openapi.json")
    app.state.runner = runner
    app.state.tasks = tasks
    app.state.applier = applier

    def detect(name: str, careers_url: str | None, canadian: bool) -> list[Detected]:
        async def go():
            async with HttpClient(settings, transport=transport) as client:
                return await detect_company(client, settings, name, careers_url, canadian)
        return asyncio.run(go())

    def get_conn() -> Iterator[sqlite3.Connection]:
        with closing(db.connect(db_path)) as conn:
            yield conn

    def roles_conn() -> Iterator[sqlite3.Connection]:
        """A connection with role categories up to date (roles.toml may have changed)."""
        with closing(db.connect(db_path)) as conn:
            sync_roles(conn, settings.root)
            yield conn

    RolesConn = Depends(roles_conn)

    Conn = Depends(get_conn)

    @app.exception_handler(tracking.NotFoundError)
    async def _not_found(_, exc):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(tracking.InvalidValue)
    async def _invalid(_, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(candidates.CandidateError)
    async def _bad_candidate(_, exc):
        status = 404 if isinstance(exc, candidates.CandidateNotFound) else 409
        return JSONResponse({"detail": str(exc)}, status_code=status)

    @app.exception_handler(BoardError)
    async def _bad_board(_, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    # meta

    @app.get("/api/meta")
    def meta(conn: sqlite3.Connection = RolesConn):
        rules = rules_for(settings.root)
        open_jobs = queries.search_jobs(conn, queries.JobFilter(include_ignored=True,
                                                                max_age_days=settings.max_age_days), limit=0)[0]
        return {
            "provinces": [{"code": c, "name": n} for c, n in PROVINCES],
            "job_statuses": list(JOB_STATUSES),
            "company_statuses": list(COMPANY_STATUSES),
            "size_bands": [label for label, _, _ in SIZE_BANDS] + [UNKNOWN_SIZE],
            "systems": sorted(CONNECTORS),  # every system a board can use
            "systems_in_use": queries.systems_in_use(conn),  # the ones with jobs, for filtering
            "workplaces": list(WORKPLACES),
            "open_jobs": open_jobs,
            "role_categories": [] if rules is None else [
                {"name": name, "label": label, "enabled": name in rules.enabled}
                for name, label in rules.labels.items()],
            "companies": conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0],
            "levels": [*levels.LEVELS, levels.UNKNOWN_LEVEL],
            "year_bands": [value for value, _, _ in levels.YEAR_BANDS] + [levels.NO_YEARS],
            "levels_to_ask": len(levels.jobs_to_ask(conn)),
            "ollama_model": settings.ollama.model,
            "ai_name": settings.ai_name,
        }

    @app.post("/api/visit")
    def visit(conn: sqlite3.Connection = Conn):
        return {"previous": tracking.record_visit(conn)}

    # jobs

    @app.get("/api/jobs")
    def list_jobs(request: Request, conn: sqlite3.Connection = RolesConn):
        f = job_filter(request, settings.max_age_days)
        page = max(_int(request, "page", 1), 1)
        page_size = min(max(_int(request, "page_size", 50), 1), MAX_PAGE_SIZE)
        try:
            total, rows = queries.search_jobs(
                conn, f, sort=request.query_params.get("sort") or None,
                descending=request.query_params.get("order", "desc") != "asc",
                limit=page_size, offset=(page - 1) * page_size,
                # One row per job posted for several places, unless group=0.
                group=request.query_params.get("group") != "0",
            )
        except sqlite3.OperationalError as exc:
            raise HTTPException(400, f"search syntax: {exc}") from exc
        return {"total": total, "page": page, "page_size": page_size, "items": [_job_summary(r) for r in rows]}

    @app.get("/api/jobs/provinces")
    def province_counts(request: Request, conn: sqlite3.Connection = RolesConn):
        try:
            return queries.province_counts(conn, job_filter(request, settings.max_age_days))
        except sqlite3.OperationalError as exc:
            raise HTTPException(400, f"search syntax: {exc}") from exc

    @app.get("/api/jobs.csv")
    def export_csv(request: Request, conn: sqlite3.Connection = RolesConn):
        try:
            text = jobs_csv(conn, job_filter(request, settings.max_age_days), sort=request.query_params.get("sort") or None)
        except sqlite3.OperationalError as exc:
            raise HTTPException(400, f"search syntax: {exc}") from exc
        name = f"jobradar-{date.today().isoformat()}.csv"
        return Response(text, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    # jobs added by hand

    @app.post("/api/jobs/from-link")
    def read_job_link(body: LinkIn, conn: sqlite3.Connection = Conn):
        """A stored job with this link, or a draft read from the page for the user to check."""
        try:
            if (found := manual.existing_job(conn, body.url)) is not None:
                return {"existing": found}

            async def go():
                async with HttpClient(settings, transport=transport) as client:
                    return await manual.read_link(conn, client, body.url)
            return {"draft": asyncio.run(go()).as_dict()}
        except manual.ManualJobError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/jobs/manual", status_code=201)
    def add_manual_job(body: ManualJobIn, conn: sqlite3.Connection = Conn):
        try:
            job_id, new = manual.save_job(conn, **body.model_dump())
        except manual.ManualJobError as exc:
            raise HTTPException(400, str(exc)) from exc
        sync_roles(conn, settings.root)  # role and level for the new job
        return {"id": job_id, "new": new}

    # filling in applications (Greenhouse), for you to check and submit

    @app.get("/api/apply/setup")
    def apply_setup():
        """What's needed before "Apply" works: Playwright, your profile, a résumé."""
        try:
            profile = load_profile(settings.root)
            profile_state = {"ok": not profile.missing, "missing": profile.missing, "error": None}
        except ProfileError as exc:
            profile_state = {"ok": False, "missing": [], "error": str(exc)}
        return {"browser": None if apply_filler else playwright_ready(), "profile": profile_state,
                "resumes": resumes.list_resumes(db_path.parent)}

    @app.post("/api/resumes", status_code=201)
    async def upload_resume(file: UploadFile = File(...)):
        try:
            name = resumes.save_resume(db_path.parent, file.filename or "", await file.read())
        except resumes.ResumeError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"name": name, "resumes": resumes.list_resumes(db_path.parent)}

    @app.post("/api/jobs/{job_id}/apply", status_code=202)
    def apply(job_id: int, body: ApplyIn, conn: sqlite3.Connection = Conn):
        if applier.busy:
            raise HTTPException(409, "An application window is already open; finish or close it first.")
        if not apply_filler and (missing := playwright_ready()):
            raise HTTPException(400, missing)
        try:
            plan = plan_application(conn, settings, job_id, body.resume, db_path.parent, transport=transport)
        except (ApplyError, ProfileError, resumes.ResumeError) as exc:
            raise HTTPException(400, str(exc)) from exc
        applier.start(plan, body.resume)
        return applier.state()

    @app.get("/api/apply/current")
    def apply_state():
        return applier.state()

    @app.get("/api/applications")
    def applications(conn: sqlite3.Connection = Conn):
        """Where each tracked job stands, for the Applications page."""
        return dashboard.application_dashboard(conn)

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: int, conn: sqlite3.Connection = Conn):
        row = conn.execute(
            """
            SELECT j.*, c.id AS company_id, c.name AS company, c.employee_count, c.status AS company_status,
                   c.careers_url, b.system, b.confirmed AS board_confirmed
            FROM jobs j JOIN boards b ON b.id = j.board_id JOIN companies c ON c.id = b.company_id
            WHERE j.id = ?
            """,
            (job_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(404, f"job {job_id} not found")
        job = dict(row)
        queries.attach_locations(conn, [job])
        return {
            **_job_summary(job),
            "department": job["department"], "employment_type": job["employment_type"],
            "description": job["description"], "status_changed_at": job["status_changed_at"],
            "locations": [_location(l) for l in job["locations"]],
            "events": tracking.job_events(conn, job_id),
            "links": {"job": job["url"], "careers": job["careers_url"],
                      "linkedin": linkedin_search_url(job["title"], job["company"])},
        }

    @app.patch("/api/jobs/{job_id}")
    def patch_job(job_id: int, body: JobPatch, conn: sqlite3.Connection = Conn):
        return tracking.update_job(conn, job_id, **_given(body))

    # companies and boards

    @app.get("/api/companies")
    def companies(request: Request, conn: sqlite3.Connection = RolesConn):
        rows = queries.list_companies(conn, query=request.query_params.get("q"),
                                      size_bands=_list(request, "sizes"), statuses=_list(request, "status"))
        return [_company(r) for r in rows]

    @app.get("/api/companies/{company_id}")
    def company(company_id: int, conn: sqlite3.Connection = Conn):
        rows = queries.list_companies(conn, company_id=company_id)
        if not rows:
            raise HTTPException(404, f"company {company_id} not found")
        return _company(rows[0])

    @app.post("/api/companies", status_code=201)
    def add_company(body: CompanyIn, conn: sqlite3.Connection = Conn):
        name = body.name.strip()
        if not name:
            raise HTTPException(400, "a company needs a name")
        if conn.execute("SELECT 1 FROM companies WHERE name = ?", (name,)).fetchone():
            raise HTTPException(409, f"{name} is already in the list")
        slug = normalize_board(body.board.system, body.board.slug_or_url) if body.board else None
        company_id = db.upsert_company(conn, name, canadian=body.canadian, careers_url=body.careers_url or None)
        if body.board:
            db.upsert_board(conn, company_id, body.board.system, slug, confirmed=True)
        return _company(queries.list_companies(conn, company_id=company_id)[0])

    @app.post("/api/companies/remove")
    def remove_companies(body: CompaniesRemove, conn: sqlite3.Connection = Conn):
        if not body.ids:
            raise HTTPException(422, "no companies given")
        return removal.remove_companies(conn, body.ids, db_path.parent, include_tracked=body.include_tracked)

    @app.patch("/api/companies/{company_id}")
    def patch_company(company_id: int, body: CompanyPatch, conn: sqlite3.Connection = Conn):
        tracking.update_company(conn, company_id, **_given(body))
        return _company(queries.list_companies(conn, company_id=company_id)[0])

    @app.post("/api/companies/{company_id}/boards", status_code=201)
    def add_board(company_id: int, body: BoardIn, conn: sqlite3.Connection = Conn):
        if conn.execute("SELECT 1 FROM companies WHERE id = ?", (company_id,)).fetchone() is None:
            raise HTTPException(404, f"company {company_id} not found")
        slug = normalize_board(body.system, body.slug_or_url)
        owner = conn.execute("SELECT company_id FROM boards WHERE system = ? AND slug_or_url = ?",
                             (body.system, slug)).fetchone()
        if owner and owner[0] != company_id:
            raise HTTPException(409, "that board already belongs to another company")
        db.upsert_board(conn, company_id, body.system, slug, confirmed=True, enabled=True)
        return _company(queries.list_companies(conn, company_id=company_id)[0])

    @app.patch("/api/boards/{board_id}")
    def patch_board(board_id: int, body: BoardPatch, conn: sqlite3.Connection = Conn):
        tracking.update_board(conn, board_id, **_given(body))
        return dict(conn.execute("SELECT * FROM boards WHERE id = ?", (board_id,)).fetchone())

    @app.post("/api/companies/{company_id}/accept-size")
    def accept_size(company_id: int, conn: sqlite3.Connection = Conn):
        if not enrich.accept_suggestion(conn, company_id):
            raise HTTPException(409, "there is no size suggestion to accept, or a better size is already set")
        return _company(queries.list_companies(conn, company_id=company_id)[0])

    @app.post("/api/detect")
    def detect_board(body: DetectIn):
        """Which job board a company uses, from its careers link or its name."""
        return [_detected(d) for d in detect(body.name, body.careers_url, body.canadian)]

    # company sizes

    @app.post("/api/enrich", status_code=202)
    def start_enrich(body: EnrichIn | None = None, conn: sqlite3.Connection = Conn):
        if body and body.company_id is not None:
            row = conn.execute("SELECT name FROM companies WHERE id = ?", (body.company_id,)).fetchone()
            if row is None:
                raise HTTPException(404, f"company {body.company_id} not found")
            summary = enrich.run_enrich(conn, settings, company=row["name"], transport=transport)
            return {"result": "; ".join(summary.details) or "No size found on Wikidata."}

        def work(progress) -> str:
            with closing(db.connect(db_path)) as own:
                s = enrich.run_enrich(own, settings, transport=transport, progress=progress)
            return (f"Looked up {s.looked_up} companies: {s.from_wikidata} sizes from Wikidata, "
                    f"{s.suggested} suggestions to check, {s.estimated} estimated.")

        if not tasks.start("sizes", work):
            raise HTTPException(409, "another task is already running")
        return tasks.state()

    @app.post("/api/find-boards", status_code=202)
    def start_find_boards():
        from ..detect import find_missing_boards

        def work(progress) -> str:
            with closing(db.connect(db_path)) as own:
                s = asyncio.run(find_missing_boards(own, settings, transport=transport, progress=progress))
            return (f"Checked {s.checked} companies without a job board: found {s.found}"
                    f" ({s.unconfirmed} guessed from the name; confirm those on each company's page).")

        if not tasks.start("find-boards", work):
            raise HTTPException(409, "another task is already running")
        return tasks.state()

    # experience levels the rules couldn't work out

    @app.post("/api/levels/ask", status_code=202)
    def start_ask_levels():
        def work(progress) -> str:
            with closing(db.connect(db_path)) as own:
                s = levels.run_ask(own, settings, transport=transport, progress=progress)
            text = (f"Asked {s.model} about {s.asked} jobs: {s.levels_found} levels and "
                    f"{s.years_found} years of experience found")
            if s.failed:
                text += f", {s.failed} answers unusable"
            return text + (f". Stopped early: {s.stopped}" if s.stopped else ".")

        if not tasks.start("levels", work):
            raise HTTPException(409, "another task is already running")
        return tasks.state()

    # Tailoring runs per job, several at once (each is its own Claude request and
    # LibreOffice); at most TAILOR_AT_ONCE work at a time, the rest wait their turn.
    tailoring: dict[int, TaskRunner] = {}
    tailor_slots = threading.Semaphore(TAILOR_AT_ONCE)

    @app.post("/api/jobs/{job_id}/tailor", status_code=202)
    def start_tailor(job_id: int):
        def work(progress) -> str:
            with tailor_slots, closing(db.connect(db_path)) as own:
                r = tailor.tailor_job(own, settings, job_id, progress=progress)
            text = (f"Saved to {r.folder}: resume ({r.pages} page, {r.revisions} revision(s), "
                    f"{r.resume_file}) and cover letter. Match {r.match_percent}%.")
            return text + (f" {len(r.warnings)} thing(s) to check in notes.md." if r.warnings else "")

        runner = tailoring.setdefault(job_id, TaskRunner())
        if not runner.start("tailor", work):
            raise HTTPException(409, "this job is already being tailored")
        return runner.state()

    @app.get("/api/jobs/{job_id}/tailor")
    def tailor_state(job_id: int):
        runner = tailoring.get(job_id)
        return runner.state() if runner else TaskRunner().state()

    @app.get("/api/tasks/current")
    def current_task():
        return tasks.state()

    # candidates (companies suggested by outside lists)

    @app.get("/api/candidates")
    def list_candidates(request: Request, conn: sqlite3.Connection = Conn):
        rows = candidates.list_candidates(
            conn, decision=request.query_params.get("decision", "pending"),
            scope=request.query_params.get("scope", "canada"), query=request.query_params.get("q"))
        return {"refreshed_at": db.get_setting(conn, "stillhiring_refreshed_at"),
                "items": [_candidate(r) for r in rows]}

    @app.post("/api/candidates/refresh")
    def refresh_candidates(conn: sqlite3.Connection = Conn):
        try:
            s = candidates.refresh(conn, settings, transport=transport)
        except FetchError as exc:
            raise HTTPException(502, f"stillhiring.today couldn't be read: {exc}") from exc
        return {"total": s.total, "new": s.new, "gone": s.gone, "canadian": s.canadian,
                "linked": s.linked, "sizes": s.sizes}

    @app.post("/api/candidates/{listing_id}/approve")
    def approve_candidate(listing_id: int, body: ApproveIn | None = None, conn: sqlite3.Connection = Conn):
        body = body or ApproveIn()
        company_id = candidates.approve(conn, listing_id, body.system, body.slug_or_url)
        return {"company_id": company_id}

    @app.post("/api/candidates/{listing_id}/reject")
    def reject_candidate(listing_id: int, conn: sqlite3.Connection = Conn):
        candidates.decide(conn, listing_id, "rejected")
        return {"ok": True}

    @app.post("/api/candidates/{listing_id}/restore")
    def restore_candidate(listing_id: int, conn: sqlite3.Connection = Conn):
        candidates.decide(conn, listing_id, "pending")
        return {"ok": True}

    @app.post("/api/candidates/{listing_id}/detect")
    def detect_candidate(listing_id: int, conn: sqlite3.Connection = Conn):
        row = conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone()
        if row is None:
            raise HTTPException(404, f"candidate {listing_id} not found")
        found = detect(row["name"], row["jobs_url"], row["hq_country"] == "CA")
        best = found[0] if found else None
        candidates.set_detected(conn, listing_id, best.system if best else None, best.slug_or_url if best else None,
                                best.note if best else "No job board found; add one by hand.")
        return {"options": [_detected(d) for d in found]}

    @app.post("/api/candidates/detect-all", status_code=202)
    def detect_all(conn: sqlite3.Connection = Conn):
        todo = [dict(r) for r in conn.execute(
            "SELECT id, name, jobs_url, hq_country FROM listings WHERE decision = 'pending' AND hq_country = 'CA' "
            "AND detected_system IS NULL AND detect_note IS NULL AND gone_at IS NULL")]

        def work(progress) -> str:
            found = 0
            with closing(db.connect(db_path)) as own:
                for i, row in enumerate(todo, start=1):
                    hits = detect(row["name"], row["jobs_url"], True)
                    best = hits[0] if hits else None
                    found += best is not None
                    candidates.set_detected(own, row["id"], best.system if best else None,
                                            best.slug_or_url if best else None,
                                            best.note if best else "No job board found; add one by hand.")
                    progress(i, len(todo))
            return f"Found job boards for {found} of {len(todo)} companies."

        if not tasks.start("boards", work):
            raise HTTPException(409, "another task is already running")
        return tasks.state()

    # saved searches

    @app.get("/api/saved-searches")
    def saved_searches(conn: sqlite3.Connection = Conn):
        return tracking.list_saved_searches(conn)

    @app.post("/api/saved-searches", status_code=201)
    def save_search(body: SavedSearchIn, conn: sqlite3.Connection = Conn):
        search_id = tracking.save_search(conn, body.name, body.query, body.filters, body.use_for_sources)
        return next(s for s in tracking.list_saved_searches(conn) if s["id"] == search_id)

    @app.patch("/api/saved-searches/{search_id}")
    def patch_search(search_id: int, body: SavedSearchPatch, conn: sqlite3.Connection = Conn):
        tracking.update_saved_search(conn, search_id, **_given(body))
        return next(s for s in tracking.list_saved_searches(conn) if s["id"] == search_id)

    @app.delete("/api/saved-searches/{search_id}", status_code=204)
    def delete_search(search_id: int, conn: sqlite3.Connection = Conn):
        tracking.delete_saved_search(conn, search_id)
        return Response(status_code=204)

    # backups and board health (shown on the Scans page)

    @app.get("/api/companies/{company_id}/history")
    def company_history(company_id: int, conn: sqlite3.Connection = Conn):
        if conn.execute("SELECT 1 FROM companies WHERE id = ?", (company_id,)).fetchone() is None:
            raise HTTPException(404, f"company {company_id} not found")
        return queries.company_history(conn, company_id)

    @app.get("/api/backup")
    def backup_status():
        return backup.backup_status(db_path.parent)

    @app.post("/api/backup", status_code=201)
    def make_backup(conn: sqlite3.Connection = Conn):
        try:
            backup.make_backup(conn, db_path.parent)
        except backup.BackupError as exc:
            raise HTTPException(500, str(exc)) from exc
        return backup.backup_status(db_path.parent)

    @app.get("/api/boards/failing")
    def failing_boards(conn: sqlite3.Connection = Conn):
        paused = scan.paused_systems(settings)
        return {"after": queries.FAILING_AFTER, "boards": queries.failing_boards(conn, paused=paused),
                "paused": sorted(paused)}

    # scans

    @app.post("/api/scans", status_code=202)
    def start_scan(body: ScanIn | None = None, conn: sqlite3.Connection = Conn):
        company = None
        if body and body.company_id is not None:
            row = conn.execute("SELECT name FROM companies WHERE id = ?", (body.company_id,)).fetchone()
            if row is None:
                raise HTTPException(404, f"company {body.company_id} not found")
            company = row["name"]
        if not runner.start(company):
            raise HTTPException(409, "a scan is already running")
        return runner.state()

    @app.get("/api/scans/current")
    def current_scan():
        return runner.state()

    @app.get("/api/scans")
    def scans(conn: sqlite3.Connection = Conn):
        return queries.scan_history(conn)

    @app.get("/api/scans/{scan_id}")
    def scan_detail(scan_id: int, conn: sqlite3.Connection = Conn):
        row = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
        if row is None:
            raise HTTPException(404, f"scan {scan_id} not found")
        return {"scan": dict(row), "results": queries.scan_results(conn, scan_id)}

    # the UI: real files from static/, index.html for every other path

    @app.get("/api/{rest:path}", include_in_schema=False)
    def api_not_found(rest: str):
        raise HTTPException(404, f"no API endpoint /api/{rest}")

    @app.get("/{path:path}", include_in_schema=False)
    def ui(path: str):
        index = STATIC_DIR / "index.html"
        if not index.is_file():
            return HTMLResponse(NOT_BUILT)
        target = (STATIC_DIR / path).resolve()
        if path and target.is_file() and STATIC_DIR.resolve() in target.parents:
            return FileResponse(target)
        return FileResponse(index, headers={"Cache-Control": "no-cache"})

    return app
