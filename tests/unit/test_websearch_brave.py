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
from curl_cffi import requests as curl_requests
from curl_cffi.requests.exceptions import RequestException
from pydantic import ValidationError

from chunkhound.api.cli.commands import websearch as cli
from chunkhound.core.config.websearch_config import WebSearchConfig
from chunkhound.mcp_server import tools
from chunkhound.mcp_server.common import MCPError
from chunkhound.utils import websearch_backends as backends
from chunkhound.utils import websearch_brave as brave
from chunkhound.utils import websearch_core as core
from chunkhound.utils import websearch_expansion


@pytest.fixture(autouse=True)
def isolated_provider(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.delenv("CHUNKHOUND_WEBSEARCH_PROVIDER", raising=False)
    monkeypatch.delenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", raising=False)
    monkeypatch.delenv("CHUNKHOUND_WEBSEARCH_BACKENDS", raising=False)
    monkeypatch.setattr(backends, "_REGISTRY", backends.EngineRegistry())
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

    monkeypatch.setattr(backends, "threading", SimpleNamespace(Event=ClockEvent))
    monkeypatch.setattr(brave, "time", clock)
    monkeypatch.setattr(brave, "_brave_next_request_at", 0.0)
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


@pytest.fixture
def no_html_engines(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Brave search must not reach DuckDuckGo or Bing")

    monkeypatch.setattr(core, "_http_request", unexpected)
    monkeypatch.setattr(backends, "_http_request", unexpected)
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BACKENDS", "duckduckgo,bing")


@pytest.mark.asyncio
async def test_brave_request_parsing_and_limit(
    monkeypatch, isolated_provider, no_html_engines
):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_PROVIDER", "  BrAvE  ")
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

    monkeypatch.setattr(brave.urllib.request, "urlopen", urlopen)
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

    monkeypatch.setattr(brave.urllib.request, "urlopen", urlopen)
    rows = brave.search_brave("q", limit)
    assert calls == list(range(expected_calls))
    assert len(rows) == min(limit, expected_calls * expected_count)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", [None, "", "  DuckDuckGo  "])
async def test_duckduckgo_first_by_default_and_only_when_pinned(monkeypatch, provider):
    if provider is not None:
        monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_PROVIDER", provider)
    ddg = Mock(return_value=(200, b'<div class="no-results__message">No results</div>'))
    bing = Mock(return_value=(200, b'<ol id="b_results"><li class="b_no"></li></ol>'))
    monkeypatch.setattr(core, "_http_request", ddg)
    monkeypatch.setattr(backends, "_http_request", bing)

    assert await core.search_multi(["q"], 5) == []
    assert ddg.call_args.args[1] == "https://html.duckduckgo.com/html/"
    assert bing.call_count == (1 if not provider else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,failure",
    [
        ("duckduckgo", RequestException("connection failed")),
        ("brave", TimeoutError()),
        ("brave", ConnectionResetError()),
        ("brave", http.client.IncompleteRead(b"partial")),
        ("brave", urllib.error.URLError("secret provider detail")),
    ],
)
@pytest.mark.parametrize("empty", [False, True])
async def test_transport_failure_continues_to_next_query(
    monkeypatch, provider, failure, empty
):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_PROVIDER", provider)
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "test-key")
    if provider == "brave":
        broken = Response(b"")
        broken.read = Mock(side_effect=failure)
        request = Mock(side_effect=[broken, page(0, 0 if empty else 1, False)])
        monkeypatch.setattr(brave.urllib.request, "urlopen", request)
    else:
        body = (
            b'<div class="no-results__message">No results</div>'
            if empty
            else (
                b'<a class="result__a" href="https://example.com/0">Title</a>'
                b'<a class="result__snippet">Snippet</a>'
            )
        )
        response = Mock(status_code=200)
        response.iter_content.return_value = iter([body])
        request = Mock(side_effect=[failure, response])
        monkeypatch.setattr(curl_requests, "post", request)
    failures = Mock()
    if empty:
        with pytest.raises(
            backends.AllEnginesUnavailableError, match="connection failed"
        ):
            await core.search_multi(["bad", "next"], 5, failure_callback=failures)
    else:
        rows = await core.search_multi(["bad", "next"], 5, failure_callback=failures)
        assert [row[1] for row in rows] == ["https://example.com/0"]
    assert request.call_count == 2
    is_urlerror = isinstance(failure, urllib.error.URLError | RequestException)
    if empty and not is_urlerror:
        failures.assert_not_called()
    else:
        failures.assert_called_once()
        query, error = failures.call_args.args
        assert query == "bad"
        assert isinstance(error, urllib.error.URLError if is_urlerror else RuntimeError)
        assert "secret provider detail" not in str(error)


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
    monkeypatch.setattr(brave.urllib.request, "urlopen", lambda *a, **kw: response)
    with pytest.raises(brave.WebSearchError, match=message):
        brave.search_brave("q")


@pytest.mark.asyncio
async def test_unknown_provider_is_explicit(monkeypatch):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_PROVIDER", "unsupported")
    with pytest.raises(
        ValidationError, match="CHUNKHOUND_WEBSEARCH_PROVIDER"
    ):
        await core.search_multi(["q"], 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 503])
