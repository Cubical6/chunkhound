"""Resolve simple PHP class imports from local Composer metadata."""

import json
import re
from pathlib import Path

_CLASS_USE = re.compile(
    r"\s*use\s+\\?([A-Za-z_]\w*(?:\\[A-Za-z_]\w*)+)"
    r"(?:\s+as\s+[A-Za-z_]\w*)?\s*;\s*",
    re.IGNORECASE,
)


def _class_file(package: Path, name: str, mapping: dict) -> list[Path]:
    for prefix in sorted(mapping, key=len, reverse=True):
        if not prefix.endswith("\\") or not name.startswith(prefix):
            continue
        suffix = name[len(prefix) :].replace("\\", "/") + ".php"
        folders = mapping[prefix]
        if isinstance(folders, str):
            folders = [folders]
        if not isinstance(folders, list):
            continue
        for folder in folders:
            if not isinstance(folder, str) or Path(folder).anchor:
                continue
            target = (package / folder / suffix).resolve()
            if target.is_relative_to(package) and target.is_file():
                return [target]
    return []


def resolve_class_use(text: str, base_dir: Path, source: Path) -> list[Path]:
    """Consult only the nearest package's autoload.psr-4, without running PHP."""
    match = _CLASS_USE.fullmatch(text)
    if not match:
        return []

    try:
        root = base_dir.resolve()
        package = source.resolve().parent
        while package.is_relative_to(root):
            manifest = package / "composer.json"
            if manifest.is_file():
                if not manifest.resolve().is_relative_to(package):
                    return []
                data = json.loads(manifest.read_text(encoding="utf-8"))
                for key in ("autoload", "psr-4"):
                    if not isinstance(data, dict):
                        return []
                    data = data.get(key)
                if isinstance(data, dict):
                    return _class_file(package, match[1], data)
                return []
            if package == root or (package / ".git").exists():
                break
            package = package.parent
    except (OSError, RuntimeError, ValueError):
        return []
    return []
