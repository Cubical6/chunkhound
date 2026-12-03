from pathlib import Path

import pytest

from chunkhound.utils.file_patterns import should_exclude_path


@pytest.mark.parametrize(
    ("base", "path", "pattern", "excluded"),
    [
        ("/home/u/build/myrepo", "/home/u/build/myrepo/src/a.py", "**/build/**", False),
        ("/h/.venv-x/repo", "/h/.venv-x/repo/src/a.py", "**/.venv*/**", False),
        ("/x/dist", "/x/dist/a.py", "**/dist/**", False),
        ("/home/u/repo", "/home/u/repo/build/a.py", "**/build/**", True),
        ("/home/u/repo", "/home/u/repo/.venv-docling/lib/a.py", "**/.venv*/**", True),
        ("/home/u/repo", "/other/build/a.py", "**/build/**", True),
    ],
)
def test_directory_excludes_are_root_relative(
    base: str, path: str, pattern: str, excluded: bool
) -> None:
    assert should_exclude_path(Path(path), Path(base), [pattern], {}) is excluded
