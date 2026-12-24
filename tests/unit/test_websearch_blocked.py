"""DuckDuckGo response contracts at the network boundary."""

from chunkhound.utils import websearch_core
from chunkhound.utils.websearch_verdict import Verdict


def test_bot_check_is_not_an_empty_search(monkeypatch) -> None:
    body = b'<form id="challenge-form" action="//duckduckgo.com/anomaly.js"></form>'
    monkeypatch.setattr(websearch_core, "_http_request", lambda *a, **kw: (202, body))
    result = websearch_core.search("query")
    assert result.verdict is Verdict.REFUSED
    assert result.status == 202
    assert not result.rows


def test_bot_check_keeps_rows_without_requesting_next_page(monkeypatch) -> None:
    body = (
        b'<a class="result__a" href="https://example.invalid/page">Title</a>'
        b'<a class="result__snippet">Snippet</a>'
        b'<form><input type="hidden" name="q" value="query">'
        b'<input type="submit" value="Next"></form>'
    )
    requests = 0

    def request(*args, **kwargs):
        nonlocal requests
        requests += 1
        return (202, body) if requests == 1 else (200, b"")

    monkeypatch.setattr(websearch_core, "_http_request", request)
    result = websearch_core.search("query")
    assert result.rows == (("Title", "https://example.invalid/page", "Snippet"),)
    assert result.verdict is Verdict.REFUSED
    assert result.status == 202
    assert requests == 1


def test_real_empty_page_remains_empty(monkeypatch) -> None:
    body = b'<html><body><div class="no-results">No results.</div></body></html>'
    monkeypatch.setattr(websearch_core, "_http_request", lambda *a, **kw: (200, body))
    result = websearch_core.search("query")
    assert result.verdict is Verdict.EMPTY
    assert not result.rows
