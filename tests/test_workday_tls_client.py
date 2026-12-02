"""Workday through curl_cffi (`[workday] impersonate`), offline.

The curl client is injected as a fake with httpx-shaped answers, so these
tests check the client's plumbing — which sites use which stack, and that a
challenge is still respected — without a network or a real handshake.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
from curl_cffi.requests.exceptions import DNSError
from curl_cffi.requests.exceptions import Timeout as CurlTimeout

from conftest import FakeSources
from jobradar.http import CurlClient, FetchError, HttpClient

WD_A = "https://acme.wd3.myworkdayjobs.com/wday/cxs/acme/Careers/jobs"
WD_B = "https://bank.wd5.myworkdayjobs.com/wday/cxs/bank/External/jobs"
LEVER = "https://api.lever.co/v0/postings/acme"


class FakeCurl:
    """A stand-in for CurlClient: answers in order, records calls."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list[tuple[str, str, bool, dict]] = []
        self.closed = False

    async def request(self, method: str, url: str, follow_redirects: bool = False, **kwargs):
        self.calls.append((method, url, follow_redirects, kwargs))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, BaseException):
            raise reply
        return reply

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
def impersonating(settings):
    settings.workday.impersonate = "chrome"
    return settings


def run(settings, sources, curl, call):
    async def go():
        async with HttpClient(settings, transport=sources.transport(), curl=curl) as client:
            return await call(client)
    return asyncio.run(go())


def test_workday_asks_the_curl_client(impersonating):
    sources = FakeSources()
    curl = FakeCurl(httpx.Response(200, json={"total": 3}))
    assert run(impersonating, sources, curl, lambda c: c.post_json(WD_A, {})) == {"total": 3}
    assert [call[1] for call in curl.calls] == [WD_A]
    assert sources.requests == []  # httpx was never asked


def test_every_other_source_keeps_httpx(impersonating):
    sources = FakeSources({("GET", LEVER): {"ok": True}})
    curl = FakeCurl(httpx.Response(500))
    assert run(impersonating, sources, curl, lambda c: c.get_json(LEVER)) == {"ok": True}
    assert curl.calls == []
    assert [str(r.url) for r in sources.requests] == [LEVER]


def test_a_workday_sitemap_on_the_careers_page_also_uses_curl(impersonating):
    """The site map sits on the same host, so it is the same handshake."""
    sources = FakeSources()
    url = "https://acme.wd3.myworkdayjobs.com/Careers/siteMap.xml"
    curl = FakeCurl(httpx.Response(200, text="<urlset/>"))
    assert run(impersonating, sources, curl, lambda c: c.get_text(url)) == "<urlset/>"
    assert [call[1] for call in curl.calls] == [url]


def test_the_curl_client_is_closed_with_the_scan(impersonating):
    curl = FakeCurl(httpx.Response(200, json={"total": 0}))
    run(impersonating, FakeSources(), curl, lambda c: c.post_json(WD_A, {}))
    assert curl.closed


def test_a_challenge_through_curl_is_still_respected(impersonating):
    challenge = httpx.Response(429, headers={"cf-mitigated": "challenge"})
    curl = FakeCurl(challenge, httpx.Response(200, json={"total": 0}))

    async def go():
        async with HttpClient(impersonating, transport=FakeSources().transport(), curl=curl) as client:
            with pytest.raises(FetchError, match="bot protection"):
                await client.post_json(WD_A, {})
            with pytest.raises(FetchError, match="bot protection"):
                await client.post_json(WD_B, {})  # the rest of Workday: not asked

    asyncio.run(go())
    assert [call[1] for call in curl.calls] == [WD_A]  # one attempt, no retry


def test_a_curl_timeout_is_a_fetch_error_after_two_tries(impersonating):
    sources = FakeSources()
    curl = FakeCurl(CurlTimeout("handshake timed out"))
    with pytest.raises(FetchError, match="timed out"):
        run(impersonating, sources, curl, lambda c: c.post_json(WD_A, {}))
    assert len(curl.calls) == 2


def test_a_curl_network_error_is_a_fetch_error(impersonating):
    sources = FakeSources()
    curl = FakeCurl(DNSError("no such host"))
    with pytest.raises(FetchError, match="network error"):
        run(impersonating, sources, curl, lambda c: c.post_json(WD_A, {}))
    assert len(curl.calls) == 2


def test_redirects_are_followed_only_when_asked(impersonating):
    """httpx's `follow_redirects` reaches curl as `allow_redirects`."""
    curl = FakeCurl(httpx.Response(200, text="<html/>"), httpx.Response(200, json={"total": 0}))

    async def go():
        async with HttpClient(impersonating, transport=FakeSources().transport(), curl=curl) as client:
            await client.get_text(WD_A)
            await client.get_json(WD_A)

    asyncio.run(go())
    assert [call[2] for call in curl.calls] == [True, False]


def test_our_user_agent_is_sent_through_curl(settings):
    """The impersonation is the handshake; the name on the request stays ours."""
    settings.contact = "me@example.com"
    client = CurlClient("chrome", {"User-Agent": settings.user_agent}, 5)
    try:
        assert client._session.headers["user-agent"] == settings.user_agent
    finally:
        asyncio.run(client.aclose())


def test_no_curl_client_without_an_impersonation(settings):
    client = HttpClient(settings)
    assert client._curl is None
    asyncio.run(client.__aexit__())


def test_a_transport_keeps_the_tests_on_httpx(impersonating):
    """Recorded answers (httpx.MockTransport) must keep working with the flag on."""
    client = HttpClient(impersonating, transport=FakeSources().transport())
    assert client._curl is None
    asyncio.run(client.__aexit__())
