"""Brave search contracts; all HTTP traffic is faked at urlopen."""

import argparse
import http.client
import json
import threading
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call

import pytest

from chunkhound.api.cli.commands import websearch as cli
from chunkhound.mcp_server import tools
from chunkhound.mcp_server.common import MCPError
from chunkhound.utils import websearch_core as core
from chunkhound.utils import websearch_expansion


@pytest.fixture(autouse=True)
def isolated_provider(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.delenv("CHUNKHOUND_WEBSEARCH_PROVIDER", raising=False)
    monkeypatch.delenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", raising=False)
    clock = SimpleNamespace(now=0.0)

    def sleep(delay: float) -> None:
        clock.now += delay

    clock.monotonic = lambda: clock.now
    clock.sleep = Mock(side_effect=sleep)

    class ClockEvent(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            assert timeout is not None
            if not self.is_set():
                clock.sleep(timeout)
            return self.is_set()

    monkeypatch.setattr(core, "threading", SimpleNamespace(Event=ClockEvent))
    monkeypatch.setattr(core, "time", clock)
    monkeypatch.setattr(core, "_brave_next_request_at", 0.0)
    return clock


class Response(BytesIO):
    def __init__(self, body: bytes) -> None:
        super().__init__(body)
        self.status = 200
        self.headers = Message()


def page(start: int, count: int, more: bool = True) -> Response:
    return Response(
        json.dumps(
            {
                "web": {
                    "results": [
                        {
                            "title": f"Title {i}",
                            "url": f"https://example.com/{i}",
                            "description": f"Snippet {i}",
                        }
                        for i in range(start, start + count)
                    ]
                },
                "query": {"more_results_available": more},
            }
        ).encode()
    )


@pytest.mark.asyncio
async def test_brave_request_parsing_and_limit(monkeypatch, isolated_provider):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_PROVIDER", "brave")
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "secret-test-key")
    calls = []

    def urlopen(request, timeout):
        url = urllib.parse.urlsplit(request.full_url)
        params = urllib.parse.parse_qs(url.query)
        assert url.scheme == "https"
        assert url.netloc == "api.search.brave.com"
        assert url.path == "/res/v1/web/search"
        assert params["q"] == ["C++ & Python"]
        assert params["count"] == ["20"]
        assert request.get_header("X-subscription-token") == "secret-test-key"
        assert "secret-test-key" not in request.full_url
        assert timeout == 30
        offset = int(params["offset"][0])
        calls.append(offset)
        return page(offset * 20, 20)

    monkeypatch.setattr(core.urllib.request, "urlopen", urlopen)
    rows = await core.search_multi(["C++ & Python"], 25)
    assert calls == [0, 1]
    assert len(rows) == 25
    assert rows[0] == ("Title 0", "https://example.com/0", "Snippet 0")
    assert rows[-1][0] == "Title 24"
    assert isolated_provider.sleep.call_args_list == [call(1.0)]


@pytest.mark.parametrize(
    "limit,more,expected_calls,expected_count",
    [
        (3, True, 1, 3),
        (30, False, 1, 20),
        (300, True, 10, 20),
    ],
)
def test_brave_pagination_bounds(
    monkeypatch, limit, more, expected_calls, expected_count
):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "test-key")
    calls = []

    def urlopen(request, **kwargs):
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)
        offset = int(params["offset"][0])
        assert params["count"] == [str(expected_count)]
        calls.append(offset)
        return page(offset * expected_count, expected_count, more)

    monkeypatch.setattr(core.urllib.request, "urlopen", urlopen)
    rows = core.search_brave("q", limit)
    assert calls == list(range(expected_calls))
    assert len(rows) == min(limit, expected_calls * expected_count)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", [None, ""])