async def test_brave_query_failure_keeps_successful_results(
    monkeypatch, no_html_engines, status
):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_PROVIDER", "brave")
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "test-key")
    responses = [
        page(0, 1, False),
        *(
            urllib.error.HTTPError("", status, "unavailable", Message(), BytesIO())
            for _ in range(2 if status == 429 else 1)
        ),
        page(1, 1, False),
    ]
    monkeypatch.setattr(brave.urllib.request, "urlopen", Mock(side_effect=responses))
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
    assert isinstance(error, RuntimeError)
    assert f"HTTP {status}" in str(error)
    if status == 429:
        assert "rate limit or quota exceeded" in str(error)
    failures.assert_called_once()


@pytest.mark.asyncio
async def test_brave_all_queries_failing_does_not_fall_back(
    monkeypatch, no_html_engines
):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_PROVIDER", "brave")
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "test-key")
    responses = [
        urllib.error.HTTPError("", status, "failure", Message(), BytesIO())
        for status in (503, 422)
    ]
    monkeypatch.setattr(brave.urllib.request, "urlopen", Mock(side_effect=responses))
    failures = Mock()

    with pytest.raises(backends.AllEnginesUnavailableError, match="HTTP 503.*HTTP 422"):
        await core.search_multi(["first", "second"], 5, failure_callback=failures)

    failures.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,evidence",
    [
        (503, "Brave web search failed (HTTP 503)"),
        (429, "Brave web search rate limit or quota exceeded (HTTP 429)"),
        ("urlerror", "Brave web search connection failed"),
        ("json", "Brave web search returned invalid JSON"),
    ],
)
async def test_brave_later_page_failure_preserves_rows_and_warns_once(
    monkeypatch, no_html_engines, failure, evidence
):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_PROVIDER", "brave")
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "test-key")
    responses: list[Response | urllib.error.URLError] = [page(0, 1, more=True)]
    if isinstance(failure, int):
        responses.extend(
            urllib.error.HTTPError("", failure, "private detail", Message(), BytesIO())
            for _ in range(2 if failure == 429 else 1)
        )
    elif failure == "urlerror":
        responses.append(urllib.error.URLError("private detail"))
    else:
        responses.append(Response(b"private detail"))
    urlopen = Mock(side_effect=responses)
    monkeypatch.setattr(brave.urllib.request, "urlopen", urlopen)
    failures = Mock()

    rows = await core.search_multi(["query"], 5, failure_callback=failures)

    assert rows == [("Title 0", "https://example.com/0", "Snippet 0")]
    assert urlopen.call_count == len(responses)
    failures.assert_called_once()
    query, error = failures.call_args.args
    assert query == "query"
    assert str(error) == evidence


@pytest.mark.asyncio
async def test_brave_later_page_auth_failure_still_aborts(monkeypatch, no_html_engines):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_PROVIDER", "brave")
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "test-key")
    urlopen = Mock(
        side_effect=[
            page(0, 1, more=True),
            urllib.error.HTTPError("", 401, "auth", Message(), BytesIO()),
        ]
    )
    monkeypatch.setattr(brave.urllib.request, "urlopen", urlopen)
    failures = Mock()

    with pytest.raises(brave.WebSearchConfigError, match="authentication failed"):
        await core.search_multi(["query"], 5, failure_callback=failures)

    assert urlopen.call_count == 2
    failures.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [None, 401, 403])
