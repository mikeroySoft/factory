"""Standard pyright debt ratchet for CI and manual use."""
from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter
from pathlib import Path

VERSION = "1.1.408"
BASELINE = "pyright-baseline.json"
FIELDS = ("file", "rule", "message", "source")
Diagnostic = tuple[str, ...]


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root, text=True).strip("\n")


def diagnostics(root: Path) -> Counter[Diagnostic]:
    root = root.resolve()
    result = subprocess.run(
        ["uvx", f"pyright@{VERSION}", "--project", "pyrightconfig.json",
         "--pythonpath", sys.executable, "--outputjson"],
        cwd=root, text=True, capture_output=True, check=False,
    )
    if result.returncode not in (0, 1):
        raise ValueError(f"pyright failed: {result.stdout}\n{result.stderr}")
    report = json.loads(result.stdout)
    errors = [item for item in report["generalDiagnostics"] if item["severity"] == "error"]
    if (report["version"] != VERSION or report["summary"]["errorCount"] != len(errors)
            or result.returncode != bool(errors)):
        raise ValueError(f"incomplete pyright result: {result.stdout}\n{result.stderr}")
    counts: Counter[Diagnostic] = Counter()
    for item in errors:
        path = Path(item["file"])
        span = item["range"]
        source = "\n".join(
            line.strip() for line in path.read_text().splitlines()[
                span["start"]["line"]:span["end"]["line"] + 1
            ]
        )
        counts[(path.relative_to(root).as_posix(), item.get("rule", ""),
                item["message"].replace(str(root), "."), source)] += 1
    return counts


def load_baseline(text: str) -> Counter[Diagnostic]:
    data = json.loads(text)
    if data["pyright"] != VERSION:
        raise ValueError("baseline pyright version does not match pinned checker")
    counts: Counter[Diagnostic] = Counter()
    for row in data["diagnostics"]:
        key = tuple(row[field] for field in FIELDS)
        if (not all(isinstance(value, str) for value in key)
                or type(row["count"]) is not int or row["count"] <= 0 or key in counts):
            raise ValueError("invalid or duplicate baseline diagnostic")
        counts[key] = row["count"]
    return counts


def base_diagnostics(root: Path, base: str) -> Counter[Diagnostic]:
    # Bootstrap is measured from the base tree, never trusted from the PR's new file.
    archive = subprocess.check_output(["git", "archive", base], cwd=root)
    with tempfile.TemporaryDirectory(prefix="factory-pyright-") as directory:
        checkout = Path(directory)
        with tarfile.open(fileobj=io.BytesIO(archive)) as tree:
            tree.extractall(checkout, filter="data")
        if not (checkout / "pyrightconfig.json").exists():
            (checkout / "pyrightconfig.json").write_text(
                (root / "pyrightconfig.json").read_text()
            )
        return diagnostics(checkout)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    default_base = os.environ.get("PYRIGHT_BASE", "")
    if default_base and not default_base.strip("0"):
        default_base = ""
    parser.add_argument("--base", default=default_base or "origin/main")
    parser.add_argument("--write-baseline", action="store_true",
                        help="remove resolved allowances; never add new ones")
    args = parser.parse_args(argv)
    try:
        root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel")).resolve()
        base = git(root, "merge-base", args.base, "HEAD")
        if git(root, "ls-tree", "--name-only", base, "--", BASELINE):
            allowed = load_baseline(git(root, "show", f"{base}:{BASELINE}"))
        else:
            allowed = base_diagnostics(root, base)
        path = root / BASELINE
        baseline = load_baseline(path.read_text()) if path.exists() else None
        if baseline is not None and baseline - allowed:
            raise ValueError("baseline grew relative to PR base; only removals are allowed")
        if baseline is None and not args.write_baseline:
            raise ValueError(f"missing baseline: {BASELINE}")
        current = diagnostics(root)
        if args.write_baseline:
            baseline = current & (allowed if baseline is None else baseline)
            path.write_text(json.dumps({
                "pyright": VERSION,
                "diagnostics": [dict(zip(FIELDS, key), count=count)
                                for key, count in sorted(baseline.items())],
            }, indent=2, ensure_ascii=False) + "\n")
        assert baseline is not None
        changed = set(git(root, "diff", "--no-renames", "--name-only", "-z", base).split("\0"))
        changed.update(git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0"))
        new = Counter({key: count for key, count in (current - baseline).items()
                       if key[0] in changed})
        for (file, rule, message, source), count in sorted(new.items()):
            print(f"{file}: {rule}: {message} (new occurrences: {count})\n  {source}")
        print(f"pyright ratchet: {sum(new.values())} new errors in touched files; "
              f"{sum(current.values())} total, {sum(baseline.values())} baselined")
        return int(bool(new))
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        print(f"pyright ratchet: FAIL: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
