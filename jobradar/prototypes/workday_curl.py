"""Prototype, not part of a scan: can a Chrome TLS fingerprint read Workday boards?

The scanner (``jobradar/http.py``) refuses bot-protection challenges on purpose,
so ~48 Workday boards are paused (``docs/workday-block.md``). This module is a
separate, hand-run experiment: it asks a few Workday boards the same question
the connector asks, several ways, and prints what comes back.

The arms:

- ``httpx`` — what a scan sends today: our honest user agent, Python's TLS.
- ``curl:<impersonate>`` — curl_cffi with Chrome's TLS/HTTP-2 fingerprint and
  Chrome's own headers.
- ``curl:<impersonate>:honest`` — the same fingerprint but *our* user agent, to
  tell whether a pass (if any) comes from the TLS handshake or the headers.

If only the curl arms read jobs, the block is about the client and the
``curl:chrome`` arm is the candidate for integration. If all arms are
challenged, the block follows something else (IP, account) and the honest
workarounds in the doc are the way forward.

Nothing here is imported by a scan or by ``jobradar serve``. Delete this
package and the ``prototype`` extra in ``pyproject.toml`` and nothing else
changes.

Run (the human installs the extra once):

    .venv/bin/pip install -e ".[prototype]"
    .venv/bin/python -m jobradar.prototypes.workday_curl --from-db --limit 5
    .venv/bin/python -m jobradar.prototypes.workday_curl --sitemap \\
        "TD=https://td.wd3.myworkdayjobs.com/TD_Bank_Careers" \\
        "Sun Life=https://sunlife.wd3.myworkdayjobs.com/Experienced-Jobs"

Not a scan: no retries, no paging, no job details, and a pause between boards.
"""

from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncContextManager, Callable, Iterable
from urllib.parse import urlsplit

from ..config import Settings, load_settings
from ..connectors.workday import parse_site
from ..http import FetchError

# What a Cloudflare challenge page says in its body.
_CHALLENGE_TEXT = ("just a moment", "cf-chl", "enable javascript and cookies", "attention required")
PAGE = 20


@dataclass(frozen=True)
class Target:
    """One company's Workday board."""

    company: str
    slug: str
    host: str
    tenant: str
    site: str

    @property
    def api(self) -> str:
        return f"https://{self.host}/wday/cxs/{self.tenant}/{self.site}"

    @property
    def sitemap(self) -> str:
        return f"https://{self.host}/{self.site}/siteMap.xml"


def target_of(company: str, slug: str) -> Target:
    host, tenant, site = parse_site(slug)
    return Target(company=company, slug=slug, host=host, tenant=tenant, site=site)


@dataclass
class Attempt:
    """What one arm got from one board, and what we make of it."""

    company: str
    arm: str
    kind: str = "jobs"  # "jobs" or "sitemap"
    status: int | None = None
    ok: bool = False
    challenged: bool = False
    total: int | None = None
    sample: list[str] = field(default_factory=list)
    note: str = ""
    seconds: float = 0.0

    @property
    def result(self) -> str:
        if self.ok:
            return "ok"
        return "blocked" if self.challenged else "failed"


def judge(response: Any) -> tuple[bool, str]:
    """(is this a bot-protection challenge?, why) for an HTTP response."""
    headers = {str(k).lower(): str(v) for k, v in (response.headers or {}).items()}
    if headers.get("cf-mitigated", "").lower() == "challenge":
        return True, "cf-mitigated: challenge"
    status = getattr(response, "status_code", None)
    body = (getattr(response, "text", "") or "").lower()
    if status in (403, 429, 503) and any(text in body for text in _CHALLENGE_TEXT):
        return True, f"HTTP {status} with a Cloudflare challenge page"
    if status == 429:
        return False, "HTTP 429 (rate limited, no challenge marker)"
    return False, ""


def _json(response: Any) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


