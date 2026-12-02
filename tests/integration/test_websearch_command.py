"""Integration contracts for the in-process websearch CLI flow."""

import argparse
import asyncio
import urllib.error
from unittest.mock import AsyncMock, MagicMock

import pytest

from chunkhound.api.cli.commands import websearch as ws_mod
from chunkhound.services import web_research_service
from chunkhound.utils import websearch_core, websearch_expansion


@pytest.fixture(autouse=True)
def isolated_provider(monkeypatch):
    monkeypatch.delenv("CHUNKHOUND_WEBSEARCH_PROVIDER", raising=False)
    monkeypatch.delenv("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", raising=False)


def make_args(
    query: str = "q", previous_query: str | None = None
) -> argparse.Namespace:
    return argparse.Namespace(
        query=query, limit=30, verbose=False, previous_query=previous_query
    )


def search_results() -> list[tuple[str, str, str]]:
    return [("Title", "https://example.invalid/page", "snippet")]


@pytest.fixture
def providers(monkeypatch):
    embedding = MagicMock()
    llm = MagicMock()
    monkeypatch.setattr(ws_mod, "setup_embedding_manager", lambda *_: embedding)
    monkeypatch.setattr(ws_mod, "setup_llm_manager", lambda *_: llm)
    monkeypatch.setattr(
        websearch_expansion, "expand_web_queries", AsyncMock(return_value=["q"])
    )
    return embedding, llm


@pytest.mark.asyncio
async def test_websearch_command_reports_bot_check(
    monkeypatch, providers, capsys
) -> None:
    response = MagicMock(status=202)
    response.__enter__.return_value = response
    monkeypatch.setattr(
        websearch_core.urllib.request, "urlopen", lambda *a, **kw: response
    )

    with pytest.raises(SystemExit) as exc:
        await ws_mod.websearch_command(make_args(), MagicMock())

    captured = capsys.readouterr()
    assert exc.value.code == 1
    assert "Web search blocked:" in captured.err
    assert "HTTP 202" in captured.err
    assert captured.out == ""


@pytest.mark.asyncio
async def test_websearch_command_runs_research_in_process(
    monkeypatch, providers, capsys
) -> None:
    monkeypatch.setattr(
        websearch_core, "search_multi", AsyncMock(return_value=search_results())
    )

    async def pages(*args, **kwargs):
        yield "https://example.invalid/page", ".md", "# In memory"

    seen: dict[str, object] = {}

    async def research(query, page_stream, *args, **kwargs):
        seen["async"] = hasattr(page_stream, "__aiter__")
        seen["pages"] = [page async for page in page_stream]
        seen["progress"] = hasattr(kwargs["progress"], "emit_event")
        return {"answer": "ANSWER"}

    monkeypatch.setattr(websearch_core, "fetch_pages", pages)
    monkeypatch.setattr(web_research_service, "research_web_pages", research)
    await ws_mod.websearch_command(make_args(), MagicMock())

    assert seen["async"] is True
    assert seen["pages"] == [("https://example.invalid/page", ".md", "# In memory")]
    assert seen["progress"] is True
    assert capsys.readouterr().out == "ANSWER\n"
    assert not hasattr(ws_mod, "tempfile")
    assert not hasattr(ws_mod, "subprocess")


@pytest.mark.asyncio
async def test_websearch_command_keeps_progress_off_stdout(
    monkeypatch, providers, capsys
) -> None:
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_PROVIDER", "brave")

    async def search(queries, limit, progress_callback, **kwargs):
        progress_callback("Searching page 1...")
        kwargs["failure_callback"](
            "failed query", websearch_core.WebSearchError("HTTP 503")
        )
        return search_results()

    monkeypatch.setattr(websearch_core, "search_multi", search)

    async def pages(urls, progress_callback=None, warning_callback=None):
        progress_callback(f"Fetching {urls[0]}...")
        yield "https://example.invalid/page", ".md", "# In memory"

    async def research(query, page_stream, *args, **kwargs):
        await kwargs["progress"].emit_event("search_semantic", "scanning pages")
        async for _ in page_stream:
            pass
        return {"answer": "ANSWER"}

    monkeypatch.setattr(websearch_core, "fetch_pages", pages)
    monkeypatch.setattr(web_research_service, "research_web_pages", research)
    await ws_mod.websearch_command(make_args(), MagicMock())

    captured = capsys.readouterr()
    assert captured.out == "ANSWER\n"
    for message in (
        "Searching page 1",
        "brave query failed ('failed query'): HTTP 503",
        "Found 1 results",
        "Fetching https://example.invalid/page",
        "scanning pages",
    ):
        assert message not in captured.out
        assert message in captured.err


