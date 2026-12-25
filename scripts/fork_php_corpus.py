#!/usr/bin/env python3
"""Compare PHP parser output on pinned WordPress and Drupal checkouts."""

import argparse
import io
import json
import logging
import multiprocessing
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from itertools import repeat
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from chunkhound.core.types import FileId
    from chunkhound.interfaces.language_parser import LanguageParser


@dataclass(frozen=True)
class Project:
    """Identify a pinned public checkout."""

    name: str
    url: str
    revision: str


PROJECTS = (
    Project(
        "WordPress",
        "https://github.com/WordPress/WordPress.git",
        "911ec97ba04253128a0d7c90a0dad65341a33ca4",
    ),
    Project(
        "Drupal",
        "https://github.com/drupal/drupal.git",
        "5031f98abb273d778870de213c2f47666f893e53",
    ),
)
SCRIPT = Path(__file__).resolve()
ROOT = SCRIPT.parents[1]
GIT_TIMEOUT = 300
WORKER_TIMEOUT = 1800
# Drupal generates this file. It repeats one name and takes over 10 minutes
# per version to parse.
EXCLUDED_PHP_PATHS = {"core/.phpstan-baseline.php"}
LINE_NAME = re.compile(r"_line_\d+")
PART_SUFFIX = re.compile(r"(?:_part\d+)+$")
FIRST_PART = re.compile(r"(?:_part1)+")
USE_TARGETS = re.compile(
    r"(?:^|(?<=;))\s*use\s+(function\s+|const\s+)?([^;{(]+?)"
    r"(?:\{([^}]*)\})?\s*;",
    re.MULTILINE,
)
INCLUDE_TARGET = re.compile(r"\b(?:require|include)(?:_once)?\b\s*([^;]+)")


@dataclass(frozen=True)
class Snapshot:
    """Pair a parser source tree with the files it should read."""

    source: Path
    project: Path


@dataclass
class FileResult:
    """Keep the comparable output or the error for one file."""

    error: str | None = None
    chunks: int = 0
    symbols: dict[str, list[str]] = field(default_factory=dict)
    imports: list[str] = field(default_factory=list)


class CorpusError(RuntimeError):
    """Describe a failed comparison with a diagnostic safe to print."""


_php_parser: LanguageParser
_file_id: FileId


def git(
    repo: Path, command: str, *args: str, allow_failure: bool = False
) -> subprocess.CompletedProcess[bytes]:
    """Run Git with checkout hooks disabled and keep its output private."""
    try:
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-C", str(repo), command, *args],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            check=False,
            timeout=GIT_TIMEOUT,
        )
    except subprocess.TimeoutExpired as error:
        raise CorpusError(f"git {command}: no answer within {GIT_TIMEOUT} s") from error
    except OSError as error:
        raise CorpusError(f"git {command}: could not start") from error
    if result.returncode and not allow_failure:
        raise CorpusError(f"git {command}: exit {result.returncode}")
    return result


def resolve_base(parser: argparse.ArgumentParser, ref: str | None) -> str:
    """Resolve the requested baseline before accessing the corpus cache."""
    if ref is None:
        return git(ROOT, "merge-base", "HEAD", "origin/main").stdout.decode().strip()
    result = git(
        ROOT,
        "rev-parse",
        "--verify",
        "--end-of-options",
        f"{ref}^{{commit}}",
        allow_failure=True,
    )
    if result.returncode:
        parser.error("--base must resolve to a commit")
    return result.stdout.decode().strip()


def checkout(project: Project, cache: Path) -> Path:
    """Reuse a complete checkout or publish it atomically after downloading."""
    destination = cache / f"{project.name}-{project.revision}"
    if destination.is_dir():
        return destination
    cache.mkdir(parents=True, exist_ok=True)
    print(f"Fetching {project.name} {project.revision}", file=sys.stderr)
    with tempfile.TemporaryDirectory(prefix="checkout-", dir=cache) as temp:
        stage = Path(temp)
        git(stage, "init", "--template=")
        git(stage, "fetch", "--depth", "1", project.url, project.revision)
        git(stage, "checkout", "--detach", "FETCH_HEAD")
        try:
            stage.rename(destination)
        except OSError:
            if not destination.is_dir():
                raise
    return destination


def php_files(project: Path) -> list[str]:
    """List regular PHP files without accepting an incomplete traversal."""

    def raise_walk_error(error: OSError) -> None:
        raise error

    files = []
    for directory, dirs, names in project.walk(on_error=raise_walk_error):
        dirs[:] = [name for name in dirs if name not in {".git", "tests"}]
        for name in names:
            path = directory / name
            if name.endswith(".php") and path.is_file(follow_symlinks=False):
                relative = path.relative_to(project).as_posix()
                if relative not in EXCLUDED_PHP_PATHS:
                    files.append(relative)
    return sorted(files)


def verify_source(source: Path) -> None:
    """Reject an import that fell back to the installed package."""
    import chunkhound

    origin = chunkhound.__file__
    if not origin or not Path(origin).resolve().is_relative_to(source.resolve()):
        raise CorpusError("chunkhound was not loaded from the requested source root")


