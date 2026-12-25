"""Exercise live native indexing progress through the daemon status tool."""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from chunkhound.core.config.config import Config
from chunkhound.database_factory import create_services
from chunkhound.mcp_server.base import MCPServerBase
from chunkhound.mcp_server.tools import daemon_status_impl
from chunkhound.pipeline_bridge import parse_batch_callback
from chunkhound_native import IndexingPipeline

_STATUS_TIMEOUT = 30
_REQUEST_TIMEOUT = 60


class _Server(MCPServerBase):
    def _register_tools(self) -> None:
        pass

    async def run(self) -> None:
        pass


class _EmbeddingServer:
    """Serve embeddings with a held request or a deliberate request failure."""

    def __init__(self, *, hold: bool = False, fail_first: bool = False) -> None:
        self.request_count = 0
        self.held = threading.Event()
        self.release = threading.Event()
        self.followup_started = threading.Event()
        self.release_followup = threading.Event()
        count_lock = threading.Lock()
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
                """Serve an OpenAI-compatible response or the scripted failure."""
                if self.path != "/v1/embeddings":
                    self.send_error(404)
                    return
                length = int(self.headers["Content-Length"])
                texts = json.loads(self.rfile.read(length))["input"]
                with count_lock:
                    fixture.request_count += 1
                    request = fixture.request_count

                if fail_first and request == 1:
                    self.send_error(400, "scripted embedding failure")
                    return
                if hold and request in (1, 3):
                    started, release = (
                        (fixture.held, fixture.release)
                        if request == 1
                        else (fixture.followup_started, fixture.release_followup)
                    )
                    started.set()
                    if not release.wait(timeout=_REQUEST_TIMEOUT):
                        self.send_error(400, "embedding test gate timed out")
                        return

                encoded = json.dumps(
                    {
                        "data": [
                            {"index": index, "embedding": [1.0, 2.0, 3.0]}
                            for index in range(len(texts))
                        ]
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format: str, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        """Return the API base URL on the assigned loopback port."""
        return f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def __enter__(self) -> _EmbeddingServer:
        self.thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.release.set()
        self.release_followup.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def _write_sources(root: Path) -> list[tuple[str, str]]:
    """Create distinct inputs for several embedding requests."""
    root.mkdir()
    files = []
    for index in range(4):
        path = root / f"sample_{index}.py"
        path.write_text(
            f"def sample_{index}():\n    return {index}\n\n"
            f"def other_{index}():\n    return {index + 10}\n",
            encoding="utf-8",
        )
        files.append((str(path), path.name))
    return files


@pytest.mark.asyncio
async def test_daemon_status_reports_embedding_progress_before_startup_scan_finishes(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    _write_sources(root)
    db_path = tmp_path / "db" / "chunks.db"

    with _EmbeddingServer(hold=True) as embeddings:
        config = Config(
            skip_layers={"env", "global", "local_config", "config_file"},
            database={"path": db_path.parent, "provider": "duckdb"},
            embedding={
                "provider": "openai",
                "model": "text-embedding-3-small",
                "api_key": "secret-test-key",
                "base_url": embeddings.base_url,
                "output_dims": 3,
                "batch_size": 1,
                "max_concurrent_batches": 2,
            },
            target_dir=root,
        )
        server = _Server(config)
        services = create_services(db_path, config)
        server.services = services
        services.provider.connect()
        try:
            scan = asyncio.create_task(server._run_directory_scan(root, "initial"))
            try:
                async with asyncio.timeout(_STATUS_TIMEOUT):
                    held = embeddings.held
                    followup_started = embeddings.followup_started
                    # With both workers held, request two has already returned.
                    while not (held.is_set() and followup_started.is_set()):
                        assert not scan.done(), "scan ended before requests were held"
                        await asyncio.sleep(0.01)
                    status = await daemon_status_impl(
                        server._scan_progress_for_tool("daemon_status")
                    )
                    progress = status["scan_progress"]
                    native = progress["native_run"]
                    assert native is not None
                    assert native["phases"]["embed"]["completed"] > 0

                    # The store can finish preparing after the first embed report.
                    # Allow another success in that case, keeping request one held.
                    if native["phase"] == "write-prepare":
                        embeddings.release_followup.set()
                        while native["phase"] == "write-prepare":
                            await asyncio.sleep(0.01)
                            status = await daemon_status_impl(
                                server._scan_progress_for_tool("daemon_status")
                            )
                            progress = status["scan_progress"]
                            native = progress["native_run"]
                            assert native is not None

                assert native["phase"] == "embed"
                embed = native["phases"]["embed"]
                assert embed["unit"] == "chunks"
                assert embed["total_is_estimate"] is True
                assert embed["completed"] <= embed["total"]
                datetime.fromisoformat(native["last_progress_at"])
                assert progress["is_scanning"] is True
                assert status["query_ready"] is False
                assert status["status"] == "initializing"
                assert progress["query_ready_at"] is None
                assert progress["scan_error"] is None
                assert progress["files_processed"] == 0
                assert progress["chunks_created"] == 0
            finally:
                embeddings.release.set()
                embeddings.release_followup.set()
                assert await asyncio.wait_for(scan, timeout=_STATUS_TIMEOUT)

            status = await daemon_status_impl(
                server._scan_progress_for_tool("daemon_status")
            )
            progress = status["scan_progress"]
            assert progress["native_run"] is None
            assert progress["is_scanning"] is False
            assert status["query_ready"] is True
            assert status["status"] == "ready"
            assert progress["query_ready_at"] is not None
            assert progress["scan_error"] is None
            assert progress["files_processed"] > 0
            assert progress["chunks_created"] > 0
        finally:
            services.provider.disconnect()


def test_native_embed_progress_counts_only_vectors_across_file_batches(
    tmp_path: Path,
) -> None:
    files = _write_sources(tmp_path / "repo")
    currents: list[int] = []

    def on_progress(phase: str, current: int, total: int, chunks: int = 0) -> None:
        """Collect embedding counts across the run."""
        if phase == "embed":
            currents.append(current)

    with _EmbeddingServer(fail_first=True) as embeddings:
        pipeline = IndexingPipeline(
            {
                "db_path": str(tmp_path / "db" / "chunks.db"),
                "cleanup_scope": None,
                "compaction_threshold": None,
                "parse_batch_size": 1,
                "parse_thread_pool_size": 1,
                "embed_thread_pool_size": 2,
                "embed_batch_size": 1,
                "embedding_provider": "openai",
                "embedding_model": "text-embedding-3-small",
                "embedding_api_key": "secret-test-key",
                "embedding_base_url": embeddings.base_url,
                "embed_max_tokens_per_batch": 8191,
                "skip_embeddings": False,
            }
        )
        report = pipeline.run(
            files=files,
            parse_batch_callback=parse_batch_callback,
            progress_callback=on_progress,
        )

    assert any("scripted embedding failure" in error for error in report.errors)
    assert 0 < report.embeddings_generated < report.chunks_written
    assert currents == sorted(currents)
    # Start and finish, plus one report per file batch and per request (even failure).
    assert len(currents) == 2 + len(files) + embeddings.request_count
    assert currents[-1] == report.embeddings_generated
