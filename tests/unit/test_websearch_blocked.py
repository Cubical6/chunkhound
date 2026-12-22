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


def test_real_empty_page_remains_empty(monkeypatch) -> None:
    body = b'<html><body><div class="no-results">No results.</div></body></html>'
    monkeypatch.setattr(websearch_core, "_http_request", lambda *a, **kw: (200, body))
    result = websearch_core.search("query")
    assert result.verdict is Verdict.EMPTY
    assert not result.rows