@pytest.mark.asyncio
async def test_websearch_timeout_covers_query_expansion(monkeypatch, providers) -> None:
    async def blocked(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(websearch_expansion, "expand_web_queries", blocked)
    monkeypatch.setattr(ws_mod, "websearch_timeout", lambda: 0.04)

    with pytest.raises(SystemExit) as exc:
        await ws_mod.websearch_command(make_args(), MagicMock())

    assert exc.value.code == 124


@pytest.mark.asyncio
async def test_websearch_research_timeout_exits_124(monkeypatch, providers) -> None:
    monkeypatch.setattr(
        websearch_core, "search_multi", AsyncMock(return_value=search_results())
    )

    async def pages(*args, **kwargs):
        yield "https://example.invalid/page", ".md", "# In memory"

    async def blocked(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(websearch_core, "fetch_pages", pages)
    monkeypatch.setattr(web_research_service, "research_web_pages", blocked)
    monkeypatch.setattr(ws_mod, "websearch_timeout", lambda: 0.04)

    with pytest.raises(SystemExit) as exitinfo:
        await ws_mod.websearch_command(make_args(), MagicMock())

    assert exitinfo.value.code == 124


@pytest.mark.asyncio
async def test_websearch_command_urlerror_exits_1(
    monkeypatch, providers, capsys
) -> None:
    monkeypatch.setattr(
        websearch_core,
        "search_multi",
        AsyncMock(side_effect=urllib.error.URLError("boom")),
    )

    with pytest.raises(SystemExit) as exc:
        await ws_mod.websearch_command(make_args(), MagicMock())

    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Web search failed: boom" in captured.err


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,hint",
    [
        ("duckduckgo", "DDG HTML structure may have changed"),
        ("brave", "Brave Search returned no web results"),
    ],
)
async def test_websearch_command_empty_results_exits_10(
    monkeypatch, providers, capsys, provider, hint
) -> None:
    monkeypatch.setenv("CHUNKHOUND_WEBSEARCH_PROVIDER", provider)
    monkeypatch.setattr(websearch_core, "search_multi", AsyncMock(return_value=[]))

    with pytest.raises(SystemExit) as exc:
        await ws_mod.websearch_command(make_args("zero"), MagicMock())

    assert exc.value.code == 10
    assert hint in capsys.readouterr().err


@pytest.mark.asyncio
async def test_websearch_cli_previous_query_reaches_expansion(
    monkeypatch, providers
) -> None:
    captured: dict[str, object] = {}

    async def capturing_expand(query, llm_manager, previous_query=None):
        captured["query"] = query
        captured["previous_query"] = previous_query
        return [query]

    monkeypatch.setattr(websearch_expansion, "expand_web_queries", capturing_expand)
    monkeypatch.setattr(
        websearch_core, "search_multi", AsyncMock(return_value=search_results())
    )

    async def pages(*args, **kwargs):
        yield "https://example.invalid/page", ".md", "# In memory"

    async def research(query, page_stream, *args, **kwargs):
        captured["research_previous_query"] = kwargs.get("previous_query")
        async for _ in page_stream:
            pass
        return {"answer": "ANSWER"}

    monkeypatch.setattr(websearch_core, "fetch_pages", pages)
    monkeypatch.setattr(web_research_service, "research_web_pages", research)

    await ws_mod.websearch_command(make_args(previous_query="prior"), MagicMock())

    assert captured["previous_query"] == "prior"
    assert captured["research_previous_query"] == "prior"


@pytest.mark.asyncio
async def test_websearch_cli_empty_previous_query_treated_as_none(
    monkeypatch, providers
) -> None:
    captured: dict[str, object] = {}

    async def capturing_expand(query, llm_manager, previous_query=None):
        captured["previous_query"] = previous_query
        return [query]

    monkeypatch.setattr(websearch_expansion, "expand_web_queries", capturing_expand)
    monkeypatch.setattr(
        websearch_core, "search_multi", AsyncMock(return_value=search_results())
    )

    async def pages(*args, **kwargs):
        yield "https://example.invalid/page", ".md", "# Page"

    async def research(query, page_stream, *args, **kwargs):
        captured["research_previous_query"] = kwargs.get("previous_query")
        async for _ in page_stream:
            pass
        return {"answer": "ANSWER"}

    monkeypatch.setattr(websearch_core, "fetch_pages", pages)
    monkeypatch.setattr(web_research_service, "research_web_pages", research)

    await ws_mod.websearch_command(make_args(previous_query=""), MagicMock())

    assert captured["previous_query"] is None
    assert captured["research_previous_query"] is None
