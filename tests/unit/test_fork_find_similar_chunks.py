"""Exact DuckDB neighbour lookup and its bounded-payload query plan."""

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pytest

from chunkhound.core.models import Chunk, File
from chunkhound.core.types import (
    ChunkType,
    FileId,
    FilePath,
    Language,
    LineNumber,
    Timestamp,
)
from chunkhound.providers.database.duckdb_provider import DuckDBProvider

_DIMS = 8
_LIMIT = 3
_PROVIDER = "test"
_MODEL = "mini"
_SOURCE = [1.0, *([0.0] * (_DIMS - 1))]


@dataclass
class _Index:
    db: DuckDBProvider
    ids: dict[str, list[int]]
    payloads: dict[int, dict[str, Any]]


@pytest.fixture
def indexed(tmp_path: Path) -> Iterator[_Index]:
    db = DuckDBProvider(db_path=tmp_path / "db.duckdb", base_directory=tmp_path)
    db.connect()
    try:
        ids: dict[str, list[int]] = {}
        payloads: dict[int, dict[str, Any]] = {}
        for scope in ("alpha", "beta"):
            symbols = [f"{scope}_{i}" for i in range(12)]
            codes = [
                f"def {symbol}():\n    return {i}" for i, symbol in enumerate(symbols)
            ]
            file_id = db.insert_file(
                File(
                    path=FilePath(f"{scope}/{scope}.py"),
                    mtime=Timestamp(0.0),
                    language=Language.PYTHON,
                    size_bytes=len("\n\n".join(codes).encode("utf-8")),
                )
            )
            db.insert_chunks_batch(
                [
                    Chunk(
                        symbol=symbol,
                        start_line=LineNumber(3 * i + 1),
                        end_line=LineNumber(3 * i + 2),
                        code=code,
                        chunk_type=ChunkType.FUNCTION,
                        file_id=FileId(file_id),
                        language=Language.PYTHON,
                        metadata={"scope": scope, "index": i},
                    )
                    for i, (symbol, code) in enumerate(zip(symbols, codes))
                ]
            )
            rows = db.execute_query(
                """
                SELECT c.id AS chunk_id, c.symbol AS name, c.code AS content,
                       c.chunk_type, c.start_line, c.end_line,
                       f.path AS file_path, f.language, c.metadata
                FROM chunks c JOIN files f ON c.file_id = f.id
                WHERE f.id = ? ORDER BY c.id
                """,
                [file_id],
            )
            ids[scope] = []
            for row in rows:
                cid = int(row["chunk_id"])
                row["metadata"] = json.loads(row["metadata"])
                payloads[cid] = row
                ids[scope].append(cid)
            assert len(ids[scope]) == 12
        yield _Index(db, ids, payloads)
    finally:
        db.disconnect()


def _embedding(
    cid: int, vec: list[float], provider: str = _PROVIDER, model: str = _MODEL
) -> dict[str, Any]:
    return {
        "chunk_id": cid,
        "provider": provider,
        "model": model,
        "embedding": vec,
        "dims": _DIMS,
    }


def _rank(
    vectors: dict[int, list[float]], source: int, eligible: list[int]
) -> list[tuple[int, float]]:
    query = np.asarray(vectors[source], dtype=np.float64)
    scores: list[tuple[int, float]] = []
    for cid in eligible:
        if cid == source or cid not in vectors:
            continue
        vec = np.asarray(vectors[cid], dtype=np.float64)
        score = float(
            np.dot(vec, query) / (np.linalg.norm(vec) * np.linalg.norm(query))
        )
        scores.append((cid, score))
    return sorted(scores, key=lambda hit: (-hit[1], hit[0]))