def init_parser(source: Path) -> None:
    """Load exactly one parser in each pool process."""
    from loguru import logger

    logging.disable(logging.CRITICAL)
    logger.remove()
    logger.disable("chunkhound")
    verify_source(source)

    from chunkhound.core.types import FileId, Language
    from chunkhound.parsers.parser_factory import create_parser_for_language

    global _php_parser, _file_id
    _php_parser = create_parser_for_language(Language.PHP)
    _file_id = FileId(0)


def import_targets(code: str) -> list[str]:
    """Extract comparable targets without using line numbers or PHP execution."""
    code = re.sub(r"/\*.*?\*/", " ", code, flags=re.DOTALL)
    targets = []
    for default_kind, head, group in USE_TARGETS.findall(code):
        prefix = " ".join(head.split()) if group else ""
        for part in (group or head).split(","):
            target = " ".join(part.split())
            if not target:
                continue
            kind = default_kind.strip()
            if group and target.startswith(("function ", "const ")):
                kind, target = target.split(" ", 1)
            qualified = prefix + re.split(r"\s+as\s+", target, maxsplit=1)[0]
            use = f"use {kind}" if kind else "use"
            qualified = qualified.lstrip("\\")
            targets.append(f"{use} {qualified}")
    targets.extend(
        "include " + " ".join(expression.split())
        for expression in INCLUDE_TARGET.findall(code)
    )
    return targets


def stable_name(name: str) -> str:
    """Keep only position-independent names and count the first split part."""
    if not name or LINE_NAME.search(name):
        return ""
    suffix = PART_SUFFIX.search(name)
    if suffix is None:
        return name
    return name[: suffix.start()] if FIRST_PART.fullmatch(suffix[0]) else ""


def parse_file(project: Path, path: str) -> FileResult:
    """Record parse exceptions per file without hiding failures in normalization."""
    try:
        chunks = _php_parser.parse_file(project / path, _file_id)
    except Exception as error:
        return FileResult(error=f"{type(error).__name__}: {error}")

    result = FileResult(chunks=len(chunks))
    for chunk in chunks:
        kind = chunk.chunk_type.value
        for name in (chunk.metadata or {}).get("merged_from", [chunk.symbol]):
            if stable := stable_name(name):
                result.symbols.setdefault(kind, []).append(stable)
        if kind == "import":
            result.imports.extend(import_targets(chunk.code))
    return result


def worker(
    source: Path, project: Path, manifest: Path, output: Path, jobs: int
) -> None:
    """Write parse results from an isolated interpreter for one version."""
    verify_source(source)
    paths: list[str] = json.loads(manifest.read_text(encoding="utf-8"))
    with ProcessPoolExecutor(
        max_workers=jobs,
        mp_context=multiprocessing.get_context("spawn"),
        initializer=init_parser,
        initargs=(source,),
    ) as pool:
        parsed = pool.map(parse_file, repeat(project), paths, chunksize=8)
        results = {
            path: asdict(result) for path, result in zip(paths, parsed, strict=True)
        }
    output.write_text(json.dumps(results), encoding="utf-8")


def run_worker(
    snapshot: Snapshot, manifest: Path, label: str, jobs: int
) -> dict[str, FileResult]:
    """Run a worker with the requested package ahead of the editable install."""
    output = manifest.with_name(f"{label}.json")
    try:
        subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "_worker",
                str(snapshot.source),
                str(snapshot.project),
                str(manifest),
                str(output),
                str(jobs),
            ],
            env={**os.environ, "PYTHONPATH": str(snapshot.source)},
            stdout=subprocess.DEVNULL,
            check=True,
            timeout=WORKER_TIMEOUT,
        )
    except subprocess.CalledProcessError as error:
        raise CorpusError(f"{label} worker: exit {error.returncode}") from error
    except subprocess.TimeoutExpired as error:
        raise CorpusError(
            f"{label} worker: no answer within {WORKER_TIMEOUT} s"
        ) from error
    data = json.loads(output.read_text(encoding="utf-8"))
    return {path: FileResult(**result) for path, result in data.items()}


def display(text: str) -> str:
    """Escape control characters from untrusted names and messages."""
    return "".join(char if char.isprintable() else ascii(char)[1:-1] for char in text)


def report_names(
    heading: str,
    before: dict[str, FileResult],
    after: dict[str, FileResult],
    *,
    imports: bool = False,
) -> bool:
    """Report one side of the multiset difference, grouped by type."""
    changes: dict[str, Counter[tuple[str, str]]] = defaultdict(Counter)
    for path, old in before.items():
        new = after[path]
        old_names = {"import": old.imports} if imports else old.symbols
        new_names = {"import": new.imports} if imports else new.symbols
        for kind, names in old_names.items():
            missing = Counter(names) - Counter(new_names.get(kind, []))
            if new.error is not None and missing:
                changes[kind][path, ""] = missing.total()
            elif missing:
                changes[kind].update({(path, name): n for name, n in missing.items()})

    if not changes:
        return False
    print(heading)
    for kind, entries in sorted(changes.items()):
        print(f"  {kind} ({entries.total()}):")
        for (path, name), count in sorted(entries.items()):
            if not name:
                noun = "name" if count == 1 else "names"
                label = f"{count} {noun} (parse failed in one version)"
            else:
                label = display(name)
                if count > 1:
                    label += f" (x{count})"
            print(f"    {display(path)}: {label}")
    return True