async def probe_jobs(session: Any, arm: str, target: Target) -> Attempt:
    """The connector's first request: the board's Canada-less job list."""
    body = {"appliedFacets": {}, "limit": PAGE, "offset": 0, "searchText": ""}
    attempt = Attempt(company=target.company, arm=arm)
    started = time.perf_counter()
    try:
        response = await session.post(f"{target.api}/jobs", json=body,
                                      headers={"Accept": "application/json"})
    except Exception as exc:  # a network error is a result here, not a crash
        attempt.note = f"{type(exc).__name__}: {exc}"
        return attempt
    finally:
        attempt.seconds = time.perf_counter() - started

    attempt.status = getattr(response, "status_code", None)
    attempt.challenged, note = judge(response)
    data = _json(response) if not attempt.challenged else None
    if attempt.challenged:
        attempt.note = note
        return attempt
    if isinstance(data, dict) and isinstance(data.get("total"), int):
        attempt.ok = True
        attempt.total = data["total"]
        attempt.sample = [p.get("title") or "" for p in (data.get("jobPostings") or [])[:3]]
        return attempt
    attempt.note = note or f"HTTP {attempt.status}: not a job list"
    return attempt


async def probe_sitemap(session: Any, arm: str, target: Target) -> Attempt:
    """Section 1, item 4 of the doc: Workday's public career-site sitemap."""
    attempt = Attempt(company=target.company, arm=arm, kind="sitemap")
    started = time.perf_counter()
    try:
        response = await session.get(target.sitemap, headers={"Accept": "application/xml"})
    except Exception as exc:
        attempt.note = f"{type(exc).__name__}: {exc}"
        return attempt
    finally:
        attempt.seconds = time.perf_counter() - started

    attempt.status = getattr(response, "status_code", None)
    attempt.challenged, note = judge(response)
    body = getattr(response, "text", "") or ""
    if attempt.challenged:
        attempt.note = note
    elif attempt.status == 200 and ("<urlset" in body or "<sitemapindex" in body):
        attempt.ok = True
        attempt.total = body.count("/job/")
        attempt.note = f"sitemap with {attempt.total} job URLs"
    else:
        attempt.note = note or f"HTTP {attempt.status}: not a sitemap"
    return attempt


