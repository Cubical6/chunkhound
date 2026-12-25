"""Protect the shared site build during parallel test runs."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(sys.platform == "win32", reason="The fake tools use POSIX shell")
@pytest.mark.parametrize("target", ["tests/site", "tests"])
def test_site_tests_share_one_build(tmp_path: Path, target: str) -> None:
    root = Path(__file__).resolve().parents[2]
    (tmp_path / "tests" / "site").mkdir(parents=True)
    (tmp_path / "tests" / "helpers").mkdir()
    (tmp_path / "site" / "node_modules").mkdir(parents=True)
    shutil.copy2(root / "pyproject.toml", tmp_path)
    shutil.copy2(root / "tests" / "__init__.py", tmp_path / "tests")
    for source in (root / "tests" / "helpers").glob("*.py"):
        shutil.copy2(source, tmp_path / "tests" / "helpers")
    for source in (root / "tests" / "site").glob("*.py"):
        if not source.name.startswith("test_"):
            shutil.copy2(source, tmp_path / "tests" / "site")

    module = (
        "from pathlib import Path\n\n"
        "def test_first():\n"
        "    assert Path('site/dist/index.html').is_file()\n\n"
        "def test_second():\n"
        "    assert Path('site/dist/index.html').is_file()\n"
    )
    for name in ("test_first.py", "test_second.py"):
        (tmp_path / "tests" / "site" / name).write_text(module, encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tools = {
        "node": "echo v22.18.0\n",
        "uv": "exit 0\n",
        "npm": (
            "echo build >> build.log\nmkdir -p site/dist\ntouch site/dist/index.html\n"
        ),
    }
    for name, script in tools.items():
        executable = bin_dir / name
        executable.write_text(f"#!/bin/sh\n{script}", encoding="utf-8")
        executable.chmod(0o755)

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("PYTEST_", "CHUNKHOUND_")) and key != "PYTHONPATH"
    }
    env["PATH"] = os.pathsep.join((str(bin_dir), env.get("PATH", "")))
    env["CHUNKHOUND_REQUIRE_SITE"] = "1"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-n", "2", target],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "4 passed" in output and " skipped" not in output, output
    log = tmp_path / "build.log"
    assert log.exists(), output
    assert log.read_text(encoding="utf-8").splitlines() == ["build"], output
