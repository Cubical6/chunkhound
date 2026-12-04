"""DuckDuckGo response contracts at the network boundary."""

from io import BytesIO

import pytest

from chunkhound.utils import websearch_core


class Response(BytesIO):
    def __init__(self, status: int, body: bytes) -> None:
        super().__init__(body)
        self.status = status


def test_bot_check_is_not_an_empty_search(monkeypatch) -> None:
    body = b'<form id="challenge-form" action="//duckduckgo.com/anomaly.js"></form>'
    monkeypatch.setattr(
        websearch_core.urllib.request, "urlopen", lambda *a, **kw: Response(202, body)
    )
    with pytest.raises(websearch_core.WebSearchBlockedError, match="HTTP 202"):
        websearch_core.search("query")


def test_real_empty_page_remains_empty(monkeypatch) -> None:
    monkeypatch.setattr(
        websearch_core.urllib.request,
        "urlopen",
        lambda *a, **kw: Response(200, b"<html><body>No results.</body></html>"),
    )
    assert websearch_core.search("query") == []