class _CurlSession:
    """curl_cffi's session, closed the async way, imported only when used."""

    def __init__(self, impersonate: str, timeout: float, proxy: str | None,
                 headers: dict | None = None):
        from curl_cffi.requests import AsyncSession  # optional extra

        self._inner = AsyncSession(
            impersonate=impersonate,
            timeout=timeout,
            proxies={"http": proxy, "https": proxy} if proxy else None,
            headers=headers,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def __aenter__(self) -> _CurlSession:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self._inner.close()


def curl_available() -> bool:
    try:
        import curl_cffi  # noqa: F401
    except ImportError:
        return False
    return True


Arm = tuple[str, Callable[[], AsyncContextManager[Any]]]


def arms(settings: Settings, impersonations: Iterable[str], honest: bool,
         proxy: str | None, with_httpx: bool) -> list[Arm]:
    """The arms to run: names and session factories, in request order."""
    import httpx

    built: list[Arm] = []
    if with_httpx:
        def open_httpx() -> AsyncContextManager[Any]:
            return httpx.AsyncClient(headers={"User-Agent": settings.user_agent,
                                              "Accept": "application/json"},
                                     timeout=settings.http.timeout_seconds,
                                     follow_redirects=False)
        built.append(("httpx", open_httpx))

    if not curl_available():
        return built
    for impersonate in impersonations:
        built.append((f"curl:{impersonate}",
                      lambda imp=impersonate: _CurlSession(imp, settings.http.timeout_seconds, proxy)))
    if honest and impersonations:
        # Same TLS, our name on it: which half does the checking?
        first = list(impersonations)[0]
        built.append((f"curl:{first}:honest",
                      lambda: _curl_with_ua(first, settings, proxy)))
    return built


def _curl_with_ua(impersonate: str, settings: Settings, proxy: str | None) -> AsyncContextManager[Any]:
    return _CurlSession(impersonate, settings.http.timeout_seconds, proxy,
                        headers={"User-Agent": settings.user_agent})


async def run(targets: list[Target], built: list[Arm], sitemap: bool,
              delay: float) -> list[Attempt]:
    """Every target through every arm, one request at a time, pausing between boards."""
    results: list[Attempt] = []
    for index, target in enumerate(targets):
        if index:
            await asyncio.sleep(delay)
        for name, open_session in built:
            async with open_session() as session:
                results.append(await probe_jobs(session, name, target))
                if sitemap:
                    await asyncio.sleep(min(delay, 2.0))
                    results.append(await probe_sitemap(session, name, target))
    return results


def verdict(attempts: list[Attempt]) -> str:
    """One line per arm: how many boards it read, out of how many tried."""
    jobs = [a for a in attempts if a.kind == "jobs"]
    boards = {a.company for a in jobs}
    lines = []
    for arm in dict.fromkeys(a.arm for a in jobs):
        rows = [a for a in jobs if a.arm == arm]
        read = sum(1 for a in rows if a.ok)
        blocked = sum(1 for a in rows if a.challenged)
        lines.append(f"{arm}: read {read}/{len(boards)} boards, {blocked} challenged")
    return "\n".join(lines)


def render(attempts: list[Attempt]) -> str:
    head = f"{'company':<24} {'arm':<26} {'result':<8} {'jobs':>5}  detail"
    rows = [head, "-" * 100]
    for a in attempts:
        jobs = "-" if a.total is None else str(a.total)
        detail = a.note or ", ".join(t for t in a.sample if t)
        if a.kind == "sitemap":
            detail = f"[sitemap] {detail}"
        rows.append(f"{a.company[:24]:<24} {a.arm[:26]:<26} {a.result:<8} {jobs:>5}  {detail[:80]}")
    return "\n".join(rows)


def boards_from_db(path: Path, limit: int, companies: Iterable[str] = ()) -> list[Target]:
    """Enabled Workday boards from the database, in name order."""
    if not path.is_file():
        raise SystemExit(f"no database at {path}; pass boards instead: \"Name=https://...\"")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT c.name, b.slug_or_url FROM boards b JOIN companies c ON c.id = b.company_id"
            " WHERE b.system = 'workday' AND b.enabled = 1 ORDER BY c.name"
        ).fetchall()
    finally:
        conn.close()
    wanted = [w.lower() for w in companies]
    targets = []
    for company, slug in rows:
        if wanted and not any(w in company.lower() for w in wanted):
            continue
        try:
            targets.append(target_of(company, slug))
        except FetchError:
            continue
    return targets[:limit]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m jobradar.prototypes.workday_curl",
        description="Ask a few Workday boards whether a Chrome TLS fingerprint gets past the block.",
    )
    parser.add_argument("boards", nargs="*", metavar="NAME=URL",
                        help="a company and its Workday careers URL, e.g. TD=https://td.wd3.myworkdayjobs.com/TD_Bank_Careers")
    parser.add_argument("--from-db", action="store_true", help="use enabled Workday boards from the database")
    parser.add_argument("--db", type=Path, default=None, help="database path (default: from config.toml)")
    parser.add_argument("--limit", type=int, default=5, help="boards to take with --from-db (default 5)")
    parser.add_argument("--company", action="append", default=[], metavar="TEXT",
                        help="with --from-db, only companies whose name contains TEXT (repeatable)")
    parser.add_argument("--curl", default="chrome", metavar="IMPRESSION",
                        help="curl_cffi impersonations, comma-separated (default chrome; try safari,firefox)")
    parser.add_argument("--no-httpx", action="store_true", help="skip the baseline arm")
    parser.add_argument("--honest", action="store_true",
                        help="add an arm with Chrome's TLS but our user agent")
    parser.add_argument("--sitemap", action="store_true", help="also ask for /siteMap.xml")
    parser.add_argument("--proxy", default=None, help="send curl arms through this proxy")
    parser.add_argument("--delay", type=float, default=None,
                        help="seconds between boards (default: workday.min_interval_seconds)")
    args = parser.parse_args(argv)

    settings = load_settings()
    targets: list[Target] = []
    for spec in args.boards:
        name, _, url = spec.partition("=")
        if not url:
            parser.error(f"expected NAME=URL, got {spec!r}")
        targets.append(target_of(name, url))
    if args.from_db or not targets:
        targets += boards_from_db(args.db or settings.database, args.limit, args.company)
    if not targets:
        parser.error("no Workday boards to try: pass NAME=URL or --from-db")

    impersonations = [i.strip() for i in args.curl.split(",") if i.strip()]
    built = arms(settings, impersonations, args.honest, args.proxy, not args.no_httpx)
    if not built:
        print("the prototype extra is not installed: .venv/bin/pip install -e \".[prototype]\"",
              file=sys.stderr)
        return 2

    delay = settings.workday.min_interval_seconds if args.delay is None else args.delay
    print(f"{len(targets)} boards x {len(built)} arms, {delay:g}s apart "
          f"({len(targets) * len(built) * (2 if args.sitemap else 1)} requests)\n")
    attempts = asyncio.run(run(targets, built, args.sitemap, delay))
    print(render(attempts))
    print("\n" + verdict(attempts))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
