"""Verify imported database chunks reach both synthesis prompts as source code."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from chunkhound.core.config.research_config import ResearchConfig
from chunkhound.parsers.parser_factory import ParserFactory
from chunkhound.services.clustering_service import ClusterGroup
from chunkhound.services.research import SynthesisEngine
from chunkhound.services.research.shared.citation_manager import CitationManager
from chunkhound.services.research.shared.import_resolution_helper import (
    resolve_and_fetch_imports,
)
from chunkhound.services.research.shared.import_resolver import ImportResolverService
from chunkhound.services.research.shared.models import ResearchContext
from tests.unit.research.shared.test_import_resolver import FakeDatabaseServices


@pytest.mark.parametrize("mode", ["single", "map"])
async def test_imported_code_reaches_synthesis_prompt(
    mode: str, tmp_path: Path, capturing_llm_manager
):
    manager, llm = capturing_llm_manager
    path = "dependency.py"
    code = "imported_answer = 42"
    (tmp_path / "main.py").write_text("import dependency\n", encoding="utf-8")
    (tmp_path / path).write_text(f"{code}\n", encoding="utf-8")
    db_services = FakeDatabaseServices(tmp_path, {path: code})
    chunks = await resolve_and_fetch_imports(
        [{"file_path": "main.py"}],
        ImportResolverService(ParserFactory()),
        db_services,
        ResearchConfig(),
    )

    engine = SynthesisEngine(
        manager,
        database_services=db_services,
        parent_service=SimpleNamespace(_citation_manager=CitationManager()),
    )
    context = ResearchContext(root_query="Explain the imported dependency")
    budgets = {"output_tokens": 10_000}
    files = {path: (tmp_path / path).read_text(encoding="utf-8")}
    if mode == "single":
        await engine._single_pass_synthesis(chunks, files, context, budgets)
    else:
        cluster = ClusterGroup(
            cluster_id=0,
            file_paths=[path],
            files_content=files,
            total_tokens=100,
        )
        await engine._map_synthesis_on_cluster(
            cluster,
            chunks,
            context,
            budgets,
            total_input_tokens=100,
            file_reference_map={path: 1},
        )

    assert len(llm.calls) == 1
    assert f"# Lines 1-1\n{code}" in llm.calls[0]["prompt"]