async def test_default_provider_remains_duckduckgo(monkeypatch, provider):
    if provider is not None:
        monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_PROVIDER", provider)
    calls = []

    def urlopen(request, **kwargs):
        calls.append(request.full_url)
        response = BytesIO(b"<html>No results</html>")
        response.status = 200
        return response

    monkeypatch.setattr(core.urllib.request, "urlopen", urlopen)
    assert await core.search_multi(["q"], 5) == []
    assert calls == ["https://html.duckduckgo.com/html/"]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["duckduckgo", "brave"])
@pytest.mark.parametrize(
    "error", [TimeoutError, ConnectionResetError, http.client.IncompleteRead]
)
@pytest.mark.parametrize("empty", [False, True])
async def test_transport_failure_continues_to_next_query(
    monkeypatch, provider, error, empty
):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_PROVIDER", provider)
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "test-key")
    failure = error(b"partial") if error is http.client.IncompleteRead else error()
    if provider == "brave":
        response = page(0, 0 if empty else 1, False)
    else:
        response = Response(
            b""
            if empty
            else (
                b'<a class="result__a" href="https://example.com/0">Title</a>'
                b'<a class="result__snippet">Snippet</a>'
            )
        )
    broken = Response(b"")
    broken.read = Mock(side_effect=failure)
    urlopen = Mock(side_effect=[broken, response])
    monkeypatch.setattr(core.urllib.request, "urlopen", urlopen)
    failures = Mock()
    if empty:
        with pytest.raises(core.WebSearchError, match="connection failed"):
            await core.search_multi(["bad", "next"], 5, failure_callback=failures)
    else:
        rows = await core.search_multi(["bad", "next"], 5, failure_callback=failures)
        assert [row[1] for row in rows] == ["https://example.com/0"]
    assert urlopen.call_count == 2
    assert failures.call_count == 1
    assert failures.call_args.args[0] == "bad"


@pytest.mark.parametrize(
    "body, message",
    [
        (b"not JSON", "invalid JSON"),
        (None, "maximum page size"),
    ],
)
def test_brave_response_errors_are_distinct(monkeypatch, body, message):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "test-key")
    response = Response(body if body is not None else b"x" * (core._MAX_PAGE_BYTES + 1))
    monkeypatch.setattr(core.urllib.request, "urlopen", lambda *a, **kw: response)
    with pytest.raises(core.WebSearchError, match=message):
        core.search_brave("q")


@pytest.mark.asyncio
async def test_unknown_provider_is_explicit(monkeypatch):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_PROVIDER", "unsupported")
    with pytest.raises(
        core.WebSearchConfigError, match="CHUNKHOUND_WEBSEARCH_PROVIDER"
    ):
        await core.search_multi(["q"], 5)


@pytest.mark.asyncio
async def test_brave_query_failure_keeps_successful_results(monkeypatch):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_PROVIDER", "brave")
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "test-key")
    responses = [
        page(0, 1, False),
        urllib.error.HTTPError("", 503, "unavailable", Message(), BytesIO()),
        page(1, 1, False),
    ]
    monkeypatch.setattr(core.urllib.request, "urlopen", Mock(side_effect=responses))
    failures = Mock()

    rows = await core.search_multi(
        ["first", "fails", "last"], 5, failure_callback=failures
    )

    assert [url for _, url, _ in rows] == [
        "https://example.com/0",
        "https://example.com/1",
    ]
    query, error = failures.call_args.args
    assert query == "fails"
    assert isinstance(error, core.WebSearchError)
    assert "HTTP 503" in str(error)
    assert failures.call_count == 1


@pytest.mark.asyncio
async def test_brave_all_queries_failing_reraises_first_error(monkeypatch):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_PROVIDER", "brave")
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "test-key")
    responses = [
        urllib.error.HTTPError("", status, "failure", Message(), BytesIO())
        for status in (503, 422)
    ]
    monkeypatch.setattr(core.urllib.request, "urlopen", Mock(side_effect=responses))
    failures = Mock()

    with pytest.raises(core.WebSearchError, match="HTTP 503") as error:
        await core.search_multi(["first", "second"], 5, failure_callback=failures)

    assert [item.args[0] for item in failures.call_args_list] == ["first", "second"]
    assert error.value is failures.call_args_list[0].args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [None, 401, 403])
