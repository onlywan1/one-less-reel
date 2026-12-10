"""Locate default YAML/JSON resources seamlessly in both editable checkouts and wheel installs."""

from __future__ import annotations

from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parents[1]


def _bundled_path(rel_path: Path) -> Path | None:
    parts = rel_path.parts
    if not parts:
        return None
    top = parts[0]
    if top not in ("pricing", "rules", "catalog", "examples"):
        return None
    return PACKAGE_DIR / f"_pkg_{top}" / Path(*parts[1:])


def resolve_data_dir(folder: str, explicit_dir: str | Path | None = None) -> Path:
    """Resolve a bundled config directory: explicit path -> cwd -> repo root -> wheel package dir."""
    if explicit_dir:
        return Path(explicit_dir).expanduser().resolve()
    rel = Path(folder)
    cwd_dir = Path.cwd() / rel
    if cwd_dir.is_dir():
        return cwd_dir.resolve()
    repo_dir = REPO_ROOT / rel
    if repo_dir.is_dir():
        return repo_dir.resolve()
    bundled = _bundled_path(rel)
    if bundled is not None and bundled.is_dir():
        return bundled.resolve()
    return repo_dir.resolve()


def resolve_data_file(rel_path: str | Path, explicit_path: str | Path | None = None) -> Path:
    """Resolve a bundled resource file: explicit path -> cwd -> repo root -> wheel package dir."""
    if explicit_path:
        return Path(explicit_path).expanduser().resolve()
    rel = Path(rel_path)
    cwd_file = Path.cwd() / rel
    if cwd_file.is_file():
        return cwd_file.resolve()
    repo_file = REPO_ROOT / rel
    if repo_file.is_file():
        return repo_file.resolve()
    bundled = _bundled_path(rel)
    if bundled is not None and bundled.is_file():
        return bundled.resolve()
    return repo_file.resolve()
