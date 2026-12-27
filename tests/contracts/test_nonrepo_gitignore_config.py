"""Configuration precedence for workspace ignore rules outside repositories."""

import argparse
import json
import os
from pathlib import Path

import pytest

from chunkhound.core.config.config import Config
from chunkhound.core.config.indexing_config import IndexingConfig


@pytest.mark.parametrize(
    ("local", "env", "flag", "expected"),
    [
        (None, None, False, True),
        (True, None, False, True),
        (False, None, False, False),
        (None, "true", False, True),
        (None, "false", False, False),
        (True, "false", False, True),
        (False, None, True, True),
        (None, "false", True, True),
    ],
)
def test_nonrepo_gitignore_config_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    local: bool | None,
    env: str | None,
    flag: bool,
    expected: bool,
) -> None:
    for key in list(os.environ):
        if key.startswith("CHUNKHOUND_"):
            monkeypatch.delenv(key)

    if local is not None:
        (tmp_path / ".chunkhound.json").write_text(
            json.dumps({"indexing": {"workspace_gitignore_nonrepo": local}})
        )
    if env is not None:
        monkeypatch.setenv("CHUNKHOUND_INDEXING__WORKSPACE_GITIGNORE_NONREPO", env)

    parser = argparse.ArgumentParser()
    IndexingConfig.add_cli_arguments(parser)
    args = parser.parse_args(["--nonrepo-gitignore"] if flag else [])
    config = Config(args=args, target_dir=tmp_path, skip_layers={"global"})

    assert config.indexing.workspace_gitignore_nonrepo is expected