async def test_brave_credentials_fail_immediately(monkeypatch, status):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_PROVIDER", "brave")
    if status is not None:
        monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "test-key")
    urlopen = Mock(
        side_effect=urllib.error.HTTPError("", status, "auth", Message(), BytesIO())
        if status is not None
        else AssertionError("missing credentials must not reach HTTP")
    )
    monkeypatch.setattr(core.urllib.request, "urlopen", urlopen)
    failures = Mock()

    with pytest.raises(
        core.WebSearchConfigError, match="CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY"
    ):
        await core.search_multi(["first", "second"], 5, failure_callback=failures)

    failures.assert_not_called()
    assert urlopen.call_count == (0 if status is None else 1)


def test_brave_skips_malformed_rows_and_keeps_valid_results(monkeypatch):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "test-key")
    body = {
        "web": {
            "results": [
                {"title": "No URL"},
                {"url": "https://["},
                {"url": "https://example.com/untitled"},
                {
                    "url": "https://example.com/highlighted",
                    "title": "<strong>R&amp;D</strong> &lt;3",
                    "description": "<em>Search</em> &amp; learn",
                },
            ]
        }
    }
    monkeypatch.setattr(
        core.urllib.request,
        "urlopen",
        Mock(side_effect=[page(0, 1), Response(json.dumps(body).encode())]),
    )

    assert core.search_brave("q", 5) == [
        ("Title 0", "https://example.com/0", "Snippet 0"),
        ("", "https://example.com/untitled", ""),
        ("R&D <3", "https://example.com/highlighted", "Search & learn"),
    ]


def test_cancelled_brave_search_makes_no_request(monkeypatch):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "test-key")
    cancel = threading.Event()
    cancel.set()
    monkeypatch.setattr(
        core.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("HTTP")
    )
    assert core.search_brave("q", cancel_event=cancel) == []


def test_brave_cancellation_interrupts_pacing(monkeypatch, isolated_provider):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "test-key")
    urlopen = Mock(return_value=page(0, 1))
    monkeypatch.setattr(core.urllib.request, "urlopen", urlopen)
    cancel = threading.Event()
    wait = cancel.wait

    def cancel_while_waiting(timeout):
        cancel.set()
        return wait(timeout)

    monkeypatch.setattr(cancel, "wait", cancel_while_waiting)

    assert core.search_brave("q", 5, cancel_event=cancel) == [
        ("Title 0", "https://example.com/0", "Snippet 0")
    ]
    assert urlopen.call_count == 1
    isolated_provider.sleep.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["cli", "mcp"])
