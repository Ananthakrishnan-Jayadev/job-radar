"""[workday] enabled = false: scans skip Workday boards entirely, and they leave the failing list."""

from jobradar import db, queries, scan
from jobradar.connectors import CONNECTORS, FetchResult
from jobradar.http import FetchError


def _boards(conn):
    wd = db.upsert_board(conn, db.upsert_company(conn, "Bank", canadian=True), "workday",
                         "https://bank.wd3.myworkdayjobs.com/Careers")
    gh = db.upsert_board(conn, db.upsert_company(conn, "Startup", canadian=True), "greenhouse", "startup")
    return wd, gh


def _fake(monkeypatch, asked):
    async def blocked(board, client, ctx):
        asked.append(board.system)
        raise FetchError("blocked by Workday's bot protection")

    async def fine(board, client, ctx):
        asked.append(board.system)
        return FetchResult(jobs=[], total=0)

    monkeypatch.setitem(CONNECTORS, "workday", blocked)
    monkeypatch.setitem(CONNECTORS, "greenhouse", fine)


def test_paused_workday_is_not_scanned_and_not_failing(conn, settings, monkeypatch):
    wd, gh = _boards(conn)
    asked = []
    _fake(monkeypatch, asked)
    for _ in range(3):  # Workday fails three scans in a row
        scan.run_scan(conn, settings)
    assert [b["id"] for b in queries.failing_boards(conn)] == [wd]

    settings.workday.enabled = False
    asked.clear()
    summary = scan.run_scan(conn, settings)
    assert asked == ["greenhouse"]  # not a single Workday request
    assert [o.board.id for o in summary.outcomes] == [gh]
    assert queries.failing_boards(conn, paused=scan.paused_systems(settings)) == []
    assert scan.paused_systems(settings) == {"workday"}


def test_failing_endpoint_says_what_is_paused(settings, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from jobradar.web import app as web_app
    db_path = tmp_path / "web.db"
    db.connect(db_path).close()
    settings.workday.enabled = False
    body = TestClient(web_app.create_app(settings, db_path)).get("/api/boards/failing").json()
    assert body["paused"] == ["workday"] and body["boards"] == []