def report_project(
    name: str, before: dict[str, FileResult], after: dict[str, FileResult]
) -> int:
    """Report file and name changes and signal newly failing files."""
    noun = "file" if len(before) == 1 else "files"
    print(f"{name}: {len(before)} {noun}")
    failed, recovered, emptied = [], [], []
    for path, old in sorted(before.items()):
        new = after[path]
        if old.error is None and new.error is not None:
            failed.append(f"{display(path)}: {display(new.error)}")
        if old.error is not None and new.error is None:
            recovered.append(display(path))
        if old.chunks and new.error is None and not new.chunks:
            emptied.append(display(path))
    sections = (
        ("Newly failing files", failed),
        ("Files that no longer fail", recovered),
        ("Files that no longer have chunks", emptied),
    )
    for heading, lines in sections:
        if lines:
            print(f"{heading} ({len(lines)}):")
            for line in lines:
                print(f"  {line}")
    name_changes = (
        report_names("Lost symbols", before, after),
        report_names("Added symbols", after, before),
        report_names("Lost import targets", before, after, imports=True),
        report_names("Added import targets", after, before, imports=True),
    )
    if not any(lines for _, lines in sections) and not any(name_changes):
        print("no differences")
    return int(bool(failed))


def compare_project(
    name: str, before: Snapshot, after: Snapshot, paths: list[str], jobs: int
) -> int:
    """Parse the same file list concurrently and report a project comparison."""
    print(f"Parsing {name}: {len(paths)} files per version", file=sys.stderr)
    with tempfile.TemporaryDirectory(prefix="php-corpus-") as temp:
        manifest = Path(temp) / "files.json"
        manifest.write_text(json.dumps(paths), encoding="utf-8")
        with ThreadPoolExecutor(max_workers=2) as workers:
            old = workers.submit(
                run_worker, before, manifest, "base", max(1, jobs // 2)
            )
            new = workers.submit(
                run_worker, after, manifest, "working-tree", (jobs + 1) // 2
            )
            return report_project(name, old.result(), new.result())


def compare_corpus(base: str, cache: Path, jobs: int) -> int:
    """Compare the archived baseline and working tree on the pinned checkouts."""
    head = git(ROOT, "rev-parse", "--verify", "HEAD").stdout.decode().strip()
    print(f"Comparing {base} to working tree at {head}", file=sys.stderr)
    with tempfile.TemporaryDirectory(prefix="php-corpus-base-") as temp:
        source = Path(temp)
        archive = git(ROOT, "archive", base, "chunkhound").stdout
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(source, filter="data")
        status = 0
        for project in PROJECTS:
            directory = checkout(project, cache)
            status |= compare_project(
                project.name,
                Snapshot(source, directory),
                Snapshot(ROOT, directory),
                php_files(directory),
                jobs,
            )
    return status


def main() -> int:
    """Dispatch internal workers or run the maintainer comparison."""
    if sys.argv[1:2] == ["_worker"]:
        try:
            source, project, manifest, output = map(Path, sys.argv[2:6])
            worker(source, project, manifest, output, int(sys.argv[6]))
        except CorpusError as error:
            print(f"fork_php_corpus.py: {error}", file=sys.stderr)
            return 1
        except Exception as error:
            print(
                f"fork_php_corpus.py: worker failed ({type(error).__name__})",
                file=sys.stderr,
            )
            return 1
        return 0

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base", help="baseline commit (default: merge base of HEAD and origin/main)"
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=Path("~/.cache/chunkhound-php-corpus"),
        help="directory for pinned checkouts (default: %(default)s)",
    )
    default_jobs = max(1, (os.process_cpu_count() or 1) // 2)
    parser.add_argument(
        "--jobs",
        type=int,
        default=default_jobs,
        help="total parser processes, at least one per version (default: %(default)s)",
    )
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")
    sys.stdout.reconfigure(errors="backslashreplace")
    started = time.monotonic()
    try:
        base = resolve_base(parser, args.base)
        status = compare_corpus(base, args.cache_dir.expanduser().resolve(), args.jobs)
    except CorpusError as error:
        parser.exit(1, f"fork_php_corpus.py: {error}\n")
    except (OSError, tarfile.TarError, ValueError, RuntimeError) as error:
        parser.exit(
            1, f"fork_php_corpus.py: comparison failed ({type(error).__name__})\n"
        )
    print(f"Elapsed: {time.monotonic() - started:.1f} s", file=sys.stderr)
    return status


if __name__ == "__main__":
    sys.exit(main())
