"""Git-backed discovery helpers.

Enumerate files using `git ls-files` for speed and exact ignore semantics,
then apply ChunkHound include/exclude filters.

Design notes:
- We shell once per repo root (tracked + untracked non-ignored via
  --others --exclude-standard).
- We NUL-delimit (-z) to avoid issues with spaces and special chars.
- For non-repo directories, callers should fall back to the Python traversal.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from pathlib import Path
from re import Pattern
from typing import TYPE_CHECKING

from loguru import logger

from chunkhound.utils.file_patterns import (
    _heavy_dirs_to_skip,
    should_exclude_path,
    should_include_file,
)
from chunkhound.utils.git_safe import GitCommandError, run_git

if TYPE_CHECKING:
    from chunkhound.utils.rust_ignore_matcher import RustIgnoreMatcher


class GitIgnoreAdmission:
    """Check native ignore rules for additions to the legacy Git listing."""

    def __init__(
        self,
        root: Path,
        includes: list[str],
        config_excludes: list[str],
        hard_excludes: list[str],
        db_excludes: list[str],
        backend: str,
        sources: list[str],
        workspace_overlay: bool,
    ) -> None:
        """Prepare the inputs without building matchers for unneeded checks."""
        self.root = root
        self.config_excludes = config_excludes
        self.hard_excludes = hard_excludes
        self.backend = backend
        self.sources = sources
        self.workspace_overlay = workspace_overlay
        self.heavy_dirs = set(_heavy_dirs_to_skip(includes))
        self.db_path = root / db_excludes[0] if db_excludes else None
        self.db_is_dir = len(db_excludes) > 1
        self.cache: dict[str, Pattern[str]] = {}
        self.failed = False
        self._full_matcher: RustIgnoreMatcher | None = None
        self._positive_matcher: RustIgnoreMatcher | None = None

    def admits(self, path: Path) -> bool:
        """Admit a file only if neither it nor its parents are ignored."""
        if self.failed:
            return False
        try:
            if self._full_matcher is None:
                self._full_matcher = self._build_matcher(self.config_excludes)
            matcher = self._full_matcher
            return matcher.matches(path) is None and all(
                parent.name not in self.heavy_dirs
                and matcher.matches(parent, is_dir=True) is None
                for parent in path.parents
                if parent != self.root and parent.is_relative_to(self.root)
            )
        except Exception as error:
            self._record_failure(error)
            return False

    def reincludes(self, path: Path) -> bool:
        """Require a config negation to change the native verdict."""
        if self.failed or self._hard_excludes(path):
            return False
        try:
            if self._positive_matcher is None:
                positives = [p for p in self.config_excludes if not p.startswith("!")]
                self._positive_matcher = self._build_matcher(positives)
            excluded_without_negations = (
                self._positive_matcher.matches(path) is not None
            )
        except Exception as error:
            self._record_failure(error)
            return False
        return excluded_without_negations and self.admits(path)

    def _record_failure(self, error: Exception) -> None:
        """Prevent further additions when the native verdict cannot be evaluated."""
        self.failed = True
        logger.debug("Git discovery could not evaluate native ignore rules: {}", error)

    def _hard_excludes(self, path: Path) -> bool:
        """Enforce exclusions that a config negation cannot override."""
        if self.db_path is not None:
            if self.db_is_dir:
                if path.is_relative_to(self.db_path):
                    return True
            elif path.parent == self.db_path.parent and path.name in (
                self.db_path.name,
                f"{self.db_path.name}.wal",
                f"{self.db_path.name}.root.json",
            ):
                return True
        if self.heavy_dirs.intersection(path.relative_to(self.root).parts[:-1]):
            return True
        return should_exclude_path(path, self.root, self.hard_excludes, self.cache)

    def _build_matcher(self, excludes: list[str]) -> RustIgnoreMatcher:
        """Build the native policy with the specified config rules."""
        from chunkhound.utils.ignore_engine import build_repo_aware_ignore_engine

        return build_repo_aware_ignore_engine(
            self.root,
            self.sources,
            excludes,
            backend=self.backend,
            workspace_root_only_gitignore=self.workspace_overlay,
        )


def build_git_pathspecs(
    rel_prefix: str | None, include_patterns: Sequence[str]
) -> list[str]:
    """Build a minimal set of Git :(glob) pathspecs from CH include patterns.

    We only push down simple, lossless patterns:
      - file extensions (e.g., **/*.py)
      - exact basenames (e.g., **/Makefile)
    Complex patterns (character classes, alternations, etc.) are ignored.
    Callers must only use the result when the include set has no complex patterns.
    """
    # Import summarizer lazily to avoid cycles
    from chunkhound.utils.file_patterns import (
        summarize_include_patterns,
    )

    rel = (rel_prefix or "").strip("/")
    exts, names, _complex = summarize_include_patterns(list(include_patterns))
    specs: list[str] = []

    def add(p: str) -> None:
        specs.append(f":(glob){p}")

    # Extensions → **/*.<ext>
    for ext in sorted(exts):
        if rel:
            add(f"{rel}/**/*{ext}")
        else:
            add(f"**/*{ext}")

    # Exact basenames → **/<name>
    for nm in sorted(names):
        if rel:
            add(f"{rel}/**/{nm}")
        else:
            add(f"**/{nm}")

    return specs


def _run_git_ls_files(
    repo_root: Path, pathspecs: list[str] | None = None
) -> tuple[list[str], int, int, bool]:
    """Return repo-relative tracked and untracked non-ignored paths.

    The fourth element is True when any `git ls-files` invocation failed: the
    listing is then incomplete, and callers must not treat the missing paths
    as deleted. """
    repo_root = repo_root.resolve()
    # Tracked files
    tracked = []
    tracked_failed = False
    try:
        args = ["-C", str(repo_root), "ls-files", "-z"]
        if pathspecs:
            args += ["--", *pathspecs]
        res = run_git(args, cwd=repo_root, timeout_s=None)
        if res.returncode != 0:
            logger.debug(
                f"git ls-files failed (rc={res.returncode}): {res.stderr.strip()}"
            )
            tracked = []
            tracked_failed = True
        else:
            tracked = [p for p in (res.stdout or "").split("\x00") if p]
    except GitCommandError as e:
        logger.debug(f"git ls-files tracked error: {e}")
        tracked = []
        tracked_failed = True
    # Untracked, non-ignored (exclude-standard honors .gitignore + core excludes)
    others = []
    others_failed = False
    try:
        args = [
            "-C",
            str(repo_root),
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
        ]
        if pathspecs:
            args += ["--", *pathspecs]
        res = run_git(args, cwd=repo_root, timeout_s=None)
        if res.returncode != 0:
            logger.debug(
                "git ls-files others failed (rc={}): {}",
                res.returncode,
                res.stderr.strip(),
            )
            others = []
            others_failed = True
        else:
            others = [p for p in (res.stdout or "").split("\x00") if p]
    except GitCommandError as e:
        logger.debug(f"git ls-files others error: {e}")
        others = []
        others_failed = True
    # Deduplicate while preserving order (tracked typically first)
    seen = set()
    merged: list[str] = []
    for p in tracked + others:
        if p not in seen:
            seen.add(p)
            merged.append(p)
    return merged, len(tracked), len(others), (tracked_failed or others_failed)


def list_repo_files_via_git(
    repo_root: Path,
    start_dir: Path,
    include_patterns: Sequence[str],
    config_excludes: Sequence[str] | None = None,
    pushdown: bool | None = None,
    filter_root: Path | None = None,
    *,
    reincludes: Callable[[Path], bool] | None = None,
    require_reinclude: bool = False,
) -> tuple[list[Path], dict]:
    """Enumerate files under start_dir (inside repo_root) using git ls-files.

    - repo_root: absolute path to the Git working tree root.
    - start_dir: directory being indexed; must be repo_root or a subdirectory.
    - include_patterns: ChunkHound include globs.
    - config_excludes: ChunkHound config/default excludes (applied after git results).
    - reincludes: optional check for a path rejected by the legacy filters.
    - require_reinclude: apply that check even to paths the legacy filters admit,
      when the legacy scan never listed this repository at all.
    """
    repo_root = repo_root.resolve()
    start_dir = start_dir.resolve()
    rel_prefix: str | None = None
    try:
        rel_prefix = start_dir.relative_to(repo_root).as_posix()
        if rel_prefix in (".", ""):
            rel_prefix = None
    except Exception:
        # start_dir may be the repo_root itself, or outside; if outside we return empty
        if start_dir != repo_root:
            return []
        rel_prefix = None

    # Decide pushdown from env if not provided
    if pushdown is None:
        try:
            v = os.environ.get("CHUNKHOUND_INDEXING__GIT_PATHSPEC_PUSHDOWN", "")
            pushdown = v.strip() != "0"
        except Exception:
            pushdown = True

    # Subtree restriction is included via rel_prefix. Build additional :(glob)
    # pathspecs from includes.
    pathspecs: list[str] | None = None
    capped = False
    if pushdown:
        try:
            from chunkhound.utils.file_patterns import (
                summarize_include_patterns,
            )

            _exts, _names, has_complex = summarize_include_patterns(
                list(include_patterns)
            )
            specs = (
                [] if has_complex else build_git_pathspecs(rel_prefix, include_patterns)
            )
            # Apply CAP to avoid excessive number of :(glob) specs
            cap_env = os.environ.get("CHUNKHOUND_INDEXING__GIT_PATHSPEC_CAP", "")
            try:
                cap = int(cap_env) if cap_env.strip() else 128
                if cap < 1:
                    cap = 128
            except Exception:
                cap = 128
            if specs and len(specs) > cap:
                # Fallback to subtree-only restriction to guarantee correctness
                pathspecs = [rel_prefix] if rel_prefix else None
                capped = True
            else:
                # If we produced any specs, use them; otherwise fall back to
                # plain subtree pathspec.
                if specs:
                    pathspecs = specs
                elif rel_prefix:
                    pathspecs = [rel_prefix]
        except Exception:
            # Fallback to subtree only on any error
            pathspecs = [rel_prefix] if rel_prefix else None
    else:
        pathspecs = [rel_prefix] if rel_prefix else None

    rel_paths, rows_tracked, rows_others, ls_failed = _run_git_ls_files(
        repo_root, pathspecs or None
    )
    if rel_prefix:
        rel_prefix_slash = rel_prefix + "/"
        rel_paths = [
            p for p in rel_paths if p == rel_prefix or p.startswith(rel_prefix_slash)
        ]

    # Assume caller provides patterns already normalized where needed
    norm_includes = list(include_patterns)
    flat_excludes = list(config_excludes or ())
    out: list[Path] = []
    legacy_matches = 0
    pcache: dict[str, Pattern[str]] = {}
    # Evaluate includes/excludes relative to filter_root when provided;
    # otherwise start_dir.
    # Don't resolve symlinks for filter base - use logical path for worktree support
    base_for_filters = filter_root or start_dir

    for rel in rel_paths:
        # Don't resolve symlinks - use logical path for worktree support
        abs_path = repo_root / rel
        # Filter to files that still exist as files (follows symlink for
        # existence check only).
        try:
            if not abs_path.is_file():
                continue
        except Exception:
            continue

        # Apply ChunkHound config/default excludes on top of Git results
        excluded = bool(flat_excludes) and should_exclude_path(
            abs_path, base_for_filters, flat_excludes, pcache
        )
        needs_reinclude = excluded or require_reinclude
        if needs_reinclude and reincludes is None:
            continue
        if not should_include_file(abs_path, base_for_filters, norm_includes, pcache):
            continue
        if needs_reinclude and not (reincludes and reincludes(abs_path)):
            continue
        if not needs_reinclude:
            legacy_matches += 1
        out.append(abs_path)

    stats = {
        "git_rows_tracked": int(rows_tracked),
        "git_rows_others": int(rows_others),
        "git_rows_total": int(rows_tracked + rows_others),
        "git_pathspecs": int(len(pathspecs)) if pathspecs is not None else 0,
        "git_pushdown": bool(pushdown),
        "git_legacy_matches": legacy_matches,
        # True when `git ls-files` errored: the listing is partial, so the
        # caller must not treat absent paths as deleted rows.
        "git_ls_failed": bool(ls_failed),
    }
    # Optionally surface whether CAP fallback was applied (best-effort)
    if capped:
        stats["git_pathspecs_capped"] = True
    return out, stats


__all__ = [
    "list_repo_files_via_git",
]
