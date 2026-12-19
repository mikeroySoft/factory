"""Prose that names code must stay true: the checks that replace hand-kept doc rules.

Each test pins a statement a document makes to the code that owns it, so the
statement cannot drift and no instruction has to tell anyone to keep it in sync.
A document that stops making the statement stops being checked.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import unittest
from html import unescape
from pathlib import Path
from unittest import mock

from factory import chat, cli, config, runtime_events

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text()
# Text an agent is told to read, or is handed: paths these name must exist.
AGENT_DOCS = ["AGENTS.md", config.LESSONS_NAME, "docs/decisions.md", "docs/eval-promotion-contract.md",
              *(p.relative_to(ROOT).as_posix() for p in ROOT.glob("skills/*/SKILL.md"))]
REPO_PATH = re.compile(r"`((?:factory|tests|docs|experiments|skills|console|scripts|\.github)/[\w./-]+)`")

_README_COMMAND_DRIFT = (
    "README.md backtick `factory <cmd>` names a command missing from factory/cli.py COMMANDS "
    "(add to cli.COMMANDS or remove the bogus name from README.md)"
)
_README_COMMAND_TABLE = (
    "README.md ## Commands table is missing a row for factory/cli.py COMMANDS "
    "(add a `| \\`factory <cmd>\\` |` row under ## Commands)"
)
_README_LABELS = (
    "README.md Labels (...) before the agent/<n> branch scheme must list every factory/config.py LABELS key "
    "(update that parenthetical in README.md when you add or rename a label in config.LABELS)"
)
_README_KINDS = (
    "README.md 'Supported kinds are ...' must match factory/runtime_events.py KINDS "
    "(update that sentence when you add or remove a lifecycle kind in runtime_events.KINDS)"
)
_REVIEW_CALLERS = (
    "factory/dispatch.py: review() is only allowed inside pr_gate_and_review and refresh_pr_branch "
    "(route new review paths through pr_gate_and_review, or update tests/test_docs_sync.py if the contract changed)"
)


def backticked(sentence: str) -> set[str]:
    return set(re.findall(r"`([^`\s]+)`", sentence))


class ReadmeTest(unittest.TestCase):
    def test_names_only_real_commands(self) -> None:
        named = set(re.findall(r"`factory ([a-z][a-z-]*)`", README))
        self.assertEqual(sorted(named - set(cli.COMMANDS)), [], msg=_README_COMMAND_DRIFT)

    def test_command_table_lists_every_command(self) -> None:
        table = README.partition("\n## Commands\n")[2].partition("\n## ")[0]
        cells = re.findall(r"^\| (`factory [^`]*`(?: / `[^`]*`)*) \|", table, re.MULTILINE)
        if cells:
            named: set[str] = set()
            for cell in cells:
                for piece in re.findall(r"`([^`]+)`", cell):
                    if piece.startswith("factory "):
                        named.add(piece.split()[1])
                    elif re.fullmatch(r"[a-z][a-z-]*", piece):
                        named.add(piece)
            self.assertEqual(sorted(set(cli.COMMANDS) - named), [], msg=_README_COMMAND_TABLE)

    def test_label_list_is_the_label_registry(self) -> None:
        match = re.search(r"Labels \(([^)]*)\)\s+and the `agent/<n>` branch scheme", README)
        if match:
            self.assertEqual(
                backticked(match.group(1)), set(config.LABELS), msg=_README_LABELS,
            )

    def test_supported_kinds_are_the_runtime_kinds(self) -> None:
        match = re.search(r"Supported kinds are ([^.]*)\.", README)
        if match:
            self.assertEqual(
                backticked(match.group(1)), runtime_events.KINDS, msg=_README_KINDS,
            )


class AgentDocsTest(unittest.TestCase):
    def test_every_named_repo_path_exists(self) -> None:
        missing = [f"{doc}: {path}" for doc in AGENT_DOCS if (ROOT / doc).exists()
                   for path in REPO_PATH.findall((ROOT / doc).read_text())
                   if not (ROOT / path.rstrip("/.")).exists()]
        self.assertEqual(missing, [])


class ParityTest(unittest.TestCase):
    def test_github_issue_template_is_the_shipped_template(self) -> None:
        self.assertEqual((ROOT / ".github/ISSUE_TEMPLATE/agent_task.md").read_bytes(),
                         (ROOT / "factory/templates/agent_task.md").read_bytes())

    def test_console_pins_the_runtime_and_tools_chat_launches(self) -> None:
        package = json.loads((ROOT / "console/app/package.json").read_text())
        self.assertEqual(package["dependencies"]["@earendil-works/pi-coding-agent"], chat.VERSION)
        source = (ROOT / "console/app/extension.ts").read_text()
        tools = re.search(r"^const TOOLS = (\[[^\]]*\]);", source, re.MULTILINE)
        self.assertEqual(",".join(json.loads(tools.group(1))), chat.TOOLS)

    def test_review_is_reached_only_through_the_pr_gate(self) -> None:
        # A change to pre-review gate behaviour then covers every path that reviews,
        # the manager's FIX round included, without anyone remembering to.
        direct = []
        for name in ("dispatch", "manage"):
            tree = ast.parse((ROOT / "factory" / f"{name}.py").read_text())
            for function in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
                for call in (n for n in ast.walk(function) if isinstance(n, ast.Call)):
                    target = call.func
                    called = target.id if isinstance(target, ast.Name) else getattr(target, "attr", "")
                    if called == "review":
                        direct.append(f"{name}.{function.name}")
        self.assertEqual(
            sorted(set(direct)),
            ["dispatch.pr_gate_and_review", "dispatch.refresh_pr_branch"],
            msg=_REVIEW_CALLERS,
        )


def marketing_commands(page: str) -> set[str]:
    page = re.sub(r"(?is)<!--.*?-->|<(style|script)\b[^>]*>.*?</\1>", "", page)
    command = r"\bfactory[^\S\n]+([a-z][a-z0-9-]*)\b"

    def visible_text(markup: str) -> str:
        return unescape(re.sub(r"<[^>]+>", "", markup))

    examples = re.findall(
        r'(?s)<code\b[^>]*>(.*?)</code>|<span class="connector-name">(.*?)</span>|`([^`\n]+)`',
        page,
    )
    named = {
        name
        for code, connector, backtick in examples
        for name in re.findall(command, visible_text(code or connector or backtick))
    }
    # Keep block boundaries: an unprompted command can begin a paragraph,
    # terminal line, or list item, but ordinary prose can also say "the factory ...".
    blocks = visible_text(re.sub(r"(?i)</?(?:p|div|li|pre|h[1-6]|br)\b[^>]*>", "\n", page))
    named.update(re.findall(r"(?m)(?:^[ \t]*|\$\s+)" + command, blocks))
    # Shell flags identify inline invocations; shell separators are only cues
    # inside preformatted examples, not after punctuation in ordinary prose.
    named.update(re.findall(command + r"(?=[ \t]+--?[A-Za-z])", blocks))
    # An instruction ending in a bare command is also an invocation. Use code
    # markup for examples that would otherwise read like ordinary prose.
    named.update(re.findall(
        r"(?m)\b(?i:run|invoke|execute|type)[ \t]+" + command + r"(?=[.!?](?:\s|$)|[ \t]*$)",
        blocks,
    ))
    for shell in re.findall(r"(?is)<pre\b[^>]*>(.*?)</pre>", page):
        named.update(re.findall(r"(?:&&|\|\||[;|])[ \t]*" + command, visible_text(shell)))
    return named


def release_git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True)


def released_commands(tag: str) -> set[str]:
    source = release_git("show", f"refs/tags/{tag}:factory/cli.py")
    registry = next(
        node.value for node in ast.parse(source).body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "COMMANDS" for target in node.targets)
    )
    return set(ast.literal_eval(registry))


def invalid_marketing_commands(page: str, version: str) -> dict[str, list[str]]:
    current = f"v{version}"
    tags = set(release_git("tag", "--list", "v*").splitlines())
    before, _, history = page.partition('<ol class="history">')
    history, _, after = history.partition("</ol>")
    sections = {current: marketing_commands(before + after)}
    for entry in history.split('<li class="release">'):
        if names := marketing_commands(entry):
            link = re.search(r'/releases/tag/(v\d+\.\d+\.\d+)">\1</a>', entry)
            sections.setdefault(link[1] if link else current, set()).update(names)
    invalid = {}
    for tag, names in sections.items():
        # Tagged pages describe shipped code, not intermediate changes.
        # A release PR is checked before its tag exists.
        allowed = cli.COMMANDS if tag == current and tag not in tags else released_commands(tag)
        if missing := names.difference(allowed):
            invalid[tag] = sorted(missing)
    return invalid


class MarketingPageTest(unittest.TestCase):
    page = (ROOT / "docs" / "index.html").read_text()

    def test_install_pin_and_banner_match_shipped_version(self) -> None:
        from factory import __version__

        pin = re.findall(r"uv tool install git\+https://github\.com/mikeroySoft/factory@v([\d.]+)</code>",
                         self.page)
        banner = re.findall(r"Latest release: v([\d.]+) ·", self.page)
        self.assertEqual(pin, [__version__])
        self.assertEqual(banner, [__version__])

    def test_history_includes_releases_since_0_4_11(self) -> None:
        changelog = (ROOT / "CHANGELOG.md").read_text()
        versions = re.findall(r"(?m)^## (\d+\.\d+\.\d+) — \d{4}-\d{2}-\d{2}$", changelog)
        history = re.findall(r'(?s)<ol class="history">(.*?)</ol>', self.page)
        self.assertEqual(len(history), 1)
        linked = re.findall(r'/releases/tag/v([\d.]+)">v\1</a>', history[0])
        shipped = versions[:versions.index("0.4.11") + 1]
        self.assertEqual(linked[:len(shipped)], shipped)

    def test_names_only_real_commands(self) -> None:
        from factory import __version__

        self.assertTrue(marketing_commands(self.page))
        self.assertEqual(invalid_marketing_commands(self.page, __version__), {})

    def test_plain_text_command_examples_are_checked_without_scanning_prose(self) -> None:
        for example in (
            '<span class="connector-name">factory nonexistent</span>',
            '<pre>$ factory nonexistent --help</pre>',
            '<p><span>$</span> factory nonexistent --help</p>',
            '<p>Run <code class="cli">factory nonexistent</code> to continue.</p>',
            '<pre class="shell">factory nonexistent --help</pre>',
            '<p>factory nonexistent --help</p>',
            '<li>`factory nonexistent --help`</li>',
        ):
            with self.subTest(example=example):
                self.assertEqual(marketing_commands('<p>The factory handles tickets.</p>' + example),
                                 {"nonexistent"})

    def test_inline_and_chained_commands_are_checked_without_matching_prose(self) -> None:
        prose = (
            "<p>Run factory checks before release; factory workers handle tickets.</p>"
            "<p>Use factory defaults for new repositories.</p>"
        )
        for example in (
            "<p>Run factory nonexistent --help</p>",
            "<pre>cd repo && factory nonexistent</pre>",
            "<pre>cd repo &amp;&amp; <span>factory</span> nonexistent</pre>",
        ):
            with self.subTest(example=example):
                self.assertEqual(marketing_commands(prose + example), {"nonexistent"})

    def test_bare_inline_command_is_checked_without_matching_prose(self) -> None:
        page = (
            "<p>Run factory checks before release; factory workers handle tickets.</p>"
            "<p>To inspect the setup, run factory nonexistent.</p>"
        )
        self.assertEqual(marketing_commands(page), {"nonexistent"})

    def test_shipped_commands_survive_removal_until_next_release(self) -> None:
        current = '<p>Run <code>factory dispatch</code>.</p>'
        history = (
            '<ol class="history"><li class="release">'
            '<a href="/releases/tag/v0.4.15">v0.4.15</a>'
            '<p>Run <code>factory dispatch</code>.</p></li></ol>'
        )
        with mock.patch.dict(cli.COMMANDS, {"doctor": cli.COMMANDS["doctor"]}, clear=True):
            self.assertEqual(invalid_marketing_commands(current + history, "0.4.15"), {})
            self.assertEqual(invalid_marketing_commands(current + history, "99.0.0"),
                             {"v99.0.0": ["dispatch"]})
            self.assertEqual(invalid_marketing_commands(
                current.replace("dispatch", "doctor") + history, "99.0.0"
            ), {})


class MarketingPageReleaseTest(unittest.TestCase):
    def test_updater_adds_next_release_without_overwriting_editorial_copy(self) -> None:
        import shutil
        import tempfile

        from factory import __version__, release

        series, patch = __version__.rsplit(".", 1)
        next_version = f"{series}.{int(patch) + 1}"
        with tempfile.TemporaryDirectory() as directory:
            worktree = Path(directory)
            relative_version = "factory/__init__.py"
            for relative in (relative_version, "README.md", "docs/index.html"):
                target = worktree / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / relative, target)
            (worktree / "CHANGELOG.md").write_text("## Unreleased\n\n- A <new> & safer check.\n")
            cfg = config.Config(root=worktree, repo="example/factory")
            release._update_release_files(cfg, worktree, __version__, next_version)
            updated = (worktree / "docs/index.html").read_text()

        self.assertIn(f"factory@v{next_version}</code>", updated)
        self.assertIn(f"Latest release: v{next_version} ·", updated)
        self.assertEqual(updated.count('<span class="chip chip-success">Latest release</span>'), 1)
        self.assertIn("<li>A &lt;new&gt; &amp; safer check.</li>", updated)
        self.assertLess(updated.index(f">v{next_version}</a>"), updated.index(f">v{__version__}</a>"))

        def editorial_copy(page: str) -> str:
            before, _, history = page.partition('<ol class="history">')
            after = history.partition("</ol>")[2]
            before = re.sub(r"factory@v[\d.]+</code>", "factory</code>", before)
            return re.sub(r"Latest release: v[\d.]+ · [^<]+", "Latest release", before) + after

        self.assertEqual(editorial_copy(updated), editorial_copy(MarketingPageTest.page))


if __name__ == "__main__":
    unittest.main()