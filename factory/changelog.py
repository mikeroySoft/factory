"""Validate ticket changelog fragments and render release notes."""

from __future__ import annotations

import re
import stat
from datetime import date
from pathlib import Path


def _read(path: Path) -> str:
    return path.read_bytes().decode()


def _directory(root: Path, name: str) -> Path | None:
    path = root / name
    if path.is_symlink():
        raise ValueError(f"{name} must be a real directory, not a symlink")
    if not path.exists():
        return None
    if not path.is_dir():
        raise ValueError(f"{name} must be a directory")
    return path


def _regular(path: Path) -> None:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"{path} must be a regular file")


def read_fragments(root: Path) -> list[tuple[Path, str]]:
    """Validate and return the legacy bundle followed by numbered fragments."""
    directory = _directory(root, "changelog.d")
    if directory is None:
        return []

    migrated: tuple[Path, str] | None = None
    numbered: list[tuple[int, Path, str]] = []
    for path in directory.iterdir():
        _regular(path)
        if path.name == ".gitkeep":
            continue
        if path.name == "migrated.md":
            migrated = (path, _read(path))
            continue
        match = re.fullmatch(r"([1-9][0-9]*)\.md", path.name)
        if not match:
            raise ValueError(f"unknown changelog fragment: {path.name}")
        number = int(match.group(1))
        text = _read(path)
        if not re.fullmatch(rf"- \S[^\r\n]* \(#{number}\)\.?\n", text):
            raise ValueError(
                f"{path.name} must be one bullet ending '(#{number})' with an optional period"
            )
        numbered.append((number, path, text))

    numbered.sort(key=lambda item: item[0])
    result = [migrated] if migrated is not None else []
    result.extend((path, text) for _, path, text in numbered)
    return result


def render_changelog(root: Path, version: str, released: date) -> tuple[str, list[Path]]:
    """Render a release without changing the worktree."""
    path = root / "CHANGELOG.md"
    text = _read(path)
    try:
        heading, = re.finditer(r"(?m)^## Unreleased[ \t]*\r?\n", text)
    except ValueError as error:
        raise ValueError("CHANGELOG.md must contain one ## Unreleased heading") from error
    following = re.search(r"(?m)^## ", text[heading.end():])
    body_end = heading.end() + following.start() if following else len(text)
    inline = text[heading.end():body_end]
    newline = "\r\n" if inline.startswith("\r\n") else "\n"
    inline = inline.removeprefix(newline)

    fragments = read_fragments(root)
    version_count = len(re.findall(
        rf"(?m)^## {re.escape(version)}(?: — \d{{4}}-\d{{2}}-\d{{2}})?[ \t]*\r?$",
        text,
    ))
    if version_count > 1:
        raise ValueError(f"CHANGELOG.md contains duplicate {version} sections")
    if version_count:
        if fragments or inline.strip():
            raise ValueError(f"CHANGELOG.md already contains {version} with pending release notes")
        return text, []

    parts = ([inline] if inline.strip() else []) + [fragment for _, fragment in fragments]
    notes = ""
    for part in parts:
        if notes and not notes.endswith("\n") and not part.startswith("\n"):
            notes += "\n"
        notes += part

    rendered = text[:heading.end()] + f"\n## {version} — {released.isoformat()}\n\n" + notes
    suffix = text[body_end:]
    if suffix:
        if not rendered.endswith("\n"):
            rendered += "\n\n"
        elif not rendered.endswith("\n\n"):
            rendered += "\n"
        rendered += suffix
    elif not rendered.endswith("\n"):
        rendered += "\n"
    return rendered, [fragment for fragment, _ in fragments]

