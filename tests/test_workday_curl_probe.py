"""Offline tests for the Workday curl_cffi prototype.

No network: fake sessions stand in for httpx and curl_cffi, and the recorded
Sun Life answer (tests/fixtures/workday_sunlife_search.json) is the "it works"
case.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from jobradar.http import FetchError
from jobradar.prototypes import workday_curl as proto

FIXTURES = Path(__file__).parent / "fixtures"
SUNLIFE = json.loads((FIXTURES / "workday_sunlife_search.json").read_text())
TD = "https://td.wd3.myworkdayjobs.com/TD_Bank_Careers"


class FakeResponse:
    def __init__(self, status: int = 200, payload=None, text: str = "", headers: dict | None = None):
        self.status_code = status
        self._payload = payload
        self.text = text if text else (json.dumps(payload) if payload is not None else "")
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("not JSON")
        return self._payload


class FakeSession:
    """Answers in order; records what was asked."""

    def __init__(self, *responses: FakeResponse, error: Exception | None = None):
        self.responses = list(responses)
        self.error = error
        self.calls: list[tuple[str, str]] = []

    async def post(self, url: str, json=None, headers=None):
        self.calls.append(("POST", url))
        if self.error:
            raise self.error
        return self.responses.pop(0)

    async def get(self, url: str, headers=None):
        self.calls.append(("GET", url))
        if self.error:
            raise self.error
        return self.responses.pop(0)


CHALLENGE_PAGE = ("<!DOCTYPE html><title>Just a moment...</title>"
                  "<div id='cf-chl-widget'>Enable JavaScript and cookies to continue</div>")


def run(coro):
    return asyncio.run(coro)


# --- parsing and judging -------------------------------------------------

def test_target_of_reads_host_tenant_and_site():
    target = proto.target_of("TD", TD)
    assert (target.host, target.tenant, target.site) == ("td.wd3.myworkdayjobs.com", "td", "TD_Bank_Careers")
    assert target.api == "https://td.wd3.myworkdayjobs.com/wday/cxs/td/TD_Bank_Careers"
    assert target.sitemap == "https://td.wd3.myworkdayjobs.com/TD_Bank_Careers/siteMap.xml"


def test_target_of_rejects_a_non_workday_url():
    with pytest.raises(FetchError):
        proto.target_of("Nope", "https://jobs.lever.co/acme")


def test_judge_sees_the_cloudflare_header():
    response = FakeResponse(429, headers={"CF-Mitigated": "challenge"})
    assert proto.judge(response) == (True, "cf-mitigated: challenge")


def test_judge_sees_a_challenge_page_without_the_header():
    challenged, note = proto.judge(FakeResponse(403, text=CHALLENGE_PAGE))
    assert challenged and "403" in note


def test_judge_does_not_call_a_plain_403_a_challenge():
    assert proto.judge(FakeResponse(403, text="forbidden")) == (False, "")


def test_judge_leaves_a_normal_answer_alone():
    assert proto.judge(FakeResponse(200, payload={"total": 1})) == (False, "")


# --- one board, one arm --------------------------------------------------

def test_probe_jobs_reads_the_recorded_sun_life_answer():
    response = FakeResponse(200, payload=SUNLIFE["response"])
    attempt = run(proto.probe_jobs(FakeSession(response), "curl:chrome", proto.target_of("Sun Life", TD)))

    assert attempt.ok and not attempt.challenged
    assert attempt.result == "ok"
    assert attempt.total == 6
    assert attempt.sample[:2] == ["Data Scientist", "Senior Data Scientist"]
    assert attempt.status == 200


def test_probe_jobs_sends_the_connectors_first_request():
    session = FakeSession(FakeResponse(200, payload=SUNLIFE["response"]))
    target = proto.target_of("Sun Life", "https://sunlife.wd3.myworkdayjobs.com/Experienced-Jobs")
    run(proto.probe_jobs(session, "httpx", target))
    assert session.calls == [("POST", f"{target.api}/jobs")]


def test_probe_jobs_reports_a_challenge():
    response = FakeResponse(429, headers={"cf-mitigated": "challenge"})
    attempt = run(proto.probe_jobs(FakeSession(response), "httpx", proto.target_of("TD", TD)))

    assert not attempt.ok
    assert attempt.challenged
    assert attempt.result == "blocked"
    assert attempt.total is None


def test_probe_jobs_reports_an_ordinary_failure():
    attempt = run(proto.probe_jobs(FakeSession(FakeResponse(500, text="boom")), "httpx", proto.target_of("TD", TD)))
    assert not attempt.ok and not attempt.challenged
    assert attempt.result == "failed"
    assert "HTTP 500" in attempt.note


def test_probe_jobs_reports_a_network_error():
    attempt = run(proto.probe_jobs(FakeSession(error=TimeoutError("timed out")),
                                  "httpx", proto.target_of("TD", TD)))
    assert not attempt.ok and not attempt.challenged
    assert "TimeoutError" in attempt.note


# --- sitemap arm ---------------------------------------------------------

SITEMAP = ('<?xml version="1.0"?><urlset>'
           '<url><loc>https://x/TD_Bank_Careers/job/Toronto/One_JR1</loc></url>'
           '<url><loc>https://x/TD_Bank_Careers/job/Ottawa/Two_JR2</loc></url>'
           '</urlset>')


def test_probe_sitemap_counts_job_urls():
    attempt = run(proto.probe_sitemap(FakeSession(FakeResponse(200, text=SITEMAP)), "curl:chrome",
                                      proto.target_of("TD", TD)))
    assert attempt.ok and attempt.kind == "sitemap"
    assert attempt.total == 2


def test_probe_sitemap_reports_a_challenge():
    response = FakeResponse(429, headers={"cf-mitigated": "challenge"})
    attempt = run(proto.probe_sitemap(FakeSession(response), "httpx", proto.target_of("TD", TD)))
    assert attempt.challenged and attempt.result == "blocked"


def test_probe_sitemap_reports_a_page_that_is_not_a_sitemap():
    attempt = run(proto.probe_sitemap(FakeSession(FakeResponse(200, text="<html>jobs</html>")),
                                      "httpx", proto.target_of("TD", TD)))
    assert not attempt.ok and "not a sitemap" in attempt.note


# --- the whole run, report and verdict ----------------------------------

def _fake_arm(name: str, *responses: FakeResponse):
    @asynccontextmanager
    async def open_session():
        yield FakeSession(*responses)
    return (name, open_session)


def test_run_asks_every_arm_then_the_sitemap():
    targets = [proto.target_of("TD", TD)]
    good = FakeResponse(200, payload=SUNLIFE["response"])
    arms = [_fake_arm("httpx", FakeResponse(429, headers={"cf-mitigated": "challenge"})),
            _fake_arm("curl:chrome", good)]
    attempts = run(proto.run(targets, arms, sitemap=False, delay=0))

    assert [(a.arm, a.result) for a in attempts] == [("httpx", "blocked"), ("curl:chrome", "ok")]


def test_verdict_says_which_arm_read_the_boards():
    attempts = [
        proto.Attempt("TD", "httpx", challenged=True),
        proto.Attempt("RBC", "httpx", challenged=True),
        proto.Attempt("TD", "curl:chrome", ok=True, total=10),
        proto.Attempt("RBC", "curl:chrome", ok=True, total=10),
        proto.Attempt("TD", "curl:chrome", kind="sitemap", ok=True, total=3),
    ]
    assert proto.verdict(attempts) == "httpx: read 0/2 boards, 2 challenged\ncurl:chrome: read 2/2 boards, 0 challenged"


def test_render_marks_the_sitemap_row():
    attempts = [proto.Attempt("TD", "curl:chrome", ok=True, total=2, kind="sitemap", note="sitemap with 2 job URLs")]
    text = proto.render(attempts)
    assert "[sitemap]" in text and "ok" in text


# --- picking boards ------------------------------------------------------

def test_boards_from_db_takes_enabled_workday_boards(tmp_path):
    db = tmp_path / "jobs.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE companies (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE boards (company_id INTEGER, system TEXT, slug_or_url TEXT, enabled INTEGER);
        INSERT INTO companies VALUES (1, 'TD'), (2, 'Shopify'), (3, 'RBC');
        INSERT INTO boards VALUES (1, 'workday', 'https://td.wd3.myworkdayjobs.com/TD_Bank_Careers', 1),
                                  (2, 'shopify', 'https://shopify.com/careers', 1),
                                  (3, 'workday', 'https://rbc.wd3.myworkdayjobs.com/RBCGLOBAL1', 0);
    """)
    conn.close()

    targets = proto.boards_from_db(db, limit=5)
    assert [t.company for t in targets] == ["TD"]
    assert proto.boards_from_db(db, limit=5, companies=["rbc"]) == []


def test_boards_from_db_explains_a_missing_database(tmp_path):
    with pytest.raises(SystemExit):
        proto.boards_from_db(tmp_path / "absent.db", limit=5)


# --- the extra stays optional -------------------------------------------

def test_importing_the_prototype_does_not_need_curl_cffi():
    """curl_cffi is an optional extra: a plain install must still import the module."""
    code = ("import sys; import jobradar.prototypes.workday_curl as p; "
            "assert 'curl_cffi' not in sys.modules, 'imported eagerly'; print('ok')")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=Path.cwd())
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "ok"


def test_main_says_how_to_install_curl_cffi_when_it_is_missing(monkeypatch, capsys):
    monkeypatch.setattr(proto, "curl_available", lambda: False)
    code = proto.main([f"TD={TD}", "--no-httpx"])
    assert code == 2
    assert "pip install" in capsys.readouterr().err