@pytest.mark.parametrize(
    "status,message",
    [
        (None, "requires CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY"),
        (401, "authentication failed"),
        (403, "authentication failed"),
        (422, "authentication failed"),
        (429, "rate limit or quota exceeded"),
    ],
)
async def test_brave_failures_are_explicit_on_both_surfaces(
    monkeypatch, capsys, surface, status, message
):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_PROVIDER", "brave")
    if status is not None:
        monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "secret-test-key")

    def urlopen(request, **kwargs):
        if status is None:
            pytest.fail("Missing key must fail before HTTP")
        body = BytesIO(
            json.dumps(
                {
                    "error": {
                        "code": "SUBSCRIPTION_TOKEN_INVALID",
                        "detail": "secret-test-key",
                    }
                }
            ).encode()
        )
        raise urllib.error.HTTPError(
            request.full_url, status, "secret-test-key", {}, body
        )

    monkeypatch.setattr(core.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(
        websearch_expansion, "expand_web_queries", AsyncMock(return_value=["q"])
    )
    if surface == "mcp":
        with pytest.raises(MCPError, match=message) as error:
            await tools.websearch_impl(
                embedding_manager=MagicMock(),
                llm_manager=MagicMock(),
                config=MagicMock(),
                query="q",
            )
        output = str(error.value)
    else:
        monkeypatch.setattr(cli, "setup_embedding_manager", lambda *_: MagicMock())
        monkeypatch.setattr(cli, "setup_llm_manager", lambda *_: MagicMock())
        args = argparse.Namespace(
            query="q", limit=30, verbose=False, previous_query=None
        )
        with pytest.raises(SystemExit) as error:
            await cli.websearch_command(args, MagicMock())
        assert error.value.code == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        output = captured.err
    assert message in output
    assert "secret-test-key" not in output
    assert "No results found" not in output


@pytest.mark.parametrize(
    "reset,delay",
    [("2, 1419704", 2.0), ("86400, 1419704", 3.0), (None, 1.0), ("bad", 1.0)],
)
def test_brave_pacing_is_shared_across_queries(
    monkeypatch: pytest.MonkeyPatch,
    isolated_provider: SimpleNamespace,
    reset: str | None,
    delay: float,
) -> None:
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "test-key")
    arrivals: list[float] = []

    def urlopen(request: object, **kwargs: object) -> Response:
        arrivals.append(isolated_provider.now)
        response = page(0, 1, False)
        if reset is not None:
            response.headers["X-RateLimit-Reset"] = reset
        return response

    monkeypatch.setattr(core.urllib.request, "urlopen", urlopen)
    core.search_brave("first", 1)
    core.search_brave("second", 1)
    assert arrivals == [0.0, delay]
    assert isolated_provider.sleep.call_args_list == [call(delay)]


@pytest.mark.parametrize("reset,delay", [("3, 1419704", 3.0), (None, 1.0)])
@pytest.mark.parametrize("recover", [True, False])
def test_brave_retries_429_once_after_reset(
    monkeypatch: pytest.MonkeyPatch,
    isolated_provider: SimpleNamespace,
    reset: str | None,
    delay: float,
    recover: bool,
) -> None:
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "test-key")
    arrivals: list[float] = []

    def urlopen(request: object, **kwargs: object) -> Response:
        arrivals.append(isolated_provider.now)
        if recover and len(arrivals) == 2:
            return page(0, 1, False)
        headers = Message()
        if reset is not None:
            headers["X-RateLimit-Reset"] = reset
        raise urllib.error.HTTPError(
            "https://api.search.brave.com", 429, "limited", headers, BytesIO()
        )

    monkeypatch.setattr(core.urllib.request, "urlopen", urlopen)
    if recover:
        assert len(core.search_brave("q", 1)) == 1
    else:
        with pytest.raises(core.WebSearchError, match="HTTP 429"):
            core.search_brave("q", 1)
    assert arrivals == [0.0, delay]
    assert isolated_provider.sleep.call_args_list == [call(delay)]


def test_brave_requests_are_serialized_across_threads(
    monkeypatch: pytest.MonkeyPatch,
    isolated_provider: SimpleNamespace,
) -> None:
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "test-key")
    first_started = threading.Event()
    second_started = threading.Event()
    release_first = threading.Event()
    arrivals: list[float] = []

    def urlopen(request: object, **kwargs: object) -> Response:
        arrivals.append(isolated_provider.now)
        if len(arrivals) == 1:
            first_started.set()
            assert release_first.wait(2)
        else:
            second_started.set()
        return page(0, 1, False)

    monkeypatch.setattr(core.urllib.request, "urlopen", urlopen)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(core.search_brave, "first", 1)
        try:
            assert first_started.wait(2)
            second = pool.submit(core.search_brave, "second", 1)
            assert not second_started.wait(0.05)
        finally:
            release_first.set()
        assert len(first.result(timeout=2)) == 1
        assert len(second.result(timeout=2)) == 1
    assert arrivals == [0.0, 1.0]
    assert isolated_provider.sleep.call_args_list == [call(1.0)]
