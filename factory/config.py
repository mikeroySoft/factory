"""Per-repository configuration: `.factory.toml` at the target repo root.

Everything the factory scripts used to hardcode for one repo lives here:
the GitHub slug, the optional upstream remote, worker/reviewer commands,
and the gate's check list. Labels and branch naming (`agent/<n>`) are
conventions, not configuration.
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
import re
import shlex
import subprocess
import tomllib
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from urllib.parse import urlsplit

from factory import lifecycle

CONFIG_NAME = ".factory.toml"
BANDS_NAME = "factory-bands.toml"
LESSONS_NAME = ".factory-lessons.md"  # committed; `factory learn` writes, every worker prompt reads

# Triage roles -> label strings. Fixed by convention; `factory init` creates them.
LABEL_VIABILITY = "needs-viability"
LABEL_REVIEW = "needs-review"
LABEL_TRIAGE = "needs-triage"
LABEL_INFO = "needs-info"
LABEL_AGENT = "ready-for-agent"
LABEL_HUMAN = "ready-for-human"
LABEL_APPROVED = "factory-approved"
LABEL_PROTECTED_OVERRIDE = "factory-protected-override"
LABEL_ADD_ONLY_OVERRIDE = "factory-add-only-override"
LABEL_CHORE = "chore"
LABEL_INITIATIVE = "initiative"
LABEL_WONTFIX = "wontfix-proposal"
LABEL_EXPERIMENT = "experiment"
LABEL_HOST = "host"
LABELS = {
    LABEL_VIABILITY: ("D4C5F9", "Opt in to a manager build/defer recommendation before triage"),
    LABEL_REVIEW: ("D4C5F9", "Opt in to a manager PR direction recommendation before review"),
    LABEL_TRIAGE: ("FBCA04", "Maintainer needs to evaluate this issue"),
    LABEL_INFO: ("D4C5F9", "Waiting on reporter for more information"),
    LABEL_AGENT: ("0E8A16", "Fully specified and ready for an AFK agent"),
    LABEL_HUMAN: ("B60205", "Requires human implementation"),
    LABEL_APPROVED: ("0E8A16", "Reviewer APPROVE recorded by the factory; merge-stage precondition"),
    LABEL_CHORE: ("C2E0C6", "Mechanical maintenance work routed to the chore worker"),
    LABEL_PROTECTED_OVERRIDE: ("B60205", "Human authorization for worker edits to protected paths"),
    LABEL_ADD_ONLY_OVERRIDE: ("B60205", "Manager or human authorization for edits to existing files under gate.add_only_paths"),
    LABEL_WONTFIX: ("EDEDED", "Triage or manager proposes not to action this; a human decides"),
    LABEL_INITIATIVE: ("1D76DB", "Shared initiative plan read by `factory plan`; never triaged, dispatched, managed or merged"),
    LABEL_EXPERIMENT: ("5319E7", "Experiment ticket: at most one active at a time; never ranks by its results"),
    LABEL_HOST: ("D4C5F9", "Persistent host condition reported by factory watch"),
}

# Word-bounded strong signals only: bare words like "internal"/"private" are ordinary English.
DEFAULT_LEAK_PATTERN = (r"\.(?:corp|internal|intranet|lan)\b|\bconfidential\b|\bproprietary\b"
                        r"|\bjira\b|\bconfluence\b|\.atlassian\.net\b")
DEFAULT_WORKER_MODEL = "openai-codex/gpt-6.1-sol"
DEFAULT_WORKER = ["omp", "-p", "--model", DEFAULT_WORKER_MODEL, "--cwd", "{cwd}", "@{prompt}"]
DEFAULT_CHORE_WORKER = ["droid", "exec", "--model", "gpt-6-sol", "-f", "{prompt}", "--auto", "medium", "--cwd", "{cwd}"]
DEFAULT_REVIEWER = ["omp", "-p", "--no-session", "--model", "anthropic/claude-fable-5-1", "{prompt}"]
DEFAULT_SECOND_REVIEWER = ["omp", "-p", "--no-session", "--model", "openai-codex/gpt-6.3-astra", "{prompt}"]
DEFAULT_LLM_URL = "http://127.0.0.1:11434/v1/chat/completions"
DEFAULT_LLM_MODEL = "qwen3:30b"
DEFAULT_INSTALL = {"every": "10min", "dashboard": False, "host": "127.0.0.1", "python": None, "env": {}}
ENGINE_REPO = "mikeroySoft/factory"  # factory's own source repo: `[watch].engine_repo` default

# Host-side layer: `$XDG_CONFIG_HOME/factory/config.toml`, shaped as
# `[defaults]` < `[repo."owner/name"]` < the repo file.
# Only these tables, nested keys, and scalars are taken from the host: a clone
# on another machine must run the same gate, so gate checks, leak scan and
# upstream never come from here. Everything else is left for other tools (District).
# `worker_wrap` is host-only: a committed `[worker_wrap]` is refused, never merged.
# `leak_scan.extra` is read from both and concatenated: host terms only add to the scan.
HOST_TABLES = frozenset({"triage", "workers", "worker_wrap", "manager", "install", "prices", "bot_owners"})
HOST_KEYS = {"dashboard": ("port",), "gate": ("lock", "mutation_duration", "mutation_slots"),
             "review": ("command", "second_command", "json_mode"), "dispatch": ("max_active_cap",)}
HOST_SCALARS = ("host_name", "triage_host", "land_host", "release_host", "claim_ttl")

# Every key the loader reads, by table; `factory doctor` reports anything else.
# `workers` is label-keyed, `gate.check` is a list of {name, run, exclusive, when}.
KNOWN_KEYS = {
    "repo": ("slug", "upstream", "main"),
    "dispatch": ("max_active", "max_attempts", "budget_min", "budget_cap_min", "idle_timeout", "exit_grace",
                 "review_rounds", "cost_pattern", "signoff", "max_active_cap"),
    "engine": ("yield_for_update",),
    "workers": None,
    "worker_wrap": ("command",),
    "review": ("command", "second_command", "json_mode", "policy"),
    "manager": ("model", "command", "rounds", "review", "stale_days", "max_active_cap", "budget_min_cap"),
    "learn": ("evaluate", "max_tickets", "max_tokens", "budget_min"),
    "release": ("auto", "version_file", "min_tickets", "bar_min_tickets",
                "bar_floor_human_rate", "bar_floor_first_pass"),
    "eval": ("max_cases", "max_tokens", "budget_min", "profile", "schedule"),
    "gate": ("timeout", "mutation_duration", "mutation_report_duration", "mutation_slots",
             "lock", "check", "fixups", "protected_paths", "add_only_paths"),
    "leak_scan": ("pattern", "exclude", "extra"),
    "triage": ("url", "model", "timeout", "service", "max_tokens", "chat_template_kwargs"),
    "journal": ("max_mb", "retention"),
    "dashboard": ("port", "theme"),
    "install": ("every", "dashboard", "host", "python", "env", "dispatch_env"),
    "collaboration": ("fallback", "reasons", "components"),
    "bot_owners": ("fallback", "roles"),
    "prices": None,
    "watch": ("engine_repo", "host_failure_minutes"),
}
# Normalized numeric fields of an `llm-usage` event; a worker profile maps each to JSON paths.
USAGE_FIELDS = ("prompt_tokens", "completion_tokens", "cached_tokens", "cost")
CHECK_KEYS = ("name", "run", "exclusive", "when", "proof", "swift_package")
CHECK_TIERS = ("attempt", "pr", "release")
# Repository-owned opt-in (`proof = "mutation-v1"` on a `when = "pr"` check): High-risk PR
# gates then accept that check only from the runner's own completion record, never from
# its exit status or stdout. Unset (every existing repository) keeps exit-status behaviour.
MUTATION_PROOF = "mutation-v1"
BAND_METRICS = frozenset({
    "gate_failure_rate",
    "gate_failures_by_check",
    "gate_failures_by_test",
    "ready_for_human_rate",
    "claim_to_merge_hours",
    "rework_rounds",
    "revert_rate_by_tier",
})
BAND_TIERS = frozenset({"log", "diagnose", "act"})
ROUTE_REASONS = ("requirements", "implementation", "ci", "unknown")
# GitHub login, or `@org/team`. Syntax only: never proof of membership or authorization.
OWNER = re.compile(r"@?(?P<login>[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)|(?P<team>@[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9_.-]{1,100})")
# Vetted non-human accounts only; login syntax and naming conventions do not prove bot ownership.
BOT_OWNER_LOGINS = frozenset({"mikeroysoft-grok"})
OWNER_ROLE = re.compile(r"[A-Za-z](?:[A-Za-z0-9 -]*[A-Za-z0-9-])?")


class ConfigError(SystemExit):
    def __init__(self, msg: str) -> None:
        super().__init__(f"factory: {msg}")


@dataclass
class Check:
    """One gate check: argv run inside the worktree; nonzero exit = FAIL.

    `exclusive` checks hold the host lock (shared GPU, licence server, ...)
    so two worktrees never run them at once. `when = "pr"` checks skip the
    attempt gate and run once per PR head, before review; `when = "release"`
    checks run only from `factory gate --tier release` (CI, on a `v*` tag).
    Set `swift_package` for SwiftPM checks that accept appended repro options.
    """

    name: str
    run: list[str]
    exclusive: bool = False
    when: str = "attempt"
    proof: str | None = None
    swift_package: Path | None = None

    @property
    def mutation(self) -> bool:
        """It runs mutants, whatever the repository calls it."""
        return self.name == "mutation" or self.proof == MUTATION_PROOF or "scripts/mutation.py" in self.run


@dataclass(frozen=True)
class BandRule:
    kind: str
    tier: str
    count: int
    span: int
    sigma: float | None = None
    min_tickets: int = 1


@dataclass(frozen=True)
class Band:
    metric: str
    window_days: int
    rules: tuple[BandRule, ...]


@dataclass(frozen=True)
class WorkerSpec:
    profile: str
    argv: list[str]  # host `worker_wrap` first, then the launched profile command, expanded
    model: str | None
    version: str | None
    env: dict[str, str]
    transcript: str | None
    wrap: int  # leading `argv` entries that are the host wrapper
    source: str  # config layer whose `command` is launched (so also the model's); never a value from it


@dataclass
class Config:
    root: Path  # main checkout of the target repository (never a worktree)
    repo: str  # GitHub "owner/name"
    upstream: str | None = None  # remote whose main syncs into ours; None disables
    main: str = "main"
    max_active: int = 2
    max_attempts: int = 3
    budget_min: int = 90  # working minutes per pass over a ticket; measured gate/review time extends it
    budget_cap_min: int = 1440  # hard total minutes per ticket generation, gates and reviews included
    idle_timeout: float = 30  # minutes without worker log output or worktree change = stuck; 0 off
    exit_grace: float = 300  # seconds a done (handoff/commit) worker may stay quiet before termination; 0 off
    review_rounds: int = 1  # REVISE -> worker -> re-review cycles before escalating
    engine_yield_for_update: bool = False
    signoff: bool = True  # `git commit -s`; Signed-off-by trailer on merges
    cost_pattern: str | None = None  # regex with one capture: dollars in the worker log
    workers: dict[str, list[str]] = field(
        default_factory=lambda: {"default": DEFAULT_WORKER, LABEL_CHORE: DEFAULT_CHORE_WORKER}
    )
    worker_when: dict[str, str] = field(default_factory=dict)
    # Per worker profile: a ticket label selected by a structured `when` rule.
    worker_select_label: dict[str, str] = field(default_factory=dict)
    # Per worker profile: environment applied only to that worker process.
    worker_env: dict[str, dict[str, str]] = field(default_factory=dict)
    # Per worker profile: pinned release version recorded with its lifecycle evidence.
    worker_version: dict[str, str] = field(default_factory=dict)
    # Per worker label: JSON paths read from its log (see `usage_spec`); absent = cost_pattern only.
    worker_usage: dict[str, dict] = field(default_factory=dict)
    # Per worker label: compatible persisted transcript format; absent defaults by executable.
    worker_transcript: dict[str, str] = field(default_factory=dict)
    # Per worker label: health/auth probe argv run before each pass; absent = no probe.
    worker_probe: dict[str, list[str]] = field(default_factory=dict)
    # Per worker label: the config layer that defined it; absent = built-in default.
    worker_source: dict[str, str] = field(default_factory=dict)
    # Host `[prices."<model>"]`: USD per million prompt/completion/cached tokens; empty = no priced dollars.
    prices: dict[str, dict] = field(default_factory=dict)
    # Host-only argv prefix for every worker launch: a trusted operator executable, not a sandbox.
    worker_wrap: list[str] = field(default_factory=list)
    reviewer: list[str] = field(default_factory=lambda: list(DEFAULT_REVIEWER))
    # None preserves executable-based compatibility for the built-in OMP reviewer.
    reviewer_json_mode: bool | None = None
    review_policy: str = "REVIEW.md"
    second_reviewer: list[str] = field(default_factory=lambda: list(DEFAULT_SECOND_REVIEWER))
    manager: list[str] | None = None
    manager_rounds: int = 1
    manager_review: str = "escalated"
    manager_stale_days: int = 7
    # Ceilings for the fleet manager (`district manage`) raising `max_active`/`budget_min`; None = no cap.
    manager_max_active_cap: int | None = None
    manager_budget_min_cap: int | None = None
    learn_evaluate: bool = False
    learn_max_tickets: int = 3
    learn_max_tokens: int = 100_000
    learn_budget_min: int = 30
    eval_max_cases: int = 20
    eval_max_tokens: int = 2_000_000
    eval_budget_min: int = 720
    eval_profile: str = "default"
    eval_schedule: bool = False
    release_auto: bool = False
    release_version_file: str = "factory/__init__.py"
    release_min_tickets: int = 5
    release_bar_min_tickets: int = 20
    release_bar_floor_human_rate: float = 0.10
    release_bar_floor_first_pass: float = 0.90
    checks: list[Check] = field(default_factory=list)
    fixups: list[list[str]] = field(default_factory=list)
    protected_paths: list[str] = field(default_factory=list)
    add_only_paths: list[str] = field(default_factory=list)
    check_timeout: int = 1200
    mutation_duration: float | None = None  # total seconds for an opted PR mutation proof check
    mutation_report_duration: float | None = None  # total seconds for the report-only PR mutation check
    mutation_slots: int | None = None  # host-wide concurrent PR mutation runs; None = uncapped
    lock: Path = Path("/tmp/factory.lock")  # host-wide: one GPU, many repos
    leak_pattern: str | None = DEFAULT_LEAK_PATTERN
    leak_exclude: list[str] = field(default_factory=list)
    llm_url: str = DEFAULT_LLM_URL
    llm_model: str = DEFAULT_LLM_MODEL
    triage_timeout: int = 60  # seconds per triage model request
    triage_max_tokens: int = 2048
    triage_chat_template_kwargs: dict | None = None
    triage_service: str | None = None  # systemd user service restarted by the optional liveness probe
    manager_model: str | None = None  # dashboard's no-tools OMP briefing; never a command
    dashboard_port: int = 8765
    dashboard_theme: Path | None = None  # CSS file served after the built-in stylesheet
    journal_max_mb: int = 64  # events.jsonl rotates into events.jsonl.N.gz past this size
    journal_retention: int = 8  # gzip segments kept; older closed-execution lifecycle rows are dropped
    install: dict = field(default_factory=lambda: dict(DEFAULT_INSTALL))  # `factory install` defaults
    # `[collaboration]`: human decision owners for `factory plan route`; None = section absent (legacy behaviour).
    collaboration: dict | None = None
    # Host-only role aliases and delivery fallback; absent preserves explicit login/team routing.
    bot_owners: dict | None = None
    # `[watch].engine_repo`: where `factory watch` files engine/runtime failures from every install.
    watch_engine_repo: str = ENGINE_REPO
    watch_host_failure_minutes: int = 60
    watch_bands: list[Band] = field(default_factory=list)
    raw_repo: dict = field(default_factory=dict)  # the committed file alone, before host layering
    host_name: str | None = None
    triage_host: str | None = None
    land_host: str | None = None
    release_host: str | None = None
    claim_ttl: str = "2h"

    @property
    def claim_ttl_seconds(self) -> int:
        if not isinstance(self.claim_ttl, str) or re.fullmatch(r"(?:\d+[smhd])+", self.claim_ttl) is None:
            raise ConfigError("claim_ttl must be a duration using s, m, h, or d (for example, 2h)")
        multipliers = {"s": 1, "m": 60, "h": 3600, "d": 86400}
        seconds = sum(int(value) * multipliers[unit]
                      for value, unit in re.findall(r"(\d+)([smhd])", self.claim_ttl))
        if seconds <= 0:
            raise ConfigError("claim_ttl must be a positive duration")
        return seconds

    @property
    def name(self) -> str:
        return self.repo.rsplit("/", 1)[-1]

    @property
    def factory(self) -> Path:
        """On-disk state: worktrees, locks, logs, prompts. Gitignored."""
        return self.root / ".factory"

    @property
    def unit(self) -> str:
        """systemd user-unit stem: `<unit>.timer`, `<unit>.service`, `<unit>-dashboard.service`."""
        return f"factory-{self.name}"

    def worker_key(self, labels: set[str]) -> str:
        """The `[workers]` profile that owns these ticket labels (first match wins)."""
        return next(
            (
                key for key in self.workers
                if (key in labels and key not in self.worker_select_label) or self.worker_select_label.get(key) in labels
            ),
            "default",
        )

    def worker(self, labels: set[str], prompt: Path, cwd: Path) -> list[str]:
        """argv for the worker profile that owns these ticket labels."""
        return self.worker_command(self.worker_key(labels), prompt, cwd)

    def worker_command(self, worker: str, prompt: Path, cwd: Path) -> list[str]:
        """Expanded configured argv for a worker profile; `worker_spec` is what launch runs."""
        return expand([*self.worker_wrap, *self.workers[worker]], prompt=str(prompt), cwd=str(cwd),
                      root=str(self.root), repo=self.repo, home=str(Path.home()))

    def worker_model(self, worker: str) -> str | None:
        """Explicit model of the launched command, or None when the command leaves it implicit."""
        return self.worker_spec(worker, Path("{prompt}"), Path("{cwd}")).model

    def worker_spec(self, worker: str, prompt: Path, cwd: Path) -> WorkerSpec:
        """Everything one launch of `worker` uses; selection, audit and launch read this value."""
        argv = self.worker_command(worker, prompt, cwd)
        return WorkerSpec(
            profile=worker,
            argv=argv,
            model=command_model(argv[len(self.worker_wrap):]),
            version=self.worker_version.get(worker),
            env=self.worker_environment(worker, prompt, cwd),
            transcript=self.worker_transcript.get(worker),
            wrap=len(self.worker_wrap),
            source=self.worker_source.get(worker, "Built-in default"),
        )

    def worker_environment(self, worker: str, prompt: Path, cwd: Path) -> dict[str, str]:
        """Expanded environment overrides for one selected worker profile."""
        values = {"prompt": str(prompt), "cwd": str(cwd), "root": str(self.root),
                  "repo": self.repo, "home": str(Path.home())}
        return {key: expand([value], **values)[0] for key, value in self.worker_env.get(worker, {}).items()}

    def review_cmd(self, prompt: str) -> list[str]:
        return expand(self.reviewer, prompt=prompt)

    def second_review_cmd(self, prompt: str) -> list[str]:
        return expand(self.second_reviewer, prompt=prompt)

    def manager_cmd(self, prompt_path: Path, cwd: Path) -> list[str]:
        """Expand the manager's prompt file, matching the worker transport."""
        argv = self.manager or []
        if argv and Path(argv[0]).name == "omp" and "{prompt}" in argv:
            raise ConfigError('manager.command: use "@{prompt}" instead of bare "{prompt}" for omp')
        return expand(argv, prompt=str(prompt_path), cwd=str(cwd))