@pytest.mark.parametrize("scope", [None, "beta"])
def test_exact_neighbours_with_invalid_and_foreign_embeddings(
    indexed: _Index, scope: str | None
) -> None:
    alpha, beta = indexed.ids["alpha"], indexed.ids["beta"]
    source, foreign_provider, foreign_model, bad_in_scope = beta[:4]
    bad_out_of_scope = alpha[0]
    excluded = {foreign_provider, foreign_model, bad_in_scope, bad_out_of_scope}
    rng = np.random.default_rng(5)
    vectors: dict[int, list[float]] = {
        cid: rng.standard_normal(_DIMS).astype(np.float32).tolist()
        for cid in alpha + beta
        if cid not in excluded
    }
    orphan = max(indexed.payloads) + 1000
    indexed.db.insert_embeddings_batch(
        [
            *(_embedding(cid, vec) for cid, vec in vectors.items()),
            _embedding(foreign_provider, vectors[source], provider="other"),
            _embedding(foreign_model, vectors[source], model="other"),
            _embedding(orphan, vectors[source]),
            _embedding(bad_in_scope, [float("nan")] * _DIMS),
            _embedding(bad_out_of_scope, [float("nan")] * _DIMS),
        ]
    )

    eligible = alpha + beta if scope is None else indexed.ids[scope]
    reference = _rank(vectors, source, eligible)
    assert len(reference) > _LIMIT
    expected = reference[:_LIMIT]
    hits = indexed.db.find_similar_chunks(
        source, _PROVIDER, _MODEL, limit=_LIMIT, path_filter=scope
    )
    assert [hit["chunk_id"] for hit in hits] == [cid for cid, _ in expected]
    assert [hit["score"] for hit in hits] == pytest.approx(
        [score for _, score in expected], abs=1e-5
    )
    for hit, (cid, _) in zip(hits, expected):
        assert {k: v for k, v in hit.items() if k != "score"} == indexed.payloads[cid]


@pytest.mark.parametrize("scope", [None, "beta"])
def test_distance_threshold_includes_the_exact_boundary(
    indexed: _Index, scope: str | None
) -> None:
    source, boundary, just_above = indexed.ids["beta"][:3]
    indexed.db.insert_embeddings_batch(
        [
            _embedding(source, _SOURCE),
            _embedding(boundary, [0.0, 1.0, *([0.0] * (_DIMS - 2))]),
            _embedding(just_above, [-(2.0**-16), 1.0, *([0.0] * (_DIMS - 2))]),
        ]
    )
    hits = indexed.db.find_similar_chunks(
        source, _PROVIDER, _MODEL, limit=2, path_filter=scope
    )
    assert [hit["chunk_id"] for hit in hits] == [boundary, just_above]
    assert hits[0]["score"] == 0.0  # Orthogonal vectors have distance exactly 1.
    assert hits[1]["score"] < 0.0

    kept = indexed.db.find_similar_chunks(
        source, _PROVIDER, _MODEL, limit=2, threshold=1.0, path_filter=scope
    )
    assert kept == hits[:1]


@pytest.mark.parametrize("scope", [None, "beta"])
def test_equal_scores_use_lowest_chunk_ids(indexed: _Index, scope: str | None) -> None:
    alpha, beta = indexed.ids["alpha"], indexed.ids["beta"]
    source = beta[-1]
    indexed.db.insert_embeddings_batch(
        [_embedding(cid, _SOURCE) for cid in reversed(alpha + beta)]
    )
    eligible = alpha + beta if scope is None else indexed.ids[scope]
    expected = sorted(cid for cid in eligible if cid != source)[:_LIMIT]
    first = indexed.db.find_similar_chunks(
        source, _PROVIDER, _MODEL, limit=_LIMIT, path_filter=scope
    )
    assert [hit["chunk_id"] for hit in first] == expected
    repeated = indexed.db.find_similar_chunks(
        source, _PROVIDER, _MODEL, limit=_LIMIT, path_filter=scope
    )
    assert repeated == first


class _RecordingConnection:
    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self.conn = conn
        self.calls: list[tuple[str, list[Any] | None]] = []

    def execute(
        self, sql: str, params: list[Any] | None = None
    ) -> duckdb.DuckDBPyConnection:
        self.calls.append((sql, params))
        return self.conn.execute(sql, params)


