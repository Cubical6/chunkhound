"""Resolve PHP class imports from local Composer metadata."""

import json
import re
from dataclasses import dataclass
from pathlib import Path

from chunkhound.parsers.mappings.php_names import imports_from_statement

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


@dataclass(frozen=True)
class ClassUseResolution:
    """Separate legacy hits, new hits, and unresolved class names."""

    found_today: tuple[Path, ...] = ()
    found_new: tuple[Path, ...] = ()
    missed: tuple[str, ...] = ()


def _package_mapping(base_dir: Path, source: Path) -> tuple[Path, dict] | None:
    """Read the nearest eligible package's class mapping."""
    try:
        root = base_dir.resolve()
        package = source.resolve().parent
        while package.is_relative_to(root):
            manifest = package / "composer.json"
            if manifest.is_file():
                if not manifest.resolve().is_relative_to(package):
                    return None
                data = json.loads(manifest.read_text(encoding="utf-8"))
                for key in ("autoload", "psr-4"):
                    if not isinstance(data, dict):
                        return None
                    data = data.get(key)
                return (package, data) if isinstance(data, dict) else None
            if package == root or (package / ".git").exists():
                break
            package = package.parent
    except (OSError, RuntimeError, ValueError):
        return None
    return None


def _find_class(name: str, metadata: tuple[Path, dict] | None) -> list[Path]:
    """Treat unusable target paths as unresolved imports."""
    if metadata is None:
        return []
    package, mapping = metadata
    try:
        return _class_file(package, name, mapping)
    except (OSError, RuntimeError, ValueError):
        return []


def resolve_class_use_details(
    text: str,
    base_dir: Path,
    source: Path,
    *,
    resolved_names: list[str] | None = None,
) -> ClassUseResolution:
    """Resolve classes without running application code.

    If requested, also collect resolved names so another import of the same type
    doesn't trigger a second resolution method.
    """
    match = _CLASS_USE.fullmatch(text)
    names = (
        [match[1]]
        if match
        else [
            item.full_name
            for item in imports_from_statement(text)
            if item.kind == "class"
        ]
    )
    if not names:
        return ClassUseResolution()

    metadata = _package_mapping(base_dir, source)
    if match:
        paths = _find_class(names[0], metadata)
        if paths:
            if resolved_names is not None:
                resolved_names.append(names[0])
            return ClassUseResolution(found_today=tuple(paths))
        return ClassUseResolution(missed=tuple(names))

    found = []
    missed = []
    for name in names:
        paths = _find_class(name, metadata)
        if paths:
            found.extend(paths)
            if resolved_names is not None:
                resolved_names.append(name)
        else:
            missed.append(name)
    return ClassUseResolution(found_new=tuple(found), missed=tuple(missed))


def resolve_class_use(text: str, base_dir: Path, source: Path) -> list[Path]:
    """Return distinct local files in legacy-first resolution order."""
    result = resolve_class_use_details(text, base_dir, source)
    return list(dict.fromkeys((*result.found_today, *result.found_new)))