async def test_brave_credentials_fail_immediately(
    monkeypatch, no_html_engines, status
):
    if status is not None:
        monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "test-key")
    urlopen = Mock(
        side_effect=urllib.error.HTTPError("", status, "auth", Message(), BytesIO())
        if status is not None
        else AssertionError("missing credentials must not reach HTTP")
    )
    monkeypatch.setattr(brave.urllib.request, "urlopen", urlopen)
    failures = Mock()

    with pytest.raises(
        brave.WebSearchConfigError, match="CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY"
    ):
        await core.search_multi(
            ["first", "second"],
            5,
            failure_callback=failures,
            websearch_config=WebSearchConfig(backends=["brave", "duckduckgo", "bing"]),
        )

    failures.assert_not_called()
    assert urlopen.call_count == (0 if status is None else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_char", ["\n", "\x01", "\u0100"])
async def test_malformed_brave_key_aborts_before_http(monkeypatch, invalid_char):
    key = f"secret-prefix{invalid_char}secret-suffix"
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", key)
    urlopen = Mock(side_effect=ValueError("invalid HTTP header"))
    monkeypatch.setattr(brave.urllib.request, "urlopen", urlopen)
    bing = Mock(
        return_value=backends.EngineResponse(
            (("Title", "https://example.com/", "Snippet"),),
            backends.Verdict.SERVED,
            200,
        )
    )
    monkeypatch.setitem(backends.ALL_BACKENDS, "bing", SimpleNamespace(search=bing))

    with pytest.raises(
        brave.WebSearchConfigError, match="CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY"
    ) as exc:
        await core.search_multi(
            ["q"], 5, websearch_config=WebSearchConfig(backends=["brave", "bing"])
        )

    message = str(exc.value)
    assert key not in message
    assert "secret-prefix" not in message and "secret-suffix" not in message
    urlopen.assert_not_called()
    bing.assert_not_called()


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
        brave.urllib.request,
        "urlopen",
        Mock(side_effect=[page(0, 1), Response(json.dumps(body).encode())]),
    )

    assert brave.search_brave("q", 5) == [
        ("Title 0", "https://example.com/0", "Snippet 0"),
        ("", "https://example.com/untitled", ""),
        ("R&D <3", "https://example.com/highlighted", "Search & learn"),
    ]


def test_cancelled_brave_search_makes_no_request(monkeypatch):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "test-key")
    cancel = threading.Event()
    cancel.set()
    monkeypatch.setattr(
        brave.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("HTTP")
    )
    assert brave.search_brave("q", cancel_event=cancel) == []


def test_brave_cancellation_interrupts_pacing(monkeypatch, isolated_provider):
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "test-key")
    urlopen = Mock(return_value=page(0, 1))
    monkeypatch.setattr(brave.urllib.request, "urlopen", urlopen)
    cancel = threading.Event()
    wait = cancel.wait

    def cancel_while_waiting(timeout):
        cancel.set()
        return wait(timeout)

    monkeypatch.setattr(cancel, "wait", cancel_while_waiting)

    assert brave.search_brave("q", 5, cancel_event=cancel) == [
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
    monkeypatch, capsys, no_html_engines, surface, status, message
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

    monkeypatch.setattr(brave.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(
        websearch_expansion, "expand_web_queries", AsyncMock(return_value=["q"])
    )
    config = SimpleNamespace(websearch=WebSearchConfig())
    if surface == "mcp":
        with pytest.raises(MCPError, match=message) as error:
            await tools.websearch_impl(
                embedding_manager=MagicMock(),
                llm_manager=MagicMock(),
                config=config,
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
            await cli.websearch_command(args, config)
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

    monkeypatch.setattr(brave.urllib.request, "urlopen", urlopen)
    brave.search_brave("first", 1)
    brave.search_brave("second", 1)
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

    monkeypatch.setattr(brave.urllib.request, "urlopen", urlopen)
    if recover:
        assert len(brave.search_brave("q", 1)) == 1
    else:
        with pytest.raises(brave.WebSearchError, match="HTTP 429"):
            brave.search_brave("q", 1)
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

    monkeypatch.setattr(brave.urllib.request, "urlopen", urlopen)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(brave.search_brave, "first", 1)
        try:
            assert first_started.wait(2)
            second = pool.submit(brave.search_brave, "second", 1)
            assert not second_started.wait(0.05)
        finally:
            release_first.set()
        assert len(first.result(timeout=2)) == 1
        assert len(second.result(timeout=2)) == 1
    assert arrivals == [0.0, 1.0]
    assert isolated_provider.sleep.call_args_list == [call(1.0)]
