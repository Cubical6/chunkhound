"""Exercise the corpus report with real PHP work in isolated interpreters."""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "fork_php_corpus.py"
_spec = importlib.util.spec_from_file_location("fork_php_corpus", SCRIPT)
assert _spec and _spec.loader
corpus = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = corpus
_spec.loader.exec_module(corpus)


def compare_fixtures(
    tmp_path: Path, before: dict[str, str], after: dict[str, str]
) -> int:
    """Run the maintainer comparison against two local sets of PHP files."""
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    for root, files in ((old_root, before), (new_root, after)):
        for path, code in files.items():
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(code, encoding="utf-8")
    return corpus.compare_project(
        "Fixture",
        corpus.Snapshot(ROOT, old_root),
        corpus.Snapshot(ROOT, new_root),
        sorted(before.keys() | after.keys()),
        jobs=1,
    )


def large_function(extra: str = "") -> str:
    """Supply a definition large enough to have no unsplit chunk."""
    statements = "    $count += strlen('abcdefghijklmnopqrstuvwxyz0123456789');\n" * 400
    return f"<?php\nfunction big() {{\n{extra}{statements}}}\n"


def test_reports_equal_total_swaps_and_duplicate_method_loss(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first_class = "class First {\n    function __construct() {}\n}\n"
    old_second = "class Second {\n    public function __construct() {}\n}\n"
    new_second = "class Second {\n    public function initialize() {}\n}\n"
    gap = "\n" * 8
    before = {
        "swap.php": (
            "<?php\nuse A\\One;\nuse function A\\{one, keep as original};\n"
            "require_once __DIR__ . '/one.php';\nclass Foo {}\n"
        ),
        "methods.php": f"<?php\n{first_class}{gap}{old_second}",
    }
    after = {
        "swap.php": (
            "<?php\nuse A\\Two;\nuse function A\\{two, keep as renamed};\n"
            "require_once __DIR__ . '/two.php';\nclass Bar {}\n"
        ),
        "methods.php": f"<?php\n{first_class}{gap}{new_second}",
    }

    assert compare_fixtures(tmp_path, before, after) == 0
    assert capsys.readouterr().out == (
        "Fixture: 2 files\n"
        "Lost symbols\n"
        "  class (1):\n"
        "    swap.php: Foo\n"
        "  method (1):\n"
        "    methods.php: __construct\n"
        "Added symbols\n"
        "  class (1):\n"
        "    swap.php: Bar\n"
        "  method (1):\n"
        "    methods.php: initialize\n"
        "Lost import targets\n"
        "  import (3):\n"
        "    swap.php: include __DIR__ . '/one.php'\n"
        "    swap.php: use A\\One\n"
        "    swap.php: use function A\\one\n"
        "Added import targets\n"
        "  import (3):\n"
        "    swap.php: include __DIR__ . '/two.php'\n"
        "    swap.php: use A\\Two\n"
        "    swap.php: use function A\\two\n"
    )


def test_reports_swapped_imports_after_same_line_semicolons(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = "<?php namespace App; use A\\One; use A\\Two; class Foo {}"
    new = "<?php namespace App; use A\\One; use A\\Three; class Foo {}"

    assert compare_fixtures(tmp_path, {"same.php": old}, {"same.php": new}) == 0
    assert capsys.readouterr().out == (
        "Fixture: 1 file\n"
        "Lost import targets\n"
        "  import (1):\n"
        "    same.php: use A\\Two\n"
        "Added import targets\n"
        "  import (1):\n"
        "    same.php: use A\\Three\n"
    )


def test_php_files_rejects_missing_directory(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        corpus.php_files(tmp_path / "missing")


def test_php_files_skips_only_the_generated_baseline_path(tmp_path: Path) -> None:
    for relative in (
        ".phpstan-baseline.php",
        "core/.other.php",
        "core/.phpstan-baseline.php",
        "core/regular.php",
        "other/core/.phpstan-baseline.php",
    ):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    assert corpus.php_files(tmp_path) == [
        ".phpstan-baseline.php",
        "core/.other.php",
        "core/regular.php",
        "other/core/.phpstan-baseline.php",
    ]


def test_ignores_line_moves_and_resplits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    moved = (
        "<?php\nnamespace App\\X;\n"
        "use A\\One, A\\Two as Alias;\n"
        "use function A\\{one, two as three};\n"
        "require_once __DIR__ . '/a.php';\n"
        "function moved() {}\n"
    )
    extra = f"    $count += strlen('{'a' * 300}');\n"
    before = {"moved.php": moved, "resplit.php": large_function()}
    after = {"moved.php": "\n\n\n" + moved, "resplit.php": large_function(extra)}

    assert compare_fixtures(tmp_path, before, after) == 0
    assert capsys.readouterr().out == "Fixture: 2 files\nno differences\n"


def test_lost_large_function_is_reported_once_and_is_not_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = {"large.php": large_function()}
    after = {"large.php": ""}

    assert compare_fixtures(tmp_path, before, after) == 0
    assert capsys.readouterr().out == (
        "Fixture: 1 file\n"
        "Files that no longer have chunks (1):\n"
        "  large.php\n"
        "Lost symbols\n"
        "  function (1):\n"
        "    large.php: big\n"
    )


def test_new_parse_failure_is_an_error_and_hides_name_details(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = {"nested/lost.php": "<?php\nuse A\\Hidden;\nfunction hidden() {}\n"}
    after = {"recovered.php": "<?php\nfunction restored() {}\n"}

    assert compare_fixtures(tmp_path, before, after) == 1
    report = capsys.readouterr().out
    assert "Newly failing files (1):\n  nested/lost.php: FileNotFoundError:" in report
    assert "Files that no longer fail (1):\n  recovered.php\n" in report
    assert report.count("1 name (parse failed in one version)") == 3
    assert "Hidden" not in report
    assert "hidden" not in report
    assert "restored" not in report


def test_worker_rejects_chunkhound_from_outside_source_root(tmp_path: Path) -> None:
    unexpected = tmp_path / "unexpected-source"
    unexpected.mkdir()
    manifest = tmp_path / "files.json"
    manifest.write_text("[]", encoding="utf-8")
    output = tmp_path / "output.json"

    worker = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "_worker",
            str(unexpected),
            str(tmp_path),
            str(manifest),
            str(output),
            "1",
        ],
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert worker.returncode == 1
    assert "chunkhound was not loaded from the requested source root" in worker.stderr
    assert not output.exists()


def test_failed_worker_stderr_is_visible_but_stdout_is_suppressed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    script = tmp_path / "failed_worker.py"
    script.write_text(
        'import sys\nprint("worker stdout")\n'
        'print("worker failure reason", file=sys.stderr)\nsys.exit(1)\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(corpus, "SCRIPT", script)

    with pytest.raises(corpus.CorpusError, match="base worker: exit 1"):
        corpus.run_worker(
            corpus.Snapshot(ROOT, tmp_path), tmp_path / "files.json", "base", 1
        )
    captured = capfd.readouterr()
    # The child process writes the platform's line ending: "\r\n" on Windows.
    assert captured.err in ("worker failure reason\n", "worker failure reason\r\n")
    assert captured.out == ""


@pytest.mark.parametrize(
    ("args", "diagnostic"),
    [
        (["--base=--not-a-ref"], "--base must resolve to a commit"),
        (["--jobs", "0"], "--jobs must be at least 1"),
        (["--jobs", "many"], "invalid int value"),
    ],
    ids=["invalid-base", "jobs-below-one", "jobs-not-a-number"],
)
def test_cli_rejects_invalid_input_before_fetching(
    tmp_path: Path, args: list[str], diagnostic: str
) -> None:
    cache = tmp_path / "cache"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--cache-dir", str(cache), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 2
    assert diagnostic in result.stderr
    assert "Traceback" not in result.stderr
    assert not cache.exists()