def _walk_plan(nodes: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    for node in nodes:
        yield node
        yield from _walk_plan(node["children"])


def _find_and_explain(
    db: DuckDBProvider,
    monkeypatch: pytest.MonkeyPatch,
    source: int,
    *,
    limit: int,
    scope: str | None,
    threshold: float | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    plans: list[dict[str, Any]] = []
    executor = db._executor_find_similar_chunks

    def explain_on_db_thread(
        conn: duckdb.DuckDBPyConnection,
        state: dict[str, Any],
        chunk_id: int,
        provider: str,
        model: str,
        limit: int,
        threshold: float | None,
        path_filter: str | None,
    ) -> list[dict[str, Any]]:
        recording = _RecordingConnection(conn)
        hits = executor(
            recording, state, chunk_id, provider, model, limit, threshold, path_filter
        )
        assert hits
        sql, params = recording.calls[-1]
        row = conn.execute(f"EXPLAIN (FORMAT JSON) {sql}", params).fetchone()
        assert row is not None
        plans.extend(json.loads(row[1]))
        return hits

    # The provider dispatches this wrapper on its normal connection-owning thread.
    with monkeypatch.context() as patch:
        patch.setattr(db, "_executor_find_similar_chunks", explain_on_db_thread)
        hits = db.find_similar_chunks(
            source,
            _PROVIDER,
            _MODEL,
            limit=limit,
            threshold=threshold,
            path_filter=scope,
        )
    return hits, plans


@pytest.mark.parametrize("scope", [None, "beta"])
def test_neighbour_top_n_has_no_payload_or_hnsw_scan(
    indexed: _Index, scope: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = indexed.db
    beta = indexed.ids["beta"]
    db.insert_embeddings_batch([_embedding(cid, _SOURCE) for cid in beta])
    assert db.execute_query(
        "SELECT index_name FROM pragma_hnsw_index_info() WHERE index_name = ?",
        [f"idx_hnsw_{_DIMS}"],
    ), "plan must be tested with a live HNSW index"

    _, plans = _find_and_explain(db, monkeypatch, beta[0], limit=_LIMIT, scope=scope)
    nodes = list(_walk_plan(plans))
    assert all("HNSW_INDEX_SCAN" not in node["name"] for node in nodes)
    top_nodes = [node for node in nodes if node["name"].strip() == "TOP_N"]
    assert top_nodes, "expected a TOP_N in the executed query plan"
    candidates = next(
        (
            node
            for node in nodes
            if node["name"].strip() == "CTE"
            and node["extra_info"].get("CTE Name") == "candidates"
        ),
        None,
    )
    assert candidates is not None, "expected the materialized candidates CTE"
    # The CTE definition feeds TOP_N via CTE_SCAN, not as a descendant of TOP_N.
    for node in _walk_plan([*top_nodes, candidates["children"][0]]):
        details = str(node["extra_info"])
        assert not re.search(r"\b(?:code|metadata)\b", details, re.IGNORECASE), node


@pytest.fixture(scope="module", params=[1, 20], ids=["dense", "sparse"])
def plan_index(
    tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest
) -> Iterator[tuple[DuckDBProvider, dict[str, list[int]], dict[int, list[float]]]]:
    root = tmp_path_factory.mktemp("neighbour-plan")
    db = DuckDBProvider(db_path=root / "db.duckdb", base_directory=root)
    db.connect()
    try:
        stride = int(request.param)
        rng = np.random.default_rng(127)
        ids: dict[str, list[int]] = {"selective": [], "broad": []}
        files = db.execute_query(
            """
            INSERT INTO files (path, name, language)
            SELECT (CASE WHEN i < 2 THEN 'selective/' ELSE 'broad/' END)
                       || 'file_' || i || '.py',
                   'file_' || i || '.py', 'python'
            FROM range(20) AS r(i)
            RETURNING id, path
            """
        )
        for file in files:
            scope = str(file["path"]).split("/", 1)[0]
            file_id = FileId(int(file["id"]))
            ids[scope].extend(
                db.insert_chunks_batch(
                    [
                        Chunk(
                            symbol=f"item_{i}",
                            start_line=LineNumber(i + 1),
                            end_line=LineNumber(i + 1),
                            code=f"item_{i} = {i}",
                            chunk_type=ChunkType.FUNCTION,
                            file_id=file_id,
                            language=Language.PYTHON,
                        )
                        for i in range(100)
                    ]
                )
            )

        embedded = [cids[::stride] for cids in ids.values()]
        vectors = {cids[0]: _SOURCE for cids in embedded}
        count = sum(len(cids) for cids in embedded)
        for cids in embedded:
            # Stratify randomly oriented vectors by cosine to the source axis:
            # each scope has both signs and no nearly tied floating-point scores.
            cosines = np.arange(len(vectors), len(vectors) + len(cids) - 1) / count
            cosines[::2] *= -1
            rng.shuffle(cosines)
            for cid, cosine in zip(cids[1:], cosines):
                tail = rng.standard_normal(_DIMS - 1)
                tail *= np.sqrt(1 - cosine**2) / np.linalg.norm(tail)
                vectors[cid] = [float(cosine), *tail.astype(np.float32).tolist()]
        db.insert_embeddings_batch(
            [_embedding(cid, vec) for cid, vec in vectors.items()]
        )
        yield db, ids, vectors
    finally:
        db.disconnect()


def _projections(node: dict[str, Any]) -> list[str]:
    values = node["extra_info"].get("Projections", [])
    if isinstance(values, str):
        return [values]
    return [str(value) for value in values]


def _scans_embedding(node: dict[str, Any]) -> bool:
    return "SCAN" in node["name"] and "embedding" in _projections(node)


def _carries_embedding(node: dict[str, Any]) -> bool:
    if _scans_embedding(node):
        return True
    if node["name"].strip() == "PROJECTION":
        projections = _projections(node)
        # DuckDB may show only the alias of the cosine expression.
        if "embedding" not in projections and any(
            col == "distance" or "array_cosine_distance(" in col for col in projections
        ):
            return False
    return any(_carries_embedding(child) for child in node["children"])


def _assert_no_vector_build_sides(plans: list[dict[str, Any]]) -> None:
    nodes = list(_walk_plan(plans))
    assert any(_scans_embedding(node) for node in nodes), "expected a raw vector scan"
    joins = [node for node in nodes if "JOIN" in node["name"]]
    assert joins, "expected joins in the executed query plan"
    for node in joins:
        assert not _carries_embedding(node["children"][1]), node


@pytest.mark.parametrize("scope", [None, "selective", "broad"])
@pytest.mark.parametrize("threshold", [None, 1.0])
def test_neighbour_lookup_never_hashes_vectors(
    plan_index: tuple[DuckDBProvider, dict[str, list[int]], dict[int, list[float]]],
    scope: str | None,
    threshold: float | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, ids, vectors = plan_index
    source = ids[scope or "selective"][0]
    eligible = ids["selective"] + ids["broad"] if scope is None else ids[scope]
    reference = _rank(vectors, source, eligible)
    limit = len(reference) * 2 // 3
    expected = reference[:limit]
    if threshold is not None:
        expected = [(cid, score) for cid, score in expected if score >= 1 - threshold]
        assert 0 < len(expected) < limit, "threshold must drop some but not all hits"

    hits, plans = _find_and_explain(
        db, monkeypatch, source, limit=limit, scope=scope, threshold=threshold
    )
    assert [hit["chunk_id"] for hit in hits] == [cid for cid, _ in expected]
    assert [hit["score"] for hit in hits] == pytest.approx(
        [score for _, score in expected], abs=1e-5
    )

    _assert_no_vector_build_sides(plans)
