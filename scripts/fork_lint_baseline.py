"""Check or update the fork's Ruff and mypy baselines."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
LINT_PATHS = ("chunkhound", "brand", "tests/debug")
VERSION = Path("chunkhound/_version.py")
LISTS = {
    "ruff": "scripts/fork_baseline_ruff.txt",
    "mypy": "scripts/fork_baseline_mypy.txt",
}
UPDATE_COMMAND = "uv run --no-sync python scripts/fork_lint_baseline.py update"
UPSTREAM_URL = "https://github.com/chunkhound/chunkhound.git"
TOOL_TIMEOUT = 180
GIT_TIMEOUT = 120
MYPY_BASELINE_OPTIONS = (
    "--sort-baseline",
    "--hide-stats",
    "--no-colors",
    "--ignore-categories",
    "note",
)
# What: mypy's final error tally. Why: extract the count across singular and
# plural summaries. Example: "Found 1 error in 1 file (checked 2 source files)".
MYPY_ERROR_SUMMARY = re.compile(
    r"""Found\ (?P<count>[0-9]+)\ errors?\ in\ .+""", re.VERBOSE
)
# What: a raw mypy error with its location. Why: distinguish severity from words
# in notes or summaries. Example: 'chunkhound/store.py:7: error: Missing return'.
MYPY_ERROR_LINE = re.compile(
    r"""^.+\.pyi? : [0-9]+ : (?: [0-9]+ : )? \ error:\ """, re.VERBOSE
)


class CheckError(Exception):
    """Explain why a check or update could not be completed."""


def run_tool(
    root: Path, tool: str, *args: str, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Run the installed tool against the selected tree."""
    try:
        return subprocess.run(
            [sys.executable, "-m", tool, *args],
            cwd=root,
            input=stdin,
            capture_output=True,
            encoding="utf-8",
            check=False,
            timeout=TOOL_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise CheckError(f"{tool}: no answer within {TOOL_TIMEOUT} s") from None
    except (OSError, UnicodeError):
        raise CheckError(f"{tool}: could not run or read tool output") from None


def tool_failure(
    label: str, result: subprocess.CompletedProcess[str], reason: str = ""
) -> CheckError:
    """Keep the tool's diagnostics separate from the command failure message."""
    if result.stderr:
        print(result.stderr, file=sys.stderr, end="")
    message = f"{label}: exit {result.returncode}"
    if reason:
        message += f" ({reason})"
    return CheckError(message)


def check_format(root: Path, *, fix: bool = False) -> None:
    """Require consistent formatting before storing source lines in a baseline."""
    flags = () if fix else ("--check",)
    result = run_tool(root, "ruff", "format", *flags, "chunkhound")
    if result.returncode:
        if result.stdout:
            print(result.stdout, file=sys.stderr, end="")
        raise tool_failure("ruff format" if fix else "ruff format --check", result)


def entries(text: str) -> Counter[str]:
    """Read baseline records without treating Unicode separators as newlines."""
    return Counter(line for line in text.split("\n") if line)


def write_entries(path: Path, baseline: Counter[str]) -> None:
    """Write stable, sorted records, retaining duplicate occurrences."""
    path.write_text(
        "".join(f"{line}\n" for line in sorted(baseline.elements())),
        encoding="utf-8",
        newline="\n",
    )


@dataclass(frozen=True)
class RuffFinding:
    """Keep a source location alongside a line-independent identity."""

    key: str
    display: str


@dataclass(frozen=True)
class RuffDiagnostics:
    """Retain Ruff findings for both comparison and reporting."""

    entries: Counter[str]
    findings: list[RuffFinding]

    def new_lines(self, _root: Path, allowed: Counter[str]) -> list[str]:
        """Name each finding not covered by an allowed occurrence."""
        remaining = allowed.copy()
        lines = []
        for finding in self.findings:
            if remaining[finding.key]:
                remaining[finding.key] -= 1
            else:
                lines.append(finding.display)
        return lines


def ruff_findings(root: Path, output: str) -> list[RuffFinding]:
    """Identify Ruff findings by their source text instead of line number."""
    diagnostics = json.loads(output)
    if not isinstance(diagnostics, list):
        raise ValueError("expected a JSON list")
    sources: dict[Path, list[str]] = {}
    findings = []
    for diagnostic in diagnostics:
        code = diagnostic.get("code")
        path = Path(diagnostic["filename"]).resolve()
        relative = path.relative_to(root).as_posix()
        row = diagnostic["location"]["row"]
        message = diagnostic["message"]
        if not code or code in {"invalid-syntax", "E902"}:
            raise CheckError(f"{relative}:{row}: {code or 'missing code'} {message}")
        if not isinstance(code, str) or not isinstance(message, str) or row < 1:
            raise ValueError("invalid Ruff diagnostic")
        if path not in sources:
            sources[path] = path.read_text(encoding="utf-8").split("\n")
        source = sources[path][row - 1].strip()
        rule = code if code == "E501" else f"{code} {message}"
        findings.append(
            RuffFinding(
                f"{relative}: {rule} | {source}", f"{relative}:{row}: {code} {message}"
            )
        )
    return findings


def collect_ruff(root: Path, *, upstream: bool) -> RuffDiagnostics:
    """Collect Ruff diagnostics and reject incomplete output."""
    paths = [path for path in LINT_PATHS if not upstream or (root / path).exists()]
    result = run_tool(
        root, "ruff", "check", "--no-cache", "--output-format", "json", *paths
    )
    if result.returncode not in (0, 1):
        raise tool_failure("ruff check", result)
    try:
        findings = ruff_findings(root, result.stdout)
    except CheckError as error:
        raise tool_failure("ruff check", result, str(error)) from None
    except (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError):
        raise tool_failure("ruff check", result, "invalid diagnostics") from None
    if bool(findings) != (result.returncode == 1):
        raise tool_failure("ruff check", result, "exit status and error count disagree")
    return RuffDiagnostics(Counter(finding.key for finding in findings), findings)


@dataclass(frozen=True)
class MypyDiagnostics:
    """Retain mypy's original output alongside the normalized entries."""

    entries: Counter[str]
    output: str

    def new_lines(self, root: Path, allowed: Counter[str]) -> list[str]:
        """Recover original mypy lines using the same normalization as collection."""
        count = (self.entries - allowed).total()
        if not count:
            return []
        with TemporaryDirectory() as temp:
            path = Path(temp) / "baseline.txt"
            write_entries(path, self.entries & allowed)
            result = run_tool(
                root,
                "mypy_baseline",
                "filter",
                *MYPY_BASELINE_OPTIONS,
                "--baseline-path",
                str(path),
                stdin=self.output,
            )
        lines = [
            line for line in result.stdout.split("\n") if MYPY_ERROR_LINE.match(line)
        ]
        if result.returncode != min(count, 100) or len(lines) != count:
            raise tool_failure("mypy_baseline filter", result, "unexpected diagnostics")
        return lines


def collect_mypy(root: Path) -> MypyDiagnostics:
    """Normalize mypy output and make sure no errors disappear in translation."""
    if not (root / VERSION).is_file():
        raise CheckError(f"Missing {VERSION.as_posix()}; run uv sync --locked")
    result = run_tool(
        root,
        "mypy",
        "--platform",
        "linux",
        "--no-color-output",
        "--no-pretty",
        "--cache-dir",
        ".mypy_cache/fork-baseline",
        "chunkhound",
    )
    if result.returncode not in (0, 1):
        raise tool_failure("mypy", result)
    summary = result.stdout.rstrip("\n").rpartition("\n")[2]
    match = MYPY_ERROR_SUMMARY.fullmatch(summary)
    if result.returncode == 1 and match and int(match["count"]) > 0:
        expected = int(match["count"])
    elif result.returncode == 0 and summary.startswith("Success: no issues found in "):
        expected = 0
    else:
        raise tool_failure("mypy", result, "exit status and summary disagree")
    with TemporaryDirectory() as temp:
        path = Path(temp) / "baseline.txt"
        synced = run_tool(
            root,
            "mypy_baseline",
            "sync",
            *MYPY_BASELINE_OPTIONS,
            "--baseline-path",
            str(path),
            stdin=result.stdout,
        )
        if synced.returncode:
            raise tool_failure("mypy_baseline sync", synced)
        if not path.is_file():
            raise tool_failure("mypy_baseline sync", synced, "baseline not produced")
        baseline = entries(path.read_text(encoding="utf-8"))
    if baseline.total() != expected:
        raise tool_failure("mypy", result, "summary and normalized error count disagree")
    return MypyDiagnostics(baseline, result.stdout)


def collect(
    root: Path, *, upstream: bool = False
) -> dict[str, RuffDiagnostics | MypyDiagnostics]:
    """Run both diagnostic tools even when one fails."""
    diagnostics: dict[str, RuffDiagnostics | MypyDiagnostics] = {}
    for name in LISTS:
        try:
            if name == "ruff":
                diagnostics[name] = collect_ruff(root, upstream=upstream)
            else:
                diagnostics[name] = collect_mypy(root)
        except (CheckError, OSError, UnicodeError) as error:
            report(error)
    return diagnostics


def git(
    root: Path,
    *args: str,
    env: dict[str, str] | None = None,
    allowed: tuple[int, ...] = (0,),
) -> subprocess.CompletedProcess[str]:
    """Read repository state or export a tree without touching its worktree."""
    label = f"git {args[0]}"
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=root,
            env=env,
            capture_output=True,
            encoding="utf-8",
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise CheckError(f"{label}: no answer within {GIT_TIMEOUT} s") from None
    except (OSError, UnicodeError):
        raise CheckError(f"{label}: could not run or read command output") from None
    if result.returncode not in allowed:
        raise CheckError(f"{label}: exit {result.returncode}")
    return result


def growth_base(root: Path, event: str, merge_group_base: str) -> str | None:
    """Use the tested merge commit's first parent or the merge queue's base."""
    if event in {"schedule", "workflow_dispatch"}:
        print(f"Skipping baseline growth check for {event} (no base).")
        return None
    if event == "pull_request":
        if git(root, "rev-parse", "--verify", "-q", "HEAD^2", allowed=(0, 1)).returncode:
            raise CheckError("pull_request requires a merge commit with a second parent")
        revision = "HEAD^1"
    elif event == "merge_group":
        if not merge_group_base:
            raise CheckError("merge_group requires a base SHA")
        revision = merge_group_base
    else:
        raise CheckError(f"Unknown event: {event}")
    base = git(
        root,
        "rev-parse",
        "--verify",
        "-q",
        "--end-of-options",
        f"{revision}^{{commit}}",
        allowed=(0, 1),
    )
    if base.returncode:
        raise CheckError(f"Cannot read {event} base commit")
    return base.stdout.strip()


def check_growth(root: Path, event: str, merge_group_base: str) -> bool:
    """Reject committed baseline additions unless new upstream history came in."""
    base = growth_base(root, event, merge_group_base)
    if base is None:
        return True
    added = Counter[str]()
    for path in LISTS.values():
        head = entries(git(root, "cat-file", "blob", f"HEAD:{path}").stdout)
        if git(root, "ls-tree", base, "--", path).stdout:
            old = entries(git(root, "cat-file", "blob", f"{base}:{path}").stdout)
            added.update(head - old)
    if not added:
        return True
    name_entries("Added baseline entry", added)
    git(root, "fetch", "--no-tags", UPSTREAM_URL, "refs/heads/main")
    total = int(git(root, "rev-list", "--count", f"{base}..HEAD").stdout)
    fork_only = int(
        git(root, "rev-list", "--count", "HEAD", f"^{base}", "^FETCH_HEAD").stdout
    )
    if total > fork_only:
        print("Baseline growth allowed: this run brings in new upstream commits.")
        return True
    report(CheckError("Baseline growth without new upstream commits is not allowed"))
    return False


def upstream_diagnostics(
    root: Path, revision: str
) -> dict[str, RuffDiagnostics | MypyDiagnostics]:
    """Collect diagnostics from a formatted copy of an already merged commit."""
    commit = git(
        root, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"
    ).stdout.strip()
    ancestry = git(root, "merge-base", "--is-ancestor", commit, "HEAD", allowed=(0, 1))
    if ancestry.returncode:
        raise CheckError("The upstream commit must be an ancestor of HEAD")
    with TemporaryDirectory() as temp:
        scratch = Path(temp).resolve()
        tree = scratch / "tree"
        tree.mkdir()
        env = {**os.environ, "GIT_INDEX_FILE": str(scratch / "index")}
        git(root, "read-tree", commit, env=env)
        git(root, "checkout-index", "-a", f"--prefix={tree.as_posix()}/", env=env)
        shutil.copyfile(root / "pyproject.toml", tree / "pyproject.toml")
        shutil.copyfile(root / VERSION, tree / VERSION)
        check_format(tree, fix=True)
        return collect(tree, upstream=True)


def report(error: Exception) -> None:
    """Emit one contextual diagnostic at the command boundary."""
    print(f"fork_lint_baseline.py: {error}", file=sys.stderr)


def name_entries(label: str, baseline: Counter[str]) -> None:
    """Print every affected baseline occurrence in stable order."""
    for entry in sorted(baseline.elements()):
        print(f"{label}: {entry}")


def read_baseline(root: Path, path: str) -> Counter[str]:
    """Read a stored baseline without silently treating it as empty if absent."""
    try:
        return entries((root / path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CheckError(f"Missing baseline: {path}; run {UPDATE_COMMAND}") from None


def check_list(
    root: Path, path: str, current: RuffDiagnostics | MypyDiagnostics | None
) -> bool:
    """Compare a committed baseline with the current diagnostics."""
    old = read_baseline(root, path)
    if current is None:
        return False
    obsolete = old - current.entries
    name_entries("Obsolete baseline entry", obsolete)
    for line in current.new_lines(root, old):
        print(f"New error: {line}")
    if obsolete:
        print(f"Remove obsolete entries with {UPDATE_COMMAND}")
    return old == current.entries


def check(root: Path, event: str | None, merge_group_base: str) -> bool:
    """Run format, diagnostic and growth checks without masking other failures."""
    passed = True
    try:
        check_format(root)
    except CheckError as error:
        report(error)
        passed = False
    diagnostics = collect(root)
    for name, path in LISTS.items():
        try:
            passed = check_list(root, path, diagnostics.get(name)) and passed
        except (CheckError, OSError, UnicodeError) as error:
            report(error)
            passed = False
    if event is not None:
        try:
            passed = check_growth(root, event, merge_group_base) and passed
        except CheckError as error:
            report(CheckError(f"{event} baseline growth check: {error}"))
            passed = False
    return passed


def update(root: Path, upstream: str | None) -> bool:
    """Prune both baselines and admit only independently verified upstream errors."""
    check_format(root)
    diagnostics = collect(root)
    if len(diagnostics) != len(LISTS):
        return False
    upstream_errors = {}
    if upstream is not None:
        upstream_errors = upstream_diagnostics(root, upstream)
        if len(upstream_errors) != len(LISTS):
            return False

    updated_lists = {}
    pending = {}
    for name, path in LISTS.items():
        current = diagnostics[name]
        baseline = root / path
        try:
            old = entries(baseline.read_text(encoding="utf-8"))
        except FileNotFoundError:
            old = current.entries
        removed = old - current.entries
        updated = old & current.entries
        if upstream_errors:
            added = (current.entries - old) & (upstream_errors[name].entries - old)
            updated += added
            name_entries("Added upstream baseline entry", added)
        name_entries("Removed baseline entry", removed)
        updated_lists[baseline] = updated
        pending[name] = current.new_lines(root, updated)
    for baseline, updated in updated_lists.items():
        write_entries(baseline, updated)
    for lines in pending.values():
        for line in lines:
            print(f"New error: {line}")
    return not any(pending.values())


def main() -> int:
    """Run the requested operation and translate failures into CLI status."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check_parser = commands.add_parser("check")
    check_parser.add_argument("--event")
    check_parser.add_argument("--merge-group-base", default="")
    update_parser = commands.add_parser("update")
    update_parser.add_argument("--upstream", metavar="COMMIT")
    args = parser.parse_args()
    try:
        if args.command == "check":
            passed = check(ROOT, args.event, args.merge_group_base)
        else:
            passed = update(ROOT, args.upstream)
    except (CheckError, OSError, UnicodeError) as error:
        report(error)
        return 1
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
