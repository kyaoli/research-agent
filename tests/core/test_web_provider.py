import asyncio
import json
from time import monotonic

import httpx
import pytest

from research_core.web_provider import MAX_MARKDOWN_BYTES, DeepSeekWebProvider, WebError
from research_core.web_urls import public_url


@pytest.mark.parametrize("url", [
    "ftp://example.org/source", "https://name:pwd@example.org/", "http://localhost./",
    "http://100.64.0.1/", "http://node.tailnet.ts.net/", "http://10.1.2.3/",
    "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://[64:ff9b::a00:1]/",
    "http://127.000.000.001/", "http://2130706433/", "http://0x7f.0x1/",
    "http://example%2eorg/", "https://example.org\\source", "http://例子.org/",
])
def test_nonpublic_or_ambiguous_urls_are_rejected(url):
    with pytest.raises(ValueError):
        public_url(url)


def test_url_normalization_preserves_original_and_discards_fragment_for_fetch():
    original = "https://EXAMPLE.ORG.:443/path?q=one%20two#evidence"
    parsed = public_url(original)
    assert parsed.original == original
    assert parsed.canonical == "https://example.org/path?q=one%20two"
    assert public_url("https://[2606:4700:4700::1111]/source").hostname == "2606:4700:4700::1111"


def test_search_and_fetch_send_one_request_each_to_the_fixed_provider():
    requests = []

    def dispatch(request):
        assert request.url.host == "api.deepseek.com"
        assert request.headers["authorization"] == "Bearer test-token"
        body = json.loads(request.content)
        requests.append((request.url.path, body))
        if request.url.path.endswith("/search"):
            return httpx.Response(200, json={"results": [{
                "url": "https://example.org/article", "title": "Measurement", "snippet": "Candidate text",
                "content": "Unsolicited provider body", "date": "2026-03-01T00:00:00+08:00",
            }]})
        return httpx.Response(200, json={"title": "Page title", "content": "# Actual body\n\nObserved value 123."})

    async def check():
        provider = DeepSeekWebProvider("test-token", transport=httpx.MockTransport(dispatch))
        hits = await provider.search("measurement", 5)
        assert hits[0].published_at.isoformat() == "2026-02-28T16:00:00+00:00"
        assert hits[0].snippet == "Candidate text"
        page = await provider.fetch("https://EXAMPLE.org:443/article#anchor")
        assert page.markdown.endswith("Observed value 123.")

    asyncio.run(check())
    assert requests == [
        ("/v1/tools/search", {"query": "measurement", "count": 5, "need_content": False}),
        ("/v1/tools/fetch", {"url": "https://example.org/article"}),
    ]


@pytest.mark.parametrize(("status", "body", "code", "retryable"), [
    (429, {}, "RATE_LIMITED", True),
    (504, {}, "TIMEOUT", True),
    (404, {}, "NO_CONTENT", False),
    (403, {}, "FETCH_BLOCKED", False),
    (200, {"title": "Page", "content": " \n "}, "NO_CONTENT", False),
    (200, {"title": "Page", "content": "x" * (MAX_MARKDOWN_BYTES + 1)}, "RESPONSE_TOO_LARGE", False),
    (200, {"title": "Page", "content": []}, "INVALID_PROVIDER_RESPONSE", False),
])
def test_fetch_errors_use_bounded_codes_and_do_not_retry(status, body, code, retryable):
    attempts = []

    def respond(request):
        attempts.append(request)
        return httpx.Response(status, json=body)

    provider = DeepSeekWebProvider("test-token", transport=httpx.MockTransport(respond))
    with pytest.raises(WebError) as error:
        asyncio.run(provider.fetch("https://example.org/article"))
    assert (error.value.code, error.value.retryable, len(attempts)) == (code, retryable, 1)


def test_elapsed_deadline_and_invalid_target_start_no_remote_call():
    def unexpected(request):
        pytest.fail("remote request started")

    provider = DeepSeekWebProvider("test-token", transport=httpx.MockTransport(unexpected))
    with pytest.raises(WebError, match="超时"):
        asyncio.run(provider.search("weather", 1, deadline=monotonic() - 1))
    with pytest.raises(WebError) as error:
        asyncio.run(provider.fetch("http://127.0.0.1/"))
    assert error.value.code == "OUT_OF_SCOPE"


def test_in_flight_request_stops_at_deadline():
    attempts = []
    finished = []

    async def respond(request):
        attempts.append(request)
        try:
            await asyncio.Event().wait()
        finally:
            finished.append(True)

    provider = DeepSeekWebProvider("test-token", transport=httpx.MockTransport(respond), timeout=0.05)
    with pytest.raises(WebError) as error:
        asyncio.run(provider.fetch("https://example.org/article"))
    assert error.value.code == "TIMEOUT"
    assert len(attempts) == 1 and finished == [True]


def test_post_never_follows_provider_redirection():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(302, headers={"location": "https://example.org"})

    provider = DeepSeekWebProvider("test-token", transport=httpx.MockTransport(respond))
    with pytest.raises(WebError) as error:
        asyncio.run(provider.fetch("https://example.org"))
    assert error.value.status_code == 302
    assert len(requests) == 1