def expand(argv: list[str], **values: str) -> list[str]:
    """Substitute `{name}` placeholders; literal braces elsewhere are left alone."""
    out = []
    for arg in argv:
        for key, val in values.items():
            arg = arg.replace("{" + key + "}", val)
        out.append(arg)
    return out


def command_model(command: list[str]) -> str | None:
    """Explicit ``--model`` value, or None when the command leaves it implicit."""
    for index, value in enumerate(command):
        if value == "--model" and index + 1 < len(command):
            model = command[index + 1]
            return model if model and not model.startswith("-") else None
        if value.startswith("--model="):
            return value.split("=", 1)[1] or None
    return None



def git(root: Path | None, *args: str) -> str:
    cmd = ["git", *(("-C", str(root)) if root else ()), *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise ConfigError(f"`{' '.join(cmd)}` failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def repo_root(start: Path | None = None) -> Path:
    """Main checkout root, even when called from inside one of its worktrees."""
    common = git(start, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common).parent


def remote_slug(root: Path, remote: str) -> str:
    url = git(root, "remote", "get-url", remote)
    if "github.com" not in url:
        raise ConfigError(f"remote `{remote}` ({url}) is not on github.com; set [repo].slug")
    return url.rsplit("github.com", 1)[-1].strip(":/").removesuffix(".git")


def host_config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "factory" / "config.toml"


def host_config() -> dict:
    path = host_config_path()
    if not path.exists():
        return {}
    try:
        return tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def engine_commit() -> str | None:
    """Source commit of the installed engine: District's `[defaults.engine].sha`,
    else the uv install's source directory, which District names by commit."""
    engine = host_config().get("defaults", {}).get("engine", {})
    if isinstance(engine, dict) and isinstance(engine.get("sha"), str) and engine["sha"]:
        return engine["sha"]
    try:
        url = json.loads(metadata.distribution("factory").read_text("direct_url.json") or "{}").get("url", "")
    except (metadata.PackageNotFoundError, ValueError):
        return None
    name = url.rstrip("/").rsplit("/", 1)[-1]
    return name if re.fullmatch(r"[0-9a-f]{40}", name) else None


def engine_target() -> str | None:
    """District's recorded CI-green target; never resolve refs or CI in Factory."""
    engine = host_config().get("defaults", {}).get("engine", {})
    target = engine.get("target") if isinstance(engine, dict) else None
    return target if isinstance(target, str) and re.fullmatch(r"[0-9a-f]{40}", target) else None


def engine_drift(cfg: Config) -> str | None:
    """Warning when `cfg.root` is factory's own source and origin/<main> is not the installed engine."""
    try:
        name = tomllib.loads((cfg.root / "pyproject.toml").read_text()).get("project", {}).get("name")
    except (OSError, tomllib.TOMLDecodeError):
        return None
    commit = engine_commit() if name == "factory" else None
    if commit is None:
        return None
    main = subprocess.run(
        ["git", "-C", str(cfg.root), "rev-parse", "--verify", "--quiet", f"origin/{cfg.main}"],
        capture_output=True, text=True, check=False,
    ).stdout.strip()
    if not main or main.startswith(commit):
        return None
    return (f"installed {commit[:12]} differs from origin/{cfg.main} {main[:12]}; "
            "merged engine changes are not installed")


def local_endpoint(url: str) -> bool:
    """Whether an HTTP endpoint is explicitly loopback or on a private IP network."""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if parsed.scheme not in {"http", "https"} or not host:
            return False
        if host.casefold() == "localhost":
            return True
        address = ipaddress.ip_address(host)
    except (TypeError, ValueError, UnicodeError):
        return False
    return address.is_loopback or address.is_private


def host_filter(table: dict) -> dict:
    """Keep only the host-owned tables, nested keys, and scalars of one host section."""
    out = {k: table[k] for k in HOST_SCALARS if k in table}
    out.update({k: table[k] for k in HOST_TABLES if isinstance(table.get(k), dict)})
    for name, keys in HOST_KEYS.items():
        sub = table.get(name)
        if isinstance(sub, dict) and (kept := {k: sub[k] for k in keys if k in sub}):
            out[name] = kept
    return out


def merge(base: dict, over: dict) -> dict:
    """Recursive on dicts; scalars and lists in `over` replace."""
    out = dict(base)
    for k, v in over.items():
        out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def unknown_keys(raw: dict) -> list[str]:
    """Dotted paths in a `.factory.toml`-shaped dict the loader does not read."""
    out = []
    for table, val in raw.items():
        if table in HOST_SCALARS:
            continue
        if table not in KNOWN_KEYS:
            out.append(table)
            continue
        known = KNOWN_KEYS[table]
        if known is None or not isinstance(val, dict):
            continue
        out += [f"{table}.{k}" for k in val if k not in known]
        if table == "gate":
            for i, c in enumerate(val.get("check", [])):
                out += [f"gate.check[{i}].{k}" for k in c if k not in CHECK_KEYS]
    return out


def owner(value: object, where: str) -> str:
    """Normalize one configured owner: `login` or `@org/team`; syntactic invalidity is a ConfigError."""
    match = OWNER.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise ConfigError(f"{where}: expected a GitHub login or @org/team, got {value!r}")
    return match["login"] or match["team"]


def bot_owner_settings(table: dict) -> dict:
    """Host role destinations must be vetted bot logins, including the unknown-role fallback."""
    if set(table) - {"fallback", "roles"}:
        raise ConfigError("bot_owners: expected only fallback and roles")
    roles = table.get("roles", {})
    if not isinstance(roles, dict) or any(
        not isinstance(role, str) or not OWNER_ROLE.fullmatch(role)
        for role in roles
    ):
        raise ConfigError("bot_owners.roles must map role names to approved bot logins")
    fallback = table.get("fallback")
    for value in (fallback, *roles.values()):
        if not isinstance(value, str) or value not in BOT_OWNER_LOGINS:
            raise ConfigError("bot_owners roles and fallback require an approved bot login")
    return {"roles": dict(roles), "fallback": fallback}


def collaboration_settings(table: object) -> dict:
    """Validate `[collaboration]`: fallback owner, per-reason owners, exact path-prefix component owners."""
    if not isinstance(table, dict):
        raise ConfigError("[collaboration] must be a table")
    out = {"fallback": None, "reasons": {}, "components": {}}
    if "fallback" in table:
        out["fallback"] = owner(table["fallback"], "collaboration.fallback")
    reasons, components = table.get("reasons", {}), table.get("components", {})
    if not isinstance(reasons, dict) or not isinstance(components, dict):
        raise ConfigError("collaboration.reasons and collaboration.components must be tables")
    for reason, value in reasons.items():
        if reason not in ROUTE_REASONS[:-1]:
            raise ConfigError(f"collaboration.reasons.{reason}: expected one of {', '.join(ROUTE_REASONS[:-1])}")
        out["reasons"][reason] = owner(value, f"collaboration.reasons.{reason}")
    for prefix, value in components.items():
        parts = prefix.strip("/").split("/")
        if not prefix or prefix.startswith("/") or "\\" in prefix or any(p in ("", ".", "..") for p in parts):
            raise ConfigError(f"collaboration.components: {prefix!r} is not a repo-relative path prefix")
        normalized = "/".join(parts)
        if normalized in out["components"]:
            raise ConfigError(f"collaboration.components: duplicate normalized prefix {normalized!r}")
        out["components"][normalized] = owner(value, f"collaboration.components.{prefix!r}")
    return out


def usage_spec(label: str, spec: object) -> dict:
    """Validate `workers.<label>.usage`: dotted JSON paths summed per field, a `model` path, a `match` filter."""
    where = f"workers.{label}.usage"
    if not isinstance(spec, dict) or set(spec) - {*USAGE_FIELDS, "model", "match"}:
        raise ConfigError(f"{where} must be a table of {', '.join(USAGE_FIELDS)}, model, match")
    out: dict = {}
    for key in USAGE_FIELDS:
        paths = spec.get(key, [])
        out[key] = [paths] if isinstance(paths, str) else paths
        if not isinstance(out[key], list) or not all(isinstance(p, str) and p for p in out[key]):
            raise ConfigError(f"{where}.{key} must be a JSON path or an array of paths")
    out["model"], out["match"] = spec.get("model"), spec.get("match", {})
    if out["model"] is not None and not (isinstance(out["model"], str) and out["model"]):
        raise ConfigError(f"{where}.model must be a JSON path")
    if not isinstance(out["match"], dict):
        raise ConfigError(f"{where}.match must be a table of JSON path = value")
    return out


def price_table(table: object) -> dict:
    """Validate `[prices."<model>"]`: nonnegative USD per million `prompt`, `completion`, optional `cached` tokens."""
    if not isinstance(table, dict):
        raise ConfigError("[prices] must be a table")
    for model, price in table.items():
        if (
            not isinstance(price, dict) or not {"prompt", "completion"} <= set(price) <= {"prompt", "completion", "cached"}
            or any(isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0 for v in price.values())
        ):
            raise ConfigError(f"prices.{model!r} needs nonnegative prompt and completion (optional cached) USD per million tokens")
    return table


def manager_settings(table: dict) -> tuple[list[str] | None, str | None]:
    """Normalize manager argv and select the read-only briefing model; never execute."""
    if not isinstance(table, dict):
        raise ConfigError("[manager] must be a table")
    model = table.get("model")
    command = None
    if "command" in table:
        command = table["command"]
        if isinstance(command, str):
            try:
                command = shlex.split(command)
            except ValueError as exc:
                raise ConfigError(f"manager.command: {exc}") from exc
        if not isinstance(command, list) or not all(isinstance(arg, str) for arg in command):
            raise ConfigError("manager.command must be an argv array or command string")
    if model is None and command:
        for i, arg in enumerate(command):
            if arg == "--model":
                if i + 1 == len(command):
                    raise ConfigError("manager.command: --model needs a value")
                model = command[i + 1]
            elif arg.startswith("--model="):
                model = arg.split("=", 1)[1]
    if model is not None and (
        not isinstance(model, str) or not model or len(model) > 200
        or model.startswith("-") or any(c.isspace() or ord(c) < 32 for c in model)
    ):
        raise ConfigError("manager.model must be a nonempty model selector (≤ 200 chars, no whitespace)")
    return command, model


def band_settings(path: Path) -> list[Band]:
    """Strict schema-1 control bands. Missing means disabled; every threshold is committed."""
    if not path.exists():
        return []
    try:
        raw = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    if (
        set(raw) != {"schema_version", "band"}
        or type(raw.get("schema_version")) is not int
        or raw["schema_version"] != 1
    ):
        raise ConfigError(f"{path}: needs schema_version = 1 and one or more [[band]] tables")
    tables = raw.get("band")
    if not isinstance(tables, list) or not tables:
        raise ConfigError(f"{path}: band must be a nonempty array of tables")
    bands = []
    for index, table in enumerate(tables):
        where = f"{path}: band[{index}]"
        if not isinstance(table, dict) or set(table) != {"metric", "window_days", "rules"}:
            raise ConfigError(f"{where} needs exactly metric, window_days and rules")
        metric, window, rules = table["metric"], table["window_days"], table["rules"]
        if not isinstance(metric, str) or metric not in BAND_METRICS:
            raise ConfigError(f"{where}.metric must be one of {', '.join(sorted(BAND_METRICS))}")
        if isinstance(window, bool) or not isinstance(window, int) or window < 1:
            raise ConfigError(f"{where}.window_days must be a positive integer")
        if not isinstance(rules, list) or not rules:
            raise ConfigError(f"{where}.rules must be a nonempty array")
        parsed = []
        for rule_index, rule in enumerate(rules):
            rule_where = f"{where}.rules[{rule_index}]"
            if not isinstance(rule, dict):
                raise ConfigError(f"{rule_where} must be a table")
            kind = rule.get("kind")
            expected = {"kind", "tier", "count", "span", "sigma"} if kind == "sigma" else {
                "kind", "tier", "count", "span"
            }
            if "min_tickets" in rule:
                expected.add("min_tickets")
            if not isinstance(kind, str) or kind not in {"sigma", "same_side"} or set(rule) != expected:
                raise ConfigError(
                    f"{rule_where} needs kind, tier, count, span"
                    + (", sigma for kind = \"sigma\"" if kind == "sigma" else "")
                    + " and optional min_tickets"
                )
            tier, count, span = rule["tier"], rule["count"], rule["span"]
            if not isinstance(tier, str) or tier not in BAND_TIERS:
                raise ConfigError(f"{rule_where}.tier must be log, diagnose or act")
            if (
                isinstance(count, bool) or not isinstance(count, int) or count < 1
                or isinstance(span, bool) or not isinstance(span, int)
                or count > span or span > window
            ):
                raise ConfigError(f"{rule_where}: require 1 <= count <= span <= window_days")
            sigma = rule.get("sigma")
            if kind == "sigma" and (
                isinstance(sigma, bool) or not isinstance(sigma, (int, float))
                or not math.isfinite(sigma) or sigma <= 0
            ):
                raise ConfigError(f"{rule_where}.sigma must be positive and finite")
            min_tickets = rule.get("min_tickets", 1)
            if isinstance(min_tickets, bool) or not isinstance(min_tickets, int) or min_tickets < 1:
                raise ConfigError(f"{rule_where}.min_tickets must be a positive integer")
            if "min_tickets" in rule and (
                metric != "gate_failures_by_test" or tier != "act"
            ):
                raise ConfigError(
                    f"{rule_where}.min_tickets is only valid for gate_failures_by_test act rules"
                )
            parsed.append(BandRule(
                kind, tier, count, span, float(sigma) if sigma is not None else None, min_tickets,
            ))
        bands.append(Band(metric, window, tuple(parsed)))
    if len({band.metric for band in bands}) != len(bands):
        raise ConfigError(f"{path}: band metrics must be unique")
    return bands


def load(start: Path | None = None, *, worktree: bool = False) -> Config:
    """Load `<root>/.factory.toml` over the host layer; every key optional except a resolvable repo slug."""
    root = Path(git(start, "rev-parse", "--show-toplevel")) if worktree else repo_root(start)
    path = root / CONFIG_NAME
    raw: dict = {}
    if path.exists():
        try:
            raw = tomllib.loads(path.read_text())
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{path}: {exc}") from exc
    slug = raw.get("repo", {}).get("slug") or remote_slug(root, "origin")
    host = host_config()
    host_sections = (host.get("defaults", {}), host.get("repo", {}).get(slug, {}))
    for section in host_sections:
        for table in ("worker_wrap", "bot_owners"):
            if table in section and not isinstance(section[table], dict):
                raise ConfigError(f"{host_config_path()}: {table} must be a table")
    layered = merge(host_filter(host_sections[0]), host_filter(host_sections[1]))
    host_review = layered.get("review", {})
    raw, raw_repo = merge(layered, raw), raw
    for key in HOST_SCALARS:
        if key in raw_repo:
            raise ConfigError(f"{path}: {key} is host-only; set it in {host_config_path()} "
                              f"[defaults] or [repo.\"<slug>\"]")
    repo_t, dispatch, workers = raw.get("repo", {}), raw.get("dispatch", {}), raw.get("workers", {})
    gate, leak, triage, dash = raw.get("gate", {}), raw.get("leak_scan", {}), raw.get("triage", {}), raw.get("dashboard", {})
    manager = raw.get("manager", {})
    release = raw.get("release", {})
    learn = raw.get("learn", {})
    evaluation = raw.get("eval", {})
    if not isinstance(learn, dict):
        raise ConfigError("[learn] must be a table")
    if not isinstance(release, dict):
        raise ConfigError("[release] must be a table")
    if not isinstance(evaluation, dict):
        raise ConfigError("[eval] must be a table")
    cfg = Config(root=root, repo=slug, raw_repo=raw_repo)
    if "bot_owners" in raw_repo:
        raise ConfigError(f"{path}: bot_owners is host-only; set it in {host_config_path()}")
    if "bot_owners" in layered:
        cfg.bot_owners = bot_owner_settings(layered["bot_owners"])
    for key in ("host_name", "triage_host", "land_host", "release_host"):
        value = layered.get(key)
        if value is not None and (
            not isinstance(value, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,44}", value) is None
        ):
            raise ConfigError(f"{key} must start with an ASCII letter or digit, contain only "
                              "ASCII letters, digits, '.', '_' or '-', and be at most 45 characters")
        setattr(cfg, key, value)
    cfg.claim_ttl = layered.get("claim_ttl", cfg.claim_ttl)
    _ = cfg.claim_ttl_seconds
    cfg.watch_bands = band_settings(root / BANDS_NAME)
    cfg.upstream = repo_t.get("upstream") or None
    cfg.main = repo_t.get("main", cfg.main)
    cfg.max_active = int(dispatch.get("max_active", cfg.max_active))
    if "max_active_cap" in raw_repo.get("dispatch", {}):
        raise ConfigError(f"{path}: dispatch.max_active_cap is host-only; set it in "
                          f'{host_config_path()} [defaults.dispatch] or [repo."<slug>".dispatch]')
    host_dispatch = layered.get("dispatch", {})
    if "max_active_cap" in host_dispatch:
        cap = host_dispatch["max_active_cap"]
        if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
            raise ConfigError("dispatch.max_active_cap must be a positive integer")
        cfg.max_active = min(cfg.max_active, cap)
    cfg.max_attempts = int(dispatch.get("max_attempts", cfg.max_attempts))
    cfg.budget_min = int(dispatch.get("budget_min", cfg.budget_min))
    cap = dispatch.get("budget_cap_min", cfg.budget_cap_min)
    if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
        raise ConfigError("dispatch.budget_cap_min must be a positive integer")
    if cfg.budget_min > cap:
        raise ConfigError(f"dispatch.budget_min ({cfg.budget_min}) must not exceed "
                          f"dispatch.budget_cap_min ({cap})")
    cfg.budget_cap_min = cap
    cfg.idle_timeout = float(dispatch.get("idle_timeout", cfg.idle_timeout))
    cfg.exit_grace = float(dispatch.get("exit_grace", cfg.exit_grace))
    if cfg.idle_timeout < 0 or cfg.exit_grace < 0:
        raise ConfigError("dispatch.idle_timeout and dispatch.exit_grace must be >= 0 (0 disables)")
    cfg.review_rounds = int(dispatch.get("review_rounds", cfg.review_rounds))
    cfg.cost_pattern = dispatch.get("cost_pattern") or None
    cfg.signoff = bool(dispatch.get("signoff", cfg.signoff))
    engine = raw.get("engine", {})
    if not isinstance(engine, dict):
        raise ConfigError("[engine] must be a table")
    host_engine = host.get("defaults", {}).get("engine", {})
    # The one shared engine's host policy is authoritative, even over a repo opt-out.
    cfg.engine_yield_for_update = engine.get("yield_for_update", cfg.engine_yield_for_update)
    if isinstance(host_engine, dict):
        cfg.engine_yield_for_update = host_engine.get("yield_for_update", cfg.engine_yield_for_update)
    if not isinstance(cfg.engine_yield_for_update, bool):
        raise ConfigError("engine.yield_for_update must be true or false")
    if workers:
        if "default" not in workers:
            raise ConfigError(f"{path}: [workers] needs a `default` command")
        cfg.workers = {}
        for label, entry in workers.items():
            command = entry.get("command") if isinstance(entry, dict) else entry
            when = entry.get("when", "") if isinstance(entry, dict) else ""
            if not isinstance(command, list) or not command or any(not isinstance(arg, str) for arg in command) or not command[0]:
                raise ConfigError(f"{path}: workers.{label} needs a non-empty command argv")
            if isinstance(when, dict):
                if set(when) != {"label"} or not isinstance(when.get("label"), str) or not when["label"].strip():
                    raise ConfigError(f"{path}: workers.{label}.when needs exactly one non-empty label")
                cfg.worker_select_label[label] = when["label"]
                when = f"Ticket has label `{when['label']}`."
            elif not isinstance(when, str):
                raise ConfigError(f"{path}: workers.{label}.when must be text or {{ label = \"...\" }}")
            cfg.workers[label] = command
            if isinstance(entry, dict) and "env" in entry:
                environment = entry["env"]
                if (
                    not isinstance(environment, dict)
                    or any(
                        not isinstance(key, str) or not key or "=" in key or "\0" in key
                        or not isinstance(value, str) or "\0" in value
                        for key, value in environment.items()
                    )
                ):
                    raise ConfigError(f"workers.{label}.env must map valid environment names to text")
                cfg.worker_env[label] = environment
            if isinstance(entry, dict) and "version" in entry:
                version = entry["version"]
                if not isinstance(version, str) or not version.strip() or any(ord(char) < 32 for char in version):
                    raise ConfigError(f"workers.{label}.version must be non-empty text without control characters")
                cfg.worker_version[label] = version
            if isinstance(entry, dict) and "usage" in entry:
                cfg.worker_usage[label] = usage_spec(label, entry["usage"])
            if isinstance(entry, dict) and "transcript" in entry:
                transcript = entry["transcript"]
                if transcript != "omp-session":
                    raise ConfigError(f"workers.{label}.transcript must be \"omp-session\"")
                cfg.worker_transcript[label] = transcript
            if isinstance(entry, dict) and "probe" in entry:
                probe = entry["probe"]
                if not isinstance(probe, list) or not probe or any(not isinstance(arg, str) or not arg for arg in probe):
                    raise ConfigError(f"{path}: workers.{label}.probe needs a non-empty argv array of strings")
                cfg.worker_probe[label] = probe
            if when:
                cfg.worker_when[label] = when
    for label in cfg.workers:
        # Layers merge per key: the effective command is the highest layer's that sets one.
        cfg.worker_source[label] = next(
            (name for name, layer in (("Repository", raw_repo), ("Host repository override", host_sections[1]),
                                      ("Host default", host_sections[0]))
             if isinstance(layer.get("workers"), dict) and (
                 isinstance(entry := layer["workers"].get(label), list)
                 or (isinstance(entry, dict) and "command" in entry))),
            "Built-in default",
        )
    if "worker_wrap" in raw_repo:
        raise ConfigError(f"{path}: [worker_wrap] is host-only; set it in {host_config_path()} "
                          "[defaults.worker_wrap] or [repo.\"<slug>\".worker_wrap]")
    wrap = raw.get("worker_wrap", {})
    if "command" in wrap:
        command = wrap["command"]
        if not isinstance(command, list) or not command or any(not isinstance(a, str) for a in command) or not command[0]:
            raise ConfigError("worker_wrap.command needs a non-empty argv array of strings")
        cfg.worker_wrap = command
    if "second_command" in raw_repo.get("review", {}):
        raise ConfigError(f"{path}: review.second_command is host-only; set it in "
                          f"{host_config_path()} [defaults.review] or "
                          f"[repo.\"<slug>\".review]")
    review = raw.get("review", {})
    if "command" in review:
        cfg.reviewer = list(review["command"])
    if "second_command" in host_review:
        command = host_review["second_command"]
        if not isinstance(command, list) or not command or any(
            not isinstance(arg, str) for arg in command
        ) or not command[0]:
            raise ConfigError("review.second_command needs a non-empty argv array of strings")
        cfg.second_reviewer = list(command)
    json_mode = review.get("json_mode")
    if json_mode is not None and type(json_mode) is not bool:
        raise ConfigError("review.json_mode must be true or false")
    cfg.reviewer_json_mode = json_mode
    policy = review.get("policy", cfg.review_policy)
    if (
        not isinstance(policy, str)
        or not policy
        or Path(policy).is_absolute()
        or ".." in Path(policy).parts
    ):
        raise ConfigError("review.policy must be a nonempty repository-relative path")
    cfg.review_policy = policy
    cfg.manager, cfg.manager_model = manager_settings(manager)
    cfg.manager_rounds = int(manager.get("rounds", cfg.manager_rounds))
    cfg.manager_review = manager.get("review", cfg.manager_review)
    if cfg.manager_review not in ("escalated", "all"):
        raise ConfigError("manager.review must be escalated or all")
    cfg.manager_stale_days = manager.get("stale_days", cfg.manager_stale_days)
    if type(cfg.manager_stale_days) is not int or cfg.manager_stale_days <= 0:
        raise ConfigError("manager.stale_days must be a positive integer")
    for key in ("max_active_cap", "budget_min_cap"):
        cap = manager.get(key)
        if cap is not None and (isinstance(cap, bool) or not isinstance(cap, int) or cap < 1):
            raise ConfigError(f"manager.{key} must be a positive integer")
        setattr(cfg, f"manager_{key}", cap)
    cfg.learn_evaluate = learn.get("evaluate", cfg.learn_evaluate)
    if type(cfg.learn_evaluate) is not bool:
        raise ConfigError("learn.evaluate must be true or false")
    for key in ("max_tickets", "max_tokens", "budget_min"):
        value = learn.get(key, getattr(cfg, f"learn_{key}"))
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ConfigError(f"learn.{key} must be a positive integer")
        setattr(cfg, f"learn_{key}", value)
    for key in ("max_cases", "max_tokens", "budget_min"):
        value = evaluation.get(key, getattr(cfg, f"eval_{key}"))
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ConfigError(f"eval.{key} must be a positive integer")
        setattr(cfg, f"eval_{key}", value)
    cfg.eval_profile = evaluation.get("profile", cfg.eval_profile)
    if not isinstance(cfg.eval_profile, str) or not cfg.eval_profile.strip():
        raise ConfigError("eval.profile must be non-empty text")
    if cfg.eval_profile not in cfg.workers:
        raise ConfigError(f"eval.profile {cfg.eval_profile!r} is not a configured worker")
    cfg.eval_schedule = evaluation.get("schedule", cfg.eval_schedule)
    if type(cfg.eval_schedule) is not bool:
        raise ConfigError("eval.schedule must be true or false")
    auto = release.get("auto", cfg.release_auto)
    version_file = release.get("version_file", cfg.release_version_file)
    min_tickets = release.get("min_tickets", cfg.release_min_tickets)
    bar_min_tickets = release.get("bar_min_tickets", cfg.release_bar_min_tickets)
    floor_human = release.get("bar_floor_human_rate", cfg.release_bar_floor_human_rate)
    floor_first = release.get("bar_floor_first_pass", cfg.release_bar_floor_first_pass)
    if type(auto) is not bool:
        raise ConfigError("release.auto must be true or false")
    if not isinstance(version_file, str) or not version_file or Path(version_file).is_absolute() or ".." in Path(version_file).parts:
        raise ConfigError("release.version_file must be a nonempty repository-relative path")
    for key, value in (("min_tickets", min_tickets), ("bar_min_tickets", bar_min_tickets)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ConfigError(f"release.{key} must be a positive integer")
    for key, value in (("bar_floor_human_rate", floor_human),
                       ("bar_floor_first_pass", floor_first)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
            raise ConfigError(f"release.{key} must be a number from 0 to 1")
    cfg.release_auto, cfg.release_version_file, cfg.release_min_tickets = auto, version_file, min_tickets
    cfg.release_bar_min_tickets = bar_min_tickets
    cfg.release_bar_floor_human_rate = float(floor_human)
    cfg.release_bar_floor_first_pass = float(floor_first)
    journal = raw.get("journal", {})
    for key in ("max_mb", "retention"):
        value = journal.get(key, getattr(cfg, f"journal_{key}"))
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ConfigError(f"journal.{key} must be a positive integer")
        setattr(cfg, f"journal_{key}", value)
    if "collaboration" in raw:
        cfg.collaboration = collaboration_settings(raw["collaboration"])
    cfg.prices = price_table(raw.get("prices", {}))
    cfg.check_timeout = int(gate.get("timeout", cfg.check_timeout))
    for key in ("mutation_duration", "mutation_report_duration"):
        if key in gate:
            duration = gate[key]
            if (
                isinstance(duration, bool) or not isinstance(duration, (int, float))
                or not math.isfinite(duration) or duration <= 60
            ):
                raise ConfigError(f"gate.{key} must be finite and greater than the 60s cleanup reserve")
            setattr(cfg, key, duration)
    if "mutation_slots" in raw_repo.get("gate", {}):
        raise ConfigError(f"{path}: gate.mutation_slots is host-only; set it in "
                          f'{host_config_path()} [defaults.gate] or [repo."<slug>".gate]')
    if "mutation_slots" in gate:
        slots = gate["mutation_slots"]
        if type(slots) is not int or slots < 1:
            raise ConfigError("gate.mutation_slots must be a positive integer")
        cfg.mutation_slots = slots
    fixups = gate.get("fixups", [])
    if not isinstance(fixups, list) or any(
        not isinstance(argv, list) or not argv
        or any(not isinstance(arg, str) or "\0" in arg for arg in argv)
        or not argv[0].strip()
        for argv in fixups
    ):
        raise ConfigError("gate.fixups must be an array of nonempty argv arrays")
    cfg.fixups = fixups
    for key in ("protected_paths", "add_only_paths"):
        paths = gate.get(key, [])
        if not isinstance(paths, list) or any(not isinstance(p, str) or not p for p in paths):
            raise ConfigError(f"gate.{key} must be an array of nonempty globs")
        setattr(cfg, key, paths)
    cfg.lock = Path(gate.get("lock", cfg.lock))
    cfg.checks = []
    for i, c in enumerate(gate.get("check", [])):
        when = c.get("when", "attempt")
        if when not in CHECK_TIERS:
            raise ConfigError(f'{path}: gate.check[{i}].when ({c.get("name")!r}) must be "attempt", "pr" or "release", got {when!r}')
        proof = c.get("proof")
        if proof is not None and (proof != MUTATION_PROOF or when != "pr"):
            raise ConfigError(f'{path}: gate.check[{i}].proof ({c.get("name")!r}) must be '
                              f'"{MUTATION_PROOF}" on a when = "pr" check, got {proof!r}')
        swift_package = c.get("swift_package")
        if swift_package is not None:
            where = f'{path}: gate.check[{i}] ({c.get("name")!r})'
            if (not isinstance(swift_package, str) or not swift_package.strip()
                    or "\0" in swift_package or Path(swift_package).is_absolute()
                    or ".." in Path(swift_package).parts):
                raise ConfigError(f"{where}: swift_package must be a repository-relative path")
            swift_package = Path(swift_package)
        cfg.checks.append(Check(c["name"], list(c["run"]), bool(c.get("exclusive", False)),
                                when, proof, swift_package))
    names = [c.name for c in cfg.checks]
    if len(set(names)) != len(names) or {"conflict-markers", "leak-scan", "protected-paths"} & set(names):
        raise ConfigError(f"{path}: gate check names must be unique and not conflict-markers/leak-scan/protected-paths")
    if "pattern" in leak:
        cfg.leak_pattern = leak["pattern"] or None
    cfg.leak_exclude = list(leak.get("exclude", []))
    extra = [section.get("leak_scan", {}).get("extra", []) for section in (*host_sections, raw_repo)]
    if any(not isinstance(e, list) or any(not isinstance(t, str) or not t for t in e) for e in extra):
        raise ConfigError("leak_scan.extra needs an array of non-empty regex strings")
    if terms := [t for e in extra for t in e]:
        cfg.leak_pattern = "|".join(p for p in (cfg.leak_pattern, *terms) if p)
    cfg.llm_url = triage.get("url", cfg.llm_url)
    cfg.llm_model = triage.get("model", cfg.llm_model)
    cfg.triage_timeout = int(triage.get("timeout", cfg.triage_timeout))
    max_tokens = triage.get("max_tokens", cfg.triage_max_tokens)
    if type(max_tokens) is not int or max_tokens < 1:
        raise ConfigError("triage.max_tokens must be a positive integer")
    cfg.triage_max_tokens = max_tokens
    if "chat_template_kwargs" in triage:
        kwargs = triage["chat_template_kwargs"]
        if not isinstance(kwargs, dict):
            raise ConfigError("triage.chat_template_kwargs must be a table")
        try:
            json.dumps(kwargs, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ConfigError("triage.chat_template_kwargs must contain JSON-compatible values") from exc
        cfg.triage_chat_template_kwargs = kwargs
    service = triage.get("service")
    if service is not None and (
        not isinstance(service, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@:-]*\.service", service) is None
    ):
        raise ConfigError("triage.service must be a systemd service unit name ending in .service")
    cfg.triage_service = service
    watch = raw.get("watch", {})
    engine_repo = watch.get("engine_repo", cfg.watch_engine_repo)
    if not isinstance(engine_repo, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", engine_repo):
        raise ConfigError(f'watch.engine_repo must be a GitHub "owner/name", got {engine_repo!r}')
    cfg.watch_engine_repo = engine_repo
    host_failure_minutes = watch.get("host_failure_minutes", cfg.watch_host_failure_minutes)
    if isinstance(host_failure_minutes, bool) or not isinstance(host_failure_minutes, int) or host_failure_minutes < 1:
        raise ConfigError("watch.host_failure_minutes must be a positive integer")
    cfg.watch_host_failure_minutes = host_failure_minutes
    cfg.dashboard_port = int(dash.get("port", cfg.dashboard_port))
    cfg.dashboard_theme = root / dash["theme"] if dash.get("theme") else None
    cfg.install = merge(DEFAULT_INSTALL, raw.get("install", {}))
    python = cfg.install["python"]
    if python is not None and (not isinstance(python, str) or not python):
        raise ConfigError("[install].python must be a non-empty path")
    cfg.install["dashboard"] = bool(cfg.install["dashboard"])
    cfg.install["env"] = {k: str(v) for k, v in cfg.install["env"].items()}
    if "dispatch_env" in cfg.install:  # optional; absent keeps cfg.install as it was
        cfg.install["dispatch_env"] = {k: str(v) for k, v in cfg.install["dispatch_env"].items()}
    lifecycle.MAX_BYTES = cfg.journal_max_mb * 1024 * 1024
    lifecycle.RETENTION = cfg.journal_retention
    return cfg


def dashboard_env(cfg: Config) -> dict[str, str]:
    """This process's environment as the dashboard unit sees it: `[install].dispatch_env`
    keys dropped, `[install].env` applied. Its `gh` is the human identity."""
    env = {k: v for k, v in os.environ.items() if k not in cfg.install.get("dispatch_env", {})}
    return {**env, **cfg.install["env"]}
