"""Changelog fragments and generated feature-map tables."""

from __future__ import annotations

import argparse
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path

_START = "<!-- feature-map:start -->"
_END = "<!-- feature-map:end -->"
_HEADER = "| Feature | Entry files | Tests | Gate checks |"
_SEPARATOR = "|---|---|---|---|"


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
    if path.is_symlink() or not stat.S_ISREG(path.stat().st_mode):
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
    headings = list(re.finditer(r"(?m)^## Unreleased[ \t]*\n", text))
    if len(headings) != 1:
        raise ValueError(
            f"CHANGELOG.md must contain one ## Unreleased heading (found {len(headings)})"
        )
    heading = headings[0]
    following = re.search(r"(?m)^## ", text[heading.end():])
    body_end = heading.end() + following.start() if following else len(text)
    inline = text[heading.end():body_end].removeprefix("\n")

    fragments = read_fragments(root)
    version_headings = list(
        re.finditer(
            rf"(?m)^## {re.escape(version)}(?: — \d{{4}}-\d{{2}}-\d{{2}})?[ \t]*$",
            text,
        )
    )
    if version_headings:
        if len(version_headings) != 1:
            raise ValueError(f"CHANGELOG.md contains duplicate {version} sections")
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


def _feature_rows(root: Path) -> list[str] | None:
    directory = _directory(root, "feature-map.d")
    if directory is None:
        return None
    rows: list[str] = []
    for path in sorted(directory.iterdir(), key=lambda item: item.name):
        _regular(path)
        if path.suffix != ".md":
            raise ValueError(f"unknown feature-map file: {path.name}")
        text = _read(path)
        row = text.removesuffix("\n")
        if "\n" in row or not re.fullmatch(
            r"\|[^|\r\n]+\|[^|\r\n]+\|[^|\r\n]+\|[^|\r\n]+\|", row
        ):
            raise ValueError(f"{path.name} must contain exactly one four-column table row")
        cells = [cell.strip() for cell in row[1:-1].split("|")]
        if (
            not all(cells)
            or cells == ["Feature", "Entry files", "Tests", "Gate checks"]
            or all(re.fullmatch(r":?-+:?", cell) for cell in cells)
        ):
            raise ValueError(f"{path.name} must contain a data row, not a table header")
        rows.append(row)
    return rows


def feature_documents(root: Path) -> dict[Path, str]:
    """Return AGENTS.md and README.md with their generated feature maps assembled."""
    rows = _feature_rows(root)
    if rows is None:
        return {}
    region = "\n".join((_START, _HEADER, _SEPARATOR, *rows, _END))
    documents: dict[Path, str] = {}
    for name in ("AGENTS.md", "README.md"):
        path = root / name
        text = _read(path)
        starts = list(re.finditer(rf"(?m)^{re.escape(_START)}$", text))
        ends = list(re.finditer(rf"(?m)^{re.escape(_END)}$", text))
        if len(starts) != 1 or len(ends) != 1 or starts[0].start() >= ends[0].start():
            raise ValueError(
                f"{name} must contain one ordered feature-map marker pair"
            )
        documents[path] = text[:starts[0].start()] + region + text[ends[0].end():]
    return documents


@contextmanager
def assembled_feature_maps(root: Path) -> Iterator[None]:
    """Temporarily assemble generated feature maps, restoring source documents afterward."""
    documents = feature_documents(root)
    originals = {path: _read(path) for path in documents}
    try:
        for path, text in documents.items():
            path.write_text(text)
        yield
    finally:
        for path, text in originals.items():
            path.write_text(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--feature-map", action="store_true", help="assemble feature-map tables"
    )
    args = parser.parse_args(argv)
    if not args.feature_map:
        parser.error("--feature-map is required")
    for path, text in feature_documents(Path.cwd()).items():
        path.write_text(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
