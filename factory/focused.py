"""Bounded local test receipts; persisted rows are claims, never authenticated proof."""
from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import stat
import subprocess
from pathlib import Path

from factory import lifecycle, mutation_scope

MAX_BYTES = 64 * 1024


def head(cwd: Path | None = None) -> str:
    try:
        return mutation_scope.resolve('HEAD', cwd)
    except mutation_scope.ScopeError:
        return 'unavailable'


def kind(name: str, command: list[str]) -> str | None:
    if name in ('test', 'test-pr-tier'):
        return 'Full suite'
    if name == 'focused':
        return 'Focused test'
    # Locate the executable, not test-like operands passed to a linter.
    argv = command
    if len(argv) > 2 and Path(argv[0]).name == 'uv' and argv[1] == 'run':
        index = 2
        while index < len(argv) and argv[index] in {
            '--frozen', '--no-managed-python', '--no-project', '--offline',
        }:
            index += 1
        argv = argv[index:]
    if not argv:
        return None
    executable = Path(argv[0]).name
    if executable in ('pytest', 'py.test', 'ctest'):
        return 'Focused test'
    if executable == 'cargo' and argv[1:2] == ['test']:
        return 'Focused test'
    if re.fullmatch(r'python(?:\d+(?:\.\d+)*)?', executable):
        index = 1
        while index < len(argv) and re.fullmatch(r'-[bBdEiIOPqRsSuvx]+|-(?:W|X).+', argv[index]):
            index += 1
        if argv[index:index + 2] in (['-m', 'unittest'], ['-m', 'pytest']):
            return 'Focused test'
    return None


def counts(output: str) -> str:
    summary = re.findall(
        r'^(?:Ran \d+ tests? in .+|OK(?: \(.+\))?|FAILED \(.+\)|'
        r'=+ .*\d+ (?:passed|failed|error|skipped|deselected|xfailed|xpassed).*=+|'
        r'\d+ (?:passed|failed|errors?|skipped|deselected|xfailed|xpassed).*|'
        r'test result: .+)$', output, re.MULTILINE,
    )
    if any(re.search(r'\d+ (?:tests?|passed|failed|errors?|skipped)', line) for line in summary):
        return '; '.join(summary)
    return 'counts unavailable'


class Evidence:
    def __init__(self):
        self.rows: list[dict] = []
        self.path = Path.cwd() / '.factory' / 'focused-tests.jsonl'
        self.errors: list[str] = []
        self.saved = self.read()

    def read(self) -> list[dict]:
        fd = None
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError('not a regular receipt file')
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            size = os.fstat(fd).st_size
            if size > MAX_BYTES:
                os.lseek(fd, size - MAX_BYTES, os.SEEK_SET)
            data = os.read(fd, MAX_BYTES)
            if size > MAX_BYTES:
                data = data.partition(b'\n')[2]
                self.errors.append('older receipts omitted (size limit)')
            rows = []
            for raw in data.splitlines():
                if not raw.strip():
                    continue
                try:
                    row = json.loads(raw)
                    if (not isinstance(row, dict)
                        or any(not isinstance(row.get(key), str)
                               for key in ('command', 'head', 'end_head', 'result', 'counts'))
                        or row['result'] not in ('PASS', 'FAIL')
                        or type(row.get('exit')) is not int):
                        raise ValueError('invalid receipt')
                    rows.append(row)
                except (ValueError, UnicodeError):
                    self.errors.append('invalid receipt omitted')
            return rows
        except FileNotFoundError:
            return []
        except OSError:
            self.errors.append('receipt storage unreadable')
            return []
        finally:
            if fd is not None:
                os.close(fd)

    def append(self, row: dict) -> None:
        fd = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND
                         | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError('not a regular receipt file')
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            data = b'\n' + json.dumps(row).encode() + b'\n'
            if os.write(fd, data) != len(data):
                raise OSError('incomplete receipt append')
        except OSError:
            self.errors.append('receipt not persisted; current gate evidence retained')
        finally:
            if fd is not None:
                os.close(fd)

    def run(self, timed, command: list[str], *, label='Focused test', shell=None, **kwargs):
        start = head(kwargs.get('cwd'))
        try:
            proc = timed(command, **kwargs)
        except OSError as error:
            if execution := lifecycle.current():
                execution.outcome = ("mechanism_failure"
                                     if isinstance(error, (FileNotFoundError, PermissionError))
                                     else "unknown")
                execution.reason = f'{type(error).__name__}: {error}'
            proc = subprocess.CompletedProcess(command, 127, f'command could not start: {error}\n', '')
        row = {
            'command': shell if shell is not None else shlex.join(command),
            'head': start, 'end_head': head(kwargs.get('cwd')),
            'result': 'PASS' if proc.returncode == 0 else 'FAIL',
            'counts': counts(proc.stdout + proc.stderr), 'exit': proc.returncode,
        }
        self.rows.append({**row, 'label': label})
        if label == 'Focused test':
            self.append(row)
        return proc

    def lines(self, reported_head: str) -> list[str]:
        def current(row):
            return (re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', reported_head) is not None
                    and row['head'] == row['end_head'] == reported_head)

        # Current gate memory is authoritative for this invocation only. Never trust a file label.
        entries = [(row, 'gate-run') for row in self.rows]
        entries += [(row, 'worker-recorded / unverified') for row in self.saved]
        entries.sort(key=lambda entry: not current(entry[0]))
        lines = []
        stale = 0
        for row, source in entries:
            binding = ''
            if not current(row):
                if source != 'gate-run':
                    stale += 1
                    if stale > 3:
                        continue
                binding = f'STALE / revision mismatch (reported-head={reported_head}) '
            label = row.get('label', 'Focused test') if source == 'gate-run' else 'Focused test'
            lines.append(f'{label}: {source} {binding}{row["result"]} '
                         f'({json.dumps(row["counts"])}; exit={row["exit"]}) '
                         f'command={json.dumps(row["command"])} '
                         f'head={json.dumps(row["head"])} end-head={json.dumps(row["end_head"])}')
        focused_rows = [row for row, _ in entries
                        if row.get('label', 'Focused test') == 'Focused test']
        if not focused_rows:
            lines.insert(0, 'Focused tests: none recorded')
        elif not any(current(row) for row in focused_rows):
            lines.insert(0, 'Focused tests: none recorded at reported head')
        if stale > 3:
            lines.append(f'Focused evidence: {stale - 3} additional stale receipts omitted')
        lines.extend(f'Focused evidence: {error}' for error in dict.fromkeys(self.errors))
        return lines
