from pathlib import Path

import pytest

from chunkhound.utils.file_patterns import should_exclude_path


@pytest.mark.parametrize(
    ("relative_path", "excluded"),
    [
        ("src/app.js", False),
        ("public/bundles/app.js", True),
    ],
)
def test_multi_segment_excludes_are_root_relative(
    relative_path: str, excluded: bool
) -> None:
    base = Path("/home/public/bundles/app")
    assert should_exclude_path(
        base / relative_path, base, ["**/public/bundles/**"], {}
    ) is excluded
