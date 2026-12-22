"""Brave Search API transport and multi-engine adapter."""

import html
import http.client
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

from chunkhound.utils.websearch_core import _read_bounded
from chunkhound.utils.websearch_verdict import (
    EngineResponse,
    QueryFailureCallback,
    Verdict,
)


class WebSearchError(Exception):
    """Search provider configuration or API failure (not empty results)."""


class WebSearchConfigError(WebSearchError):
    """Invalid provider configuration or credentials; do not retry other queries."""


class _BraveRateLimitError(WebSearchError):
    """HTTP 429 after the retry."""


_brave_request_lock = threading.Lock()
_brave_next_request_at = 0.0
# Cap each reset-derived delay at 3s: large per-second resets are anomalous.
_BRAVE_MAX_PACING_DELAY = 3.0


# https://api-dashboard.search.brave.com/documentation/guides/rate-limiting
# Reset is comma-separated seconds: per-second window first, monthly quota second.
def _request_brave(
    request: urllib.request.Request, cancel_event: threading.Event | None
) -> bytes | None:
    """Serialize requests, pace by reset, and retry one HTTP 429; None if cancelled."""
    global _brave_next_request_at
    retry = True
    while True:
        while not _brave_request_lock.acquire(timeout=0.1):
            if cancel_event is not None and cancel_event.is_set():
                return None
        try:
            if cancel_event is not None and cancel_event.is_set():
                return None
            wait = _brave_next_request_at - time.monotonic()
            if wait <= 0:
                reset = "1"
                try:
                    with urllib.request.urlopen(request, timeout=30) as response:
                        reset = response.headers.get("X-RateLimit-Reset", "1")
                        return _read_bounded(response)
                except urllib.error.HTTPError as exc:
                    reset = (
                        exc.headers.get("X-RateLimit-Reset", "1")
                        if exc.headers is not None
                        else "1"
                    )
                    if exc.code != 429 or not retry:
                        raise
                    retry = False
                    exc.close()
                finally:
                    try:
                        delay = float(reset.split(",")[0].strip())
                    except ValueError:
                        delay = 1.0
                    if not math.isfinite(delay) or delay < 0:
                        delay = 1.0
                    _brave_next_request_at = time.monotonic() + min(
                        delay, _BRAVE_MAX_PACING_DELAY
                    )
                continue
        finally:
            _brave_request_lock.release()
        # Don't hold the request lock while pacing. Recheck the deadline after
        # waking: another caller may have sent a request and advanced it.
        if cancel_event is None:
            time.sleep(wait)
        elif cancel_event.wait(wait):
            return None


def _brave_plain_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    # Remove highlight tags before decoding entities (e.g. &lt; stays literal).
    return html.unescape(re.sub(r"</?[a-zA-Z][^<>]*>", "", value))


# Brave API: https://api-dashboard.search.brave.com/app/documentation/web-search/get-started
# Reference: https://api-dashboard.search.brave.com/api-reference/web/search/get
# Rate limits: https://api-dashboard.search.brave.com/documentation/guides/rate-limiting
def search_brave(
    query: str,
    limit: int = 30,
    progress_callback: Callable[[str], None] | None = None,
    *,
    cancel_event: threading.Event | None = None,
) -> list[tuple[str, str, str]]:
    """Return Brave web results; at most ten pages of up to twenty rows."""
    key = os.environ.get("CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY", "").strip()
    if not key:
        raise WebSearchConfigError(
            "Brave web search requires CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY"
        )
    if any(not "!" <= char <= "~" for char in key):
        raise WebSearchConfigError(
            "CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY must contain only printable ASCII "
            "characters without whitespace"
        )
    if limit <= 0:
        return []
    # Offset counts pages, not rows: keep count fixed even on the last page.
    count = min(limit, 20)
    results: list[tuple[str, str, str]] = []
    for offset in range(10):
        if cancel_event is not None and cancel_event.is_set():
            break
        if progress_callback:
            progress_callback(f"Fetching page {offset + 1}...")
        params = urllib.parse.urlencode({"q": query, "count": count, "offset": offset})
        request = urllib.request.Request(
            f"https://api.search.brave.com/res/v1/web/search?{params}",
            headers={"Accept": "application/json", "X-Subscription-Token": key},
        )
        try:
            body = _request_brave(request, cancel_event)
            if body is None or (cancel_event is not None and cancel_event.is_set()):
                break
        except urllib.error.HTTPError as exc:
            auth_error = exc.code in (401, 403)
            with exc:
                if exc.code == 422:
                    # Inspect only the code; the body may contain secrets.
                    try:
                        payload = json.loads(_read_bounded(exc))
                        code = payload.get("error", {}).get("code")
                    except (
                        ValueError,
                        AttributeError,
                        OSError,
                        http.client.IncompleteRead,
                    ):
                        code = None
                    auth_error = code in (
                        "SUBSCRIPTION_TOKEN_INVALID",
                        "SUBSCRIPTION_NOT_FOUND",
                    )
            if auth_error:
                raise WebSearchConfigError(
                    "Brave web search authentication failed; check "
                    "CHUNKHOUND_WEBSEARCH_BRAVE_API_KEY"
                ) from None
            if exc.code == 429:
                raise _BraveRateLimitError(
                    "Brave web search rate limit or quota exceeded (HTTP 429)"
                ) from None
            if exc.code == 422:
                message = "Brave web search rejected the request (HTTP 422)"
            else:
                message = f"Brave web search failed (HTTP {exc.code})"
            raise WebSearchError(message) from None
        except urllib.error.URLError as exc:
            # Keep cancellation recognizable without forwarding provider details.
            if cancel_event is not None and cancel_event.is_set():
                break
            reason = (
                "cancelled"
                if exc.reason == "cancelled"
                else "Brave web search connection failed"
            )
            raise urllib.error.URLError(reason) from None
        except (TimeoutError, ConnectionResetError, http.client.IncompleteRead):
            raise WebSearchError("Brave web search connection failed") from None
        except ValueError:
            raise WebSearchError(
                "Brave web search response exceeds maximum page size"
            ) from None
        try:
            payload = json.loads(body)
        except ValueError:
            raise WebSearchError("Brave web search returned invalid JSON") from None
        try:
            rows = payload.get("web", {}).get("results", [])
            more = payload.get("query", {}).get("more_results_available", False)
        except AttributeError:
            raise WebSearchError("Brave web search returned invalid results") from None
        if not isinstance(rows, list):
            raise WebSearchError("Brave web search returned invalid results")
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("url"), str):
                continue
            url = row["url"].strip()
            try:
                parsed = urllib.parse.urlsplit(url)
                if parsed.scheme not in ("http", "https") or not parsed.hostname:
                    continue
            except ValueError:
                continue
            results.append(
                (
                    _brave_plain_text(row.get("title")),
                    url,
                    _brave_plain_text(row.get("description")),
                )
            )
        if len(results) >= limit or not rows or not more:
            break
    return results[:limit]


class BraveBackend:
    """Brave Search API via urllib, using an environment-only subscription key."""

    name = "brave"

    def search(
        self,
        query: str,
        limit: int,
        progress_callback: Callable[[str], None] | None = None,
        *,
        cancel_event: threading.Event | None = None,
        failure_callback: QueryFailureCallback | None = None,
    ) -> EngineResponse:
        if cancel_event is not None and cancel_event.is_set():
            return EngineResponse((), Verdict.TRANSIENT, 0, "cancelled")
        try:
            rows = tuple(
                search_brave(query, limit, progress_callback, cancel_event=cancel_event)
            )
        except WebSearchConfigError:
            raise
        except WebSearchError as exc:
            if cancel_event is not None and cancel_event.is_set():
                return EngineResponse((), Verdict.TRANSIENT, 0, "cancelled")
            if isinstance(exc, _BraveRateLimitError):
                return EngineResponse((), Verdict.REFUSED, 429, str(exc))
            return EngineResponse((), Verdict.TRANSIENT, 0, str(exc))
        if cancel_event is not None and cancel_event.is_set():
            return EngineResponse(rows, Verdict.TRANSIENT, 0, "cancelled")
        return EngineResponse(rows, Verdict.SERVED if rows else Verdict.EMPTY, 200)
