"""`factory init`, `factory doctor`, `factory install`: onboarding one repository."""

from __future__ import annotations

import argparse
import ast
import difflib
import errno
import hashlib
import ipaddress
import json
import os
import plistlib
import re
import shlex
import shutil
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path
from xml.parsers.expat import ExpatError

from factory import __version__, claims, config, lifecycle, platform_identity
from factory.config import BANDS_NAME, CONFIG_NAME, LABELS, ConfigError

TEMPLATES = Path(__file__).with_name("templates")
GITIGNORE_LINES = ("/.factory/", ".factory-prompt.md")
ISSUE_TEMPLATE = Path(".github/ISSUE_TEMPLATE/agent_task.md")
INITIATIVE_TEMPLATE = Path(".github/ISSUE_TEMPLATE/initiative.md")
WORKFLOWS = Path(".github/workflows")
CI_WORKFLOW = WORKFLOWS / "ci.yml"


def workflows(root: Path) -> list[Path]:
    return sorted(p for p in (root / WORKFLOWS).glob("*.y*ml") if p.suffix in (".yml", ".yaml"))


def sh(
    cmd: list[str],
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, check=False)


def gh_login(env: dict[str, str]) -> str:
    """`gh api user` login under `env`; raise if the lookup fails."""
    proc = subprocess.run(["gh", "api", "user", "--jq", ".login"], env=env, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _ssh_key_material(root: Path, configured: str) -> str | None:
    prefixes = ("ssh-", "ecdsa-", "sk-")
    if configured.startswith("key::"):
        configured = configured.removeprefix("key::")
    if configured.startswith(prefixes):
        parts = configured.split()
        return " ".join(parts[:2]) if len(parts) >= 2 else None
    path = Path(configured).expanduser()
    if not path.is_absolute():
        path = root / path
    candidates = [path] if path.suffix == ".pub" else [path.with_name(path.name + ".pub"), path]
    for candidate in candidates:
        try:
            parts = candidate.read_text().strip().split()
        except OSError:
            continue
        if len(parts) >= 2 and parts[0].startswith(prefixes):
            return " ".join(parts[:2])
    return None


def ssh_signing_key_status(cfg: config.Config) -> tuple[bool | None, str] | None:
    """Whether GitHub registers the SSH key Git uses to sign Factory commits."""
    if sh(["git", "config", "--get", "gpg.format"], cwd=cfg.root).stdout.strip().casefold() != "ssh":
        return None
    enabled = sh(["git", "config", "--bool", "--get", "commit.gpgsign"], cwd=cfg.root)
    if enabled.returncode or enabled.stdout.strip().casefold() != "true":
        return None
    configured = sh(["git", "config", "--get", "user.signingkey"], cwd=cfg.root).stdout.strip()
    if not configured:
        return None, "unknown_key: commit.gpgsign is enabled but user.signingkey is unset"
    material = _ssh_key_material(cfg.root, configured)
    if material is None:
        return None, f"unknown_key: cannot read configured SSH signing key {configured}"
    environment = {
        **os.environ,
        **cfg.install.get("env", {}),
        **cfg.install.get("dispatch_env", {}),
    }
    if "PATH" in os.environ:
        environment["PATH"] = os.environ["PATH"]
    try:
        login = sh(["gh", "api", "user", "--jq", ".login"], env=environment)
        if login.returncode or not login.stdout.strip():
            detail = login.stderr.strip() or "authenticated login unavailable"
            return None, f"unknown_key: could not determine dispatcher GitHub account ({detail})"
        registered = sh(
            [
                "gh", "api", f"users/{login.stdout.strip()}/ssh_signing_keys",
                "--paginate", "--jq", ".[].key",
            ],
            env=environment,
        )
    except OSError as exc:
        return None, f"could not verify configured SSH signing key with GitHub: {exc}"
    if registered.returncode:
        detail = registered.stderr.strip() or str(registered.returncode)
        return None, f"could not verify configured SSH signing key with GitHub: {detail}"
    keys = {
        " ".join(line.split()[:2])
        for line in registered.stdout.splitlines()
        if len(line.split()) >= 2
    }
    if material not in keys:
        return None, "unknown_key: configured SSH signing key is not registered on the dispatcher GitHub account"
    return True, "configured SSH signing key is registered on the dispatcher GitHub account"


def ensure_line(path: Path, line: str) -> bool:
    text = path.read_text() if path.exists() else ""
    if line in text.splitlines():
        return False
    sep = "" if not text or text.endswith("\n") else "\n"
    path.write_text(f"{text}{sep}{line}\n")
    return True


# ---------------------------------------------------------------- init


def ensure_labels(slug: str) -> list[str]:
    """Create or update the factory labels; returns one line per failure."""
    failed = []
    for name, (color, desc) in LABELS.items():
        proc = sh(["gh", "label", "create", name, "--repo", slug, "--color", color, "--description", desc, "--force"])
        if proc.returncode != 0:
            failed.append(f"{name}: {proc.stderr.strip()}")
    return failed


def init(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="factory init",
        description=f"Prepare this repository: {CONFIG_NAME}, {BANDS_NAME}, issue templates, labels.",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--no-labels", action="store_true", help="skip creating GitHub labels")
    group.add_argument("--labels-only", action="store_true", help="only ensure the labels; touch no files")
    args = parser.parse_args(argv)

    if args.labels_only:
        slug = config.load().repo
        failed = ensure_labels(slug)
        print(f"factory init: {'label creation FAILED on' if failed else f'ensured {len(LABELS)} labels on'} {slug}")
        for line in failed:
            print(f"  - {line}")
        return 1 if failed else 0

    root = config.repo_root()
    slug = config.remote_slug(root, "origin")
    done: list[str] = []

    cfg_path = root / CONFIG_NAME
    if cfg_path.exists():
        done.append(f"kept existing {CONFIG_NAME}")
    else:
        shutil.copyfile(TEMPLATES / "factory.toml", cfg_path)
        done.append(f"wrote {CONFIG_NAME}")
    bands_path = root / BANDS_NAME
    if bands_path.exists():
        done.append(f"kept existing {BANDS_NAME}")
    else:
        shutil.copyfile(TEMPLATES / BANDS_NAME, bands_path)
        done.append(f"wrote {BANDS_NAME}")

    for line in GITIGNORE_LINES:
        if ensure_line(root / ".gitignore", line):
            done.append(f"added `{line}` to .gitignore")

    for tmpl in (ISSUE_TEMPLATE, INITIATIVE_TEMPLATE):
        target = root / tmpl
        if target.exists():
            done.append(f"kept existing {tmpl}")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(TEMPLATES / tmpl.name, target)
            done.append(f"wrote {tmpl}")

    # The merge stage refuses a PR with no passing GitHub check; give every repo one.
    if workflows(root):
        done.append(f"kept existing {WORKFLOWS}/*.yml")
    else:
        (root / WORKFLOWS).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(TEMPLATES / "ci.yml", root / CI_WORKFLOW)
        done.append(f"wrote {CI_WORKFLOW}")

    if not args.no_labels:
        failed = ensure_labels(slug)
        if failed:
            done.append("label creation FAILED:\n    " + "\n    ".join(failed))
        else:
            done.append(f"ensured {len(LABELS)} labels on {slug}")

    print(f"factory init: {slug} at {root}")
    for item in done:
        print(f"  - {item}")
    print(
        "\nnext:\n"
        f"  1. edit {CONFIG_NAME}: put your real test/lint commands in [[gate.check]],\n"
        f"     and the same commands in {CI_WORKFLOW} (the merge stage needs a passing check)\n"
        f"  2. git add {CONFIG_NAME} {BANDS_NAME} .gitignore {ISSUE_TEMPLATE.parent} {WORKFLOWS} && git commit\n"
        "  3. factory doctor\n"
        "  4. factory install --dashboard   # systemd user timer, every 10 min"
    )
    return 0


# ---------------------------------------------------------------- doctor


def committed_host_keys(raw: dict) -> list[str]:
    """Host-owned tables, nested keys, and scalars present in a repo file."""
    out = [t for t in sorted(config.HOST_TABLES) if raw.get(t)]
    out += [f"{t}.{k}" for t, keys in config.HOST_KEYS.items() for k in keys if k in raw.get(t, {})]
    out += [key for key in config.HOST_SCALARS if key in raw]
    return out


def unset_repo_keys(raw: dict) -> list[str]:
    """Loader-known, repo-owned keys the file leaves at their defaults."""
    out = []
    for table, keys in config.KNOWN_KEYS.items():
        if table in config.HOST_TABLES or keys is None:
            continue
        skip = {"slug", "check", *config.HOST_KEYS.get(table, ())}
        out += [f"{table}.{k}" for k in keys if k not in skip and k not in raw.get(table, {})]
    return out


def foreign_host_keys(section: dict, *, defaults: bool = False) -> list[str]:
    """Report unsupported host tables/keys, excluding District's defaults.engine metadata."""
    out = [
        k for k, v in section.items()
        if isinstance(v, dict) and k not in config.HOST_TABLES and k not in config.HOST_KEYS
        and not (defaults and k == "engine") and not (k == "leak_scan" and set(v) <= {"extra"})
    ]
    out += [f"{t}.{k}" for t, keys in config.HOST_KEYS.items() for k in section.get(t, {}) if k not in keys]
    return out + config.unknown_keys(config.host_filter(section))


def sha256(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def template_fix(root: Path, template: Path) -> dict:
    target = root / template
    ours = target.read_bytes().decode() if target.exists() else ""
    shipped = (TEMPLATES / template.name).read_bytes().decode()
    lines = difflib.unified_diff(
        ours.splitlines(keepends=True), shipped.splitlines(keepends=True),
        fromfile=f"a/{template}", tofile=f"b/{template}",
    )
    diff = "".join(
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
        for line in lines
    )
    return {"kind": "patch", "diff": diff, "advisory": True}


def relocation_fix(cfg: config.Config, *, reveal: bool) -> dict:
    import tomlkit

    def key_paths(value: dict, prefix: str) -> list[str]:
        return [
            path
            for key, item in value.items()
            for path in (key_paths(item, f"{prefix}.{key}") if isinstance(item, dict) and item
                         else [f"{prefix}.{key}"])
        ]

    hosted = config.host_filter(cfg.raw_repo)
    tables = sorted(t for t in config.HOST_TABLES if t in hosted)
    tables += [t for t in config.HOST_KEYS if t in hosted]
    entries = [
        {"table": f"[repo.{json.dumps(cfg.repo)}.{table}]", "keys": key_paths(hosted[table], table)}
        for table in tables
    ]
    scalars = [key for key in config.HOST_SCALARS if key in hosted]
    if scalars:
        entries.insert(0, {"table": f"[repo.{json.dumps(cfg.repo)}]", "keys": scalars})
    fix = {"kind": "relocate", "tables": entries}
    if reveal:
        fix["toml"] = tomlkit.dumps({"repo": {cfg.repo: hosted}})
    return fix


def unknown_key_fix(path: Path, unknown: list[str]) -> dict:
    from bisect import bisect_right

    from tomlkit.items import AbstractTable
    from tomlkit.parser import Parser

    source = path.read_text()
    newlines = [i for i, char in enumerate(source) if char == "\n"]

    # tomlkit exposes no source spans. Capture them in preserved trivia
    # at its parser boundary, including inline tables and array-table entries.
    class LocatedParser(Parser):
        def _parse_key_value(self, parse_comment=False):
            line = bisect_right(newlines, self._idx) + 1
            key, value = super()._parse_key_value(parse_comment)
            value.trivia._factory_line = line
            return key, value

        def _parse_table(self, parent_name=None, parent=None):
            line = bisect_right(newlines, self._idx) + 1
            key, value = super()._parse_table(parent_name, parent)
            value.trivia._factory_line = line
            return key, value

    locations = {}

    def locate(value, prefix=""):
        lines = [getattr(getattr(value, "trivia", None), "_factory_line", None)]
        if isinstance(value, dict):
            container = value.value if isinstance(value, AbstractTable) else value
            for key in value:
                lines.append(locate(container.item(key), f"{prefix}.{key}" if prefix else key))
        elif isinstance(value, list):
            for i, child in enumerate(value):
                lines.append(locate(child, f"{prefix}[{i}]"))
        line = min((line for line in lines if line is not None), default=None)
        locations[prefix] = line
        return line

    locate(LocatedParser(source).parse())
    return {"kind": "keys", "keys": [{"key": key, "line": locations[key]} for key in unknown]}


def dashboard_port_error(cfg: config.Config, host: str, port: int, reason: str = "is in use") -> str:
    return (
        f'factory dashboard: port {port} on {host} {reason}; set [repo."{cfg.repo}".dashboard] port '
        f"in {config.host_config_path()} (each factory needs its own port)"
    )


def _listener_conflicts(local: str, target: str) -> bool:
    address = local.rpartition(":")[0].strip("[]").split("%", 1)[0]
    if address == "*":
        return True
    try:
        listener = ipaddress.ip_address(address)
        requested = ipaddress.ip_address(target)
    except ValueError:
        return True
    if listener.version == 6 and listener.ipv4_mapped:
        listener = listener.ipv4_mapped
    if listener.version != requested.version:
        return listener.is_unspecified
    return listener.is_unspecified or requested.is_unspecified or listener == requested


def _wildcard_held(port: int) -> bool:
    """Whether a wildcard listener covers IPv4 `port`; raises OSError when it cannot tell."""
    covers_ipv4 = True  # IPv4 is probed first; a dual-stack holder also collides there.
    for family, address in ((socket.AF_INET, "0.0.0.0"), (socket.AF_INET6, "::")):
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if family == socket.AF_INET6:
                probe.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            try:
                probe.bind((address, port))
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE:
                    raise
                return covers_ipv4
        covers_ipv4 = False
    return False


def _dashboard_port_check(cfg: config.Config, host: str, port: int) -> tuple[bool, str]:
    unit = f"{cfg.unit}-dashboard.service"
    try:
        target = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)[0][4]
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    except OSError as exc:
        return False, dashboard_port_error(cfg, host, port, f"cannot be bound: {exc.strerror or exc}")

    with probe:
        try:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(target)
            # BSD SO_REUSEADDR lets this specific bind succeed beside a listening
            # wildcard (`0.0.0.0`, dual-stack `::`) that still serves the address.
            collision = platform_identity.darwin() and _wildcard_held(port)
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                return False, dashboard_port_error(cfg, host, port, f"cannot be bound: {exc.strerror or exc}")
            collision = True

        # Darwin has no `ss`. The target bind and absence of an IPv4 wildcard
        # collision are positive evidence that nothing serves the IPv4 host:port.
        # (A `0.0.0.0` host collides with its own held probe and stays closed.)
        if not collision and platform_identity.darwin():
            return True, f"available on {host}"

        # Keep a free probe held through `ss`; the later install-to-service bind
        # remains inherently racy. A collision that vanishes here fails closed.
        try:
            listeners = sh(["ss", "-ltnp", f"sport = :{port}"])
        except OSError as exc:
            return False, dashboard_port_error(cfg, host, port, _ss_failure(exc))
        if listeners.returncode != 0:
            detail = listeners.stderr.strip() or str(listeners.returncode)
            return False, dashboard_port_error(cfg, host, port, f"could not be checked (ss: {detail})")
        if not collision:
            return True, f"available on {host}"

    holders: list[tuple[str, int]] = []
    unknown = False
    for line in listeners.stdout.splitlines():
        fields = line.split(maxsplit=5)
        if not fields or fields[0] == "State" or len(fields) < 4 or not _listener_conflicts(fields[3], target[0]):
            continue
        found = re.findall(r'\("([^"]+)",pid=(\d+)', line)
        unknown |= not found
        holders.extend((name, int(pid)) for name, pid in found)
    if unknown or not holders:
        return False, dashboard_port_error(cfg, host, port, "is in use by an unknown process")

    names = ", ".join(dict.fromkeys(name for name, _ in holders))
    try:
        owner = sh(["systemctl", "--user", "show", "-p", "MainPID", "--value", unit])
    except OSError as exc:
        return False, dashboard_port_error(
            cfg, host, port, f"is in use by {names} (could not verify {unit}: {exc})"
        )
    try:
        main_pid = int(owner.stdout.strip())
    except ValueError:
        main_pid = -1
    if owner.returncode != 0 or main_pid < 0:
        detail = owner.stderr.strip() or owner.stdout.strip() or str(owner.returncode)
        return False, dashboard_port_error(
            cfg, host, port, f"is in use by {names} (could not verify {unit}: {detail})"
        )
    foreign = [name for name, pid in holders if pid != main_pid]
    if foreign or main_pid == 0:
        names = ", ".join(dict.fromkeys(foreign or (name for name, _ in holders)))
        return False, dashboard_port_error(cfg, host, port, f"is in use by {names}")
    return True, f"owned by {unit} (pid {main_pid})"


def report_stage_success(cfg: config.Config, report) -> None:
    try:
        passes = lifecycle.last_successful_passes(cfg.factory / "events.jsonl")
    except (OSError, ValueError) as exc:
        report(None, "last successful pass", f"unavailable: {exc}")
        return
    detail = "; ".join(f"{stage} {timestamp or 'never'}" for stage, timestamp in passes.items())
    report(True, "last successful pass", detail, info=True)


def second_reviewer_problem(cfg: config.Config, which) -> str | None:
    command = cfg.second_reviewer
    if not command:
        return "not configured; High-risk PRs cannot merge"
    if which(command[0]) is None:
        return f"cannot launch {command[0]}; High-risk PRs cannot merge"
    primary = config.command_model(cfg.reviewer)
    second = config.command_model(command)
    if second is None:
        return "model is not explicit; High-risk PRs cannot prove reviewer independence"
    if primary is None:
        return "primary reviewer model is not explicit; High-risk PRs cannot prove reviewer independence"
    if primary == second:
        return f"same model as primary reviewer ({second}); High-risk PRs cannot merge"
    for worker in cfg.workers:
        model = cfg.worker_model(worker)
        if model is None:
            return f"worker `{worker}` model is not explicit; High-risk PRs cannot prove reviewer independence"
        if model == primary:
            return f"worker `{worker}` uses the same model as primary reviewer ({model})"
        if model == second:
            return f"worker `{worker}` uses the same model as second reviewer ({model})"
    return None


def doctor(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="factory doctor", description="Check tools, auth, remotes, config drift, and the triage model."
    )
    parser.add_argument("--json", action="store_true", help="emit {ok, version, repo, root, rows} instead of text")
    parser.add_argument("--reveal-fix", action="store_true", help="include host TOML values in JSON fix payloads")
    args = parser.parse_args(argv)
    cfg = config.load()
    rows: list[dict] = []

    def report(status: bool | None, label: str, detail: str = "", *, info: bool = False, fix: dict | None = None) -> None:
        tag = "INFO" if info else "PASS" if status else ("WARN" if status is None else "FAIL")
        rows.append({"status": tag, "label": label, "detail": detail})
        if args.json and fix is not None:
            rows[-1]["fix"] = fix

    present = (cfg.root / CONFIG_NAME).exists()
    report(present, f"{CONFIG_NAME} present", "" if present else "run `factory init`")
    tracked = sh(["git", "ls-files", "--error-unmatch", CONFIG_NAME], cwd=cfg.root).returncode == 0
    report(True if tracked else None, f"{CONFIG_NAME} committed", "" if tracked else "commit it so clones see it")
    bands_present = (cfg.root / BANDS_NAME).exists()
    report(
        True if bands_present else None,
        f"{BANDS_NAME} present",
        "" if bands_present else "missing; control-band alarms are disabled (run `factory init`)",
    )
    bands_tracked = sh(["git", "ls-files", "--error-unmatch", BANDS_NAME], cwd=cfg.root).returncode == 0
    report(
        True if bands_tracked else None,
        f"{BANDS_NAME} committed",
        "" if bands_tracked else "commit it so clones use the reviewed thresholds and tiers",
    )

    unknown = config.unknown_keys(cfg.raw_repo)
    report(
        None if unknown else True, f"{CONFIG_NAME} keys",
        f"unknown (ignored): {', '.join(unknown)}" if unknown else "all known",
        fix=unknown_key_fix(cfg.root / CONFIG_NAME, unknown) if args.json and unknown else None,
    )
    hosted = committed_host_keys(cfg.raw_repo)
    report(
        None if hosted else True, "host settings committed",
        f"move to {config.host_config_path()}: {', '.join(hosted)}" if hosted else "none",
        fix=relocation_fix(cfg, reveal=args.reveal_fix) if args.json and hosted else None,
    )
    unset = unset_repo_keys(cfg.raw_repo)
    if unset:
        report(None, "defaults in effect", ", ".join(unset), info=True)
    report(None, "dispatch.max_active", str(cfg.max_active), info=True)
    report_stage_success(cfg, report)
    if cfg.watch_bands:
        from factory import watch

        detail = watch.baseline_status(cfg, lifecycle.read_events(cfg.factory / "events.jsonl"))
        report(None if detail else True, "watch control bands", detail or f"{len(cfg.watch_bands)} configured")

    for tmpl in (ISSUE_TEMPLATE, INITIATIVE_TEMPLATE):
        shipped, ours = sha256(TEMPLATES / tmpl.name), sha256(cfg.root / tmpl)
        report(
            True if ours == shipped else None, f"{tmpl}",
            "matches shipped template" if ours == shipped else ("missing (factory init)" if ours is None else "differs from shipped template"),
            fix=template_fix(cfg.root, tmpl) if args.json and tmpl == ISSUE_TEMPLATE and ours != shipped else None,
        )
    host = config.host_config()
    effective_host_sections = (
        host.get("defaults", {}),
        host.get("repo", {}).get(cfg.repo, {}),
    )
    if cfg.host_name is not None:
        report(True, "host_name", cfg.host_name, info=True)
    if cfg.triage_host is not None:
        report(True, "triage_host", cfg.triage_host, info=True)
    if cfg.land_host is not None:
        report(True, "land_host", cfg.land_host, info=True)
    if cfg.release_host is not None:
        report(True, "release_host", cfg.release_host, info=True)
    if cfg.host_name is not None or any(
        isinstance(section, dict) and "claim_ttl" in section
        for section in effective_host_sections
    ):
        report(True, "claim_ttl", cfg.claim_ttl, info=True)
    if host:
        sections = [("defaults", host.get("defaults", {}))] + [(f'repo."{s}"', t) for s, t in host.get("repo", {}).items()]
        foreign = [f"{name}.{k}" for name, sec in sections if isinstance(sec, dict) for k in foreign_host_keys(sec, defaults=name == "defaults")]
        report(None if foreign else True, "host config", f"ignored (not host-owned): {', '.join(foreign)}" if foreign else str(config.host_config_path()))
    if cfg.install.get("python") is not None:
        if platform_identity.darwin() and shutil.which("systemctl") is None:
            ok, detail = interpreter_probe(cfg, launchd=True)
        else:
            ok, detail = interpreter_probe(cfg)
        report(ok, "service interpreter", detail)
    if drift := config.engine_drift(cfg):
        report(None, "installed engine", drift)

    for tool in ("git", "gh"):
        report(shutil.which(tool) is not None, f"{tool} on PATH")
    auth = sh(["gh", "auth", "status"])
    report(auth.returncode == 0, "gh authenticated", "" if auth.returncode == 0 else (auth.stderr.strip().splitlines() or ["?"])[-1])
    dispatcher_environment = {
        **os.environ,
        **cfg.install["env"],
        **cfg.install.get("dispatch_env", {}),
    }
    def github_json(argv: list[str]) -> object:
        result = sh(["gh", *argv], env=dispatcher_environment)
        result.check_returncode()
        return json.loads(result.stdout)

    try:
        host_problem = claims.repository_host_problem(cfg.repo, cfg.host_name, github_json)
    except claims.HostSetupError as exc:
        host_problem = str(exc)
    report(host_problem is None, "host claims", host_problem or "repository host claims match dispatcher setup")
    if signing := ssh_signing_key_status(cfg):
        registered, detail = signing
        report(registered, "SSH signing key registered", detail)
    if dispatch_env := cfg.install.get("dispatch_env"):
        try:
            dispatcher = gh_login({**os.environ, **cfg.install["env"], **dispatch_env})
        except subprocess.CalledProcessError:
            dispatcher = ""
        try:
            dashboard = gh_login(config.dashboard_env(cfg))
        except subprocess.CalledProcessError:
            dashboard = ""
        same = dispatcher.casefold() == dashboard.casefold()
        report(
            bool(dispatcher and dashboard) and not same, "GitHub identities",
            f"dispatcher {dispatcher or '?'}, dashboard {dashboard or '?'}"
            + ("; [install].dispatch_env must select a different account" if dispatcher and same else ""),
        )
    perm = sh(["gh", "repo", "view", cfg.repo, "--json", "viewerPermission", "--jq", ".viewerPermission"])
    level = perm.stdout.strip()
    report(level in ("WRITE", "MAINTAIN", "ADMIN"), f"push access to {cfg.repo}", level or perm.stderr.strip())

    labels = sh(["gh", "label", "list", "--repo", cfg.repo, "--limit", "200", "--json", "name", "--jq", "[.[].name]"])
    try:
        have = set(json.loads(labels.stdout or "[]"))
    except ValueError:
        have = set()
    missing = sorted(set(LABELS) - have)
    report(None if missing else True, "factory labels", f"missing {', '.join(missing)} (factory init)" if missing else "all present")

    flows = workflows(cfg.root)
    placeholder = any('run: "true"' in p.read_text() for p in flows)
    report(
        None if not flows or placeholder else True, "github workflow",
        "none: the merge stage refuses PRs with no passing check (factory init writes one)" if not flows
        else (f"{CI_WORKFLOW} still runs the placeholder step; make it run the gate commands" if placeholder else ", ".join(p.name for p in flows)),
    )
    if any(check.when == "release" for check in cfg.checks):
        release_flows = [p.name for p in flows if "--tier release" in p.read_text()]
        report(
            True if release_flows else None, "release gate workflow",
            ", ".join(release_flows) if release_flows
            else f'{CONFIG_NAME} has `when = "release"` checks but no workflow runs `factory gate --tier release` on a v* tag',
        )

    admission_ok, admission_detail = scheduled_pass_admission()
    report(admission_ok, "scheduled pass admission", admission_detail)

    if cfg.upstream:
        ok = sh(["git", "remote", "get-url", cfg.upstream], cwd=cfg.root).returncode == 0
        report(ok, f"upstream remote `{cfg.upstream}`", "" if ok else "add it or unset [repo].upstream")

    # The installed service runs with the PATH baked into its unit, not the caller's.
    unit_file = unit_dir() / f"{cfg.unit}.service"
    lines = unit_file.read_text().splitlines() if unit_file.exists() else []
    unit_path = next((ln.removeprefix("Environment=PATH=") for ln in reversed(lines) if ln.startswith("Environment=PATH=")), None)
    on_path = "" if unit_path is None else f"PATH from {unit_file}"

    def which(exe: str) -> str | None:
        return shutil.which(exe, path=unit_path)

    for label, argv_t in cfg.workers.items():
        report(which(argv_t[0]) is not None, f"worker `{label}`: {argv_t[0]}", on_path)
        model = cfg.worker_model(label)
        report(model is not None, f"worker `{label}` model",
               model or "model is not explicit; pin --model in the worker command")
        probe = cfg.worker_probe.get(label)
        report(True if probe else None, f"worker `{label}` login check", f"probe: {probe[0]}" if probe else (
            f"no `[workers.{label}] probe`: its login is unverified until a launch fails, "
            "and the manager cannot choose it"))
    if cfg.worker_wrap:
        report(which(cfg.worker_wrap[0]) is not None, f"worker wrap: {cfg.worker_wrap[0]}", on_path)
    report(which(cfg.reviewer[0]) is not None, f"reviewer: {cfg.reviewer[0]}", on_path)
    second_problem = second_reviewer_problem(cfg, which)
    report(
        None if second_problem else True,
        f"second reviewer: {cfg.second_reviewer[0] if cfg.second_reviewer else 'unset'}",
        second_problem or on_path,
    )
    if not cfg.manager:
        report(None, "manager command", "[manager].command is unset; escalations get no automated diagnosis")
    else:
        problems = [
            f"missing `{{{name}}}` placeholder"
            for name in ("prompt", "cwd")
            if not any(f"{{{name}}}" in arg for arg in cfg.manager)
        ]
        if Path(cfg.manager[0]).name == "omp" and "{prompt}" in cfg.manager:
            problems.append('omp needs a prompt file; use "@{prompt}"')
        if which(cfg.manager[0]) is None:
            problems.append(f"executable not on {on_path or 'PATH'}: {cfg.manager[0]}")
        report(not problems, "manager command", "; ".join(problems) if problems else cfg.manager[0])

    if cfg.checks:
        for check in cfg.checks:
            exe = check.run[0]
            found = which(exe) is not None or (cfg.root / exe).exists()
            report(found, f"gate check `{check.name}`: {exe}{' (exclusive)' if check.exclusive else ''}", on_path)
    else:
        report(None, "gate checks", "none configured; only conflict-markers and leak-scan run")

    if cfg.signoff:
        ident = sh(["git", "config", "user.name"], cwd=cfg.root).stdout.strip()
        report(bool(ident), "git identity for Signed-off-by", ident or "set user.name/user.email")

    from factory import triage

    alive, detail = triage.probe_endpoint(cfg, opener=urllib.request.urlopen)
    report(
        True if alive else None,
        "triage model endpoint",
        f"{cfg.llm_url} ({detail})" if alive else f"{cfg.llm_url} ({detail}); `factory triage` will not run",
    )

    def timer_state(unit: str) -> str | None:
        if shutil.which("systemctl") is None:
            return None
        try:
            return sh(["systemctl", "--user", "is-active", unit]).stdout.strip()
        except OSError:
            return None

    timer = timer_state(f"{cfg.unit}.timer")
    if timer is None:
        report(None, f"systemd timer {cfg.unit}.timer", "n/a (launchd)", info=True)
    else:
        report(True if timer == "active" else None, f"systemd timer {cfg.unit}.timer", timer or "not installed (factory install)")
    if cfg.triage_service:
        probe_timer = f"{cfg.unit}-triage-probe.timer"
        active = timer_state(probe_timer)
        if active is None:
            report(None, "triage liveness probe", "n/a (launchd)", info=True)
        else:
            report(
                True if active == "active" else None,
                "triage liveness probe",
                f"{probe_timer} {active}" if active else "not installed (factory install)",
            )
    else:
        report(
            None,
            "triage liveness probe",
            "disabled; set [triage].service to a systemd user service unit",
            info=True,
        )

    port_ok, port_detail = _dashboard_port_check(cfg, cfg.install["host"], cfg.dashboard_port)
    report(port_ok, f"dashboard port {cfg.dashboard_port}", port_detail)

    from factory.workspace import access_file_problem, key_directory_problem

    key_problem = key_directory_problem(cfg.factory) or access_file_problem(cfg.factory)
    report(key_problem is None, f"{cfg.factory.name} directory safe", key_problem or "")

    fails = sum(r["status"] == "FAIL" for r in rows)
    if args.json:
        print(json.dumps({"ok": not fails, "version": __version__, "repo": cfg.repo, "root": str(cfg.root), "rows": rows}, indent=2))
        return 1 if fails else 0
    print(f"factory doctor: {cfg.repo} at {cfg.root}")
    for r in rows:
        detail = f": {r['detail']}" if r["detail"] else ""
        print(f"  {r['status']}  {r['label']}{detail}")
    print(f"\n{'FAIL' if fails else 'OK'}: {fails} blocking problem(s)")
    return 1 if fails else 0


# ---------------------------------------------------------------- install


def unit_dir() -> Path:
    return config.host_config_path().parents[1] / "systemd" / "user"


def launchd_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


def _factory_stage(arguments: list[str]) -> str | None:
    if not arguments:
        return None
    if Path(arguments[0].lstrip("-")).name == "factory":
        return arguments[1] if len(arguments) > 1 else None
    for index in range(1, len(arguments) - 2):
        if arguments[index:index + 2] == ["-m", "factory"] and all(arg.startswith("-") for arg in arguments[1:index]):
            return arguments[index + 2]
    return None


def _admission_command(arguments: list[str], stages: list[list[str]]) -> bool:
    if _factory_stage(arguments) != "drain-check" or arguments[-1] != "drain-check":
        return False
    return any(
        arguments[:-1] == command[:command.index(stage)]
        for command in stages
        if (stage := _factory_stage(command)) in ("triage", "dispatch", "watch")
    )


def _pass_label(label: str) -> bool:
    return bool(re.search(r"(?:^|\.)factory(?:[-.]|$)", label)) and not label.endswith(("-dashboard", "-triage-probe", "-eval"))


def _shell_commands(script: str) -> list[tuple[list[str], str]]:
    lexer = shlex.shlex(script, posix=True, punctuation_chars=";&|()\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    commands = []
    arguments: list[str] = []
    for token in lexer:
        if token and all(char in ";&|()\n" for char in token):
            if arguments:
                commands.append((arguments, token))
                arguments = []
        else:
            arguments.append(token)
    if arguments:
        commands.append((arguments, ""))
    return commands


def scheduled_pass_admission() -> tuple[bool, str]:
    """Audit every installed repository's pass, not only the selected repository."""
    missing = []
    checked = 0
    service_dirs = {
        unit_dir(), Path("/etc/systemd/user"), Path("/usr/local/lib/systemd/user"),
        Path("/usr/lib/systemd/user"), Path(f"/run/user/{os.getuid()}/systemd/user"),
        Path.home() / ".config/systemd/user", Path.home() / ".local/share/systemd/user",
        Path("/run/systemd/user"), Path("/etc/systemd/system"), Path("/run/systemd/system"),
        Path("/usr/local/lib/systemd/system"), Path("/usr/lib/systemd/system"),
    }
    plist_dirs = {launchd_dir(), Path("/Library/LaunchAgents"), Path("/Library/LaunchDaemons")}
    for directory in sorted(service_dirs):
        for path in sorted(directory.glob("*.service")):
            try:
                commands: dict[str, list[list[str]]] = {}
                section = ""
                for line in path.read_text().splitlines():
                    line = line.strip()
                    if line.startswith("["):
                        section = line
                    key, separator, value = line.partition("=")
                    if section != "[Service]" or not separator or key not in ("ExecCondition", "ExecStart", "ExecStopPost"):
                        continue
                    if not value:
                        commands[key] = []
                    else:
                        commands.setdefault(key, []).append(shlex.split(value))
                stages = commands.get("ExecStart", []) + commands.get("ExecStopPost", [])
                if not _pass_label(path.stem) and not any(_factory_stage(command) in ("triage", "dispatch", "watch") for command in stages):
                    continue
                checked += 1
                if not any(command and not command[0].startswith("-") and _admission_command(command, stages)
                           for command in commands.get("ExecCondition", [])):
                    missing.append(str(path))
            except (OSError, ValueError) as exc:
                if _pass_label(path.stem):
                    missing.append(f"{path} (could not audit: {exc})")
    for directory in sorted(plist_dirs):
        for path in sorted(directory.glob("*.plist")):
            try:
                job = plistlib.loads(path.read_bytes())
                if not isinstance(job, dict):
                    raise TypeError("expected plist dictionary")
                arguments = job.get("ProgramArguments", [])
                if not isinstance(arguments, list) or not all(isinstance(arg, str) for arg in arguments):
                    raise ValueError("invalid ProgramArguments")
                if arguments and Path(arguments[0]).name in ("sh", "bash", "zsh") and "-c" in arguments:
                    commands = _shell_commands(arguments[arguments.index("-c") + 1])
                else:
                    commands = [(arguments, "")]
                first_stage = next((index for index, (command, _) in enumerate(commands)
                                    if _factory_stage(command) in ("triage", "dispatch", "watch")), None)
                if first_stage is None and not _pass_label(str(job.get("Label", path.stem))):
                    continue
                checked += 1
                admitted = first_stage is not None and any(
                    _admission_command(command, [entry for entry, _ in commands[first_stage:]]) and separator == "||"
                    and (index == 0 or commands[index - 1][1] in (";", "\n"))
                    and commands[index + 1][0] == ["exit", "0"]
                    for index, (command, separator) in enumerate(commands[:first_stage])
                )
                if not admitted:
                    missing.append(str(path))
            except (OSError, ValueError, TypeError, IndexError, ExpatError, plistlib.InvalidFileException) as exc:
                if _pass_label(path.stem):
                    missing.append(f"{path} (could not audit: {exc})")
    if missing:
        return False, "missing pre-pass admission: " + ", ".join(missing)
    return True, f"all {checked} installed passes check admission before stages"


def _launchd_interval(every: str) -> int:
    scales = {"": 1, "s": 1, "sec": 1, "second": 1, "seconds": 1,
              "m": 60, "min": 60, "minute": 60, "minutes": 60,
              "h": 3600, "hr": 3600, "hour": 3600, "hours": 3600,
              "d": 86400, "day": 86400, "days": 86400, "w": 604800, "week": 604800, "weeks": 604800}
    total = 0.0
    rest = every.strip()
    while rest:
        match = re.match(r"(\d+(?:\.\d+)?)\s*([a-z]*)\s*", rest)
        if match is None or match[2] not in scales:
            raise ConfigError(f"launchd interval must be a duration such as 10min: {every}")
        total += float(match[1]) * scales[match[2]]
        rest = rest[match.end():]
    if total < 1 or not total.is_integer():
        raise ConfigError(f"launchd interval must be a positive whole number of seconds: {every}")
    return int(total)


def plists(cfg: config.Config, every: str, host: str) -> dict[str, str]:
    executable = [str(service_python(cfg)), "-P", "-m", "factory"]
    command = shlex.join(executable)
    environment = {"PATH": os.environ["PATH"], **cfg.install["env"]}
    script = (
        f"{command} drain-check || exit 0\n"
        f"{command} triage\n{command} dispatch\n"
        "status=$?\nSERVICE_RESULT=success\n"
        '[ "$status" -eq 0 ] || SERVICE_RESULT=exit-code\nexport SERVICE_RESULT\n'
        f'{command} watch\nexit "$status"\n'
    )
    jobs = {
        cfg.unit: {
            "ProgramArguments": ["/bin/sh", "-c", script],
            "StartInterval": _launchd_interval(every),
            "EnvironmentVariables": {**environment, **cfg.install.get("dispatch_env", {})},
        },
        f"{cfg.unit}-dashboard": {
            "ProgramArguments": [*executable, "dashboard", "--host", host, "--port", str(cfg.dashboard_port), "--no-open"],
            "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False},
        },
    }
    if cfg.triage_service:
        jobs[f"{cfg.unit}-triage-probe"] = {"ProgramArguments": [*executable, "triage-probe"], "StartInterval": 120}
    if cfg.eval_schedule:
        jobs[f"{cfg.unit}-eval"] = {
            "ProgramArguments": [*executable, "eval", "--profile", cfg.eval_profile, "--scheduled"],
            "StartInterval": 604800,
        }
    result = {}
    for label, values in jobs.items():
        log = str(cfg.factory / f"{label}.log")
        job = {"Label": label, "WorkingDirectory": str(cfg.root), "EnvironmentVariables": environment,
               "StandardOutPath": log, "StandardErrorPath": log, **values}
        result[f"{label}.plist"] = plistlib.dumps(job, sort_keys=False).decode()
    return result


def _launchctl(*arguments: str) -> None:
    proc = sh(["launchctl", *arguments])
    if proc.returncode != 0:
        raise ConfigError(f"launchctl {' '.join(arguments)}: {proc.stderr.strip() or proc.returncode}")


def install_launchd(cfg: config.Config, args: argparse.Namespace) -> int:
    wanted = plists(cfg, args.every, args.host)
    if not args.dashboard:
        wanted.pop(f"{cfg.unit}-dashboard.plist")
    if args.print:
        for name, body in wanted.items():
            print(f"# {name}\n{body}")
        return 0
    if shutil.which("launchctl") is None:
        raise ConfigError("launchctl not found")
    if cfg.install.get("python") is not None:
        ok, detail = interpreter_probe(cfg, launchd=True)
        if not ok:
            raise ConfigError(f"service interpreter: {detail}")
        print(f"validated service interpreter: {detail}")
    if args.dashboard:
        port_ok, port_detail = _dashboard_port_check(cfg, args.host, cfg.dashboard_port)
        if not port_ok:
            print(port_detail, file=sys.stderr)
            return 1
    directory = launchd_dir()
    domain = f"gui/{os.getuid()}"
    disabled = sh(["launchctl", "print-disabled", domain])
    if disabled.returncode != 0:
        raise ConfigError(f"cannot determine disabled launchd jobs: {disabled.stderr.strip()}")
    overrides = dict(re.findall(r'"([^"]+)"\s*=>\s*(true|false)', disabled.stdout))
    prior = {}
    optional = {f"{cfg.unit}-{suffix}.plist" for suffix in ("dashboard", "triage-probe", "eval")}
    names = set(wanted) | {name for name in optional if (directory / name).exists()}
    for name in sorted(names):
        path = directory / name
        label = name.removesuffix(".plist")
        state = sh(["launchctl", "print", f"{domain}/{label}"])
        if state.returncode != 0 and "Could not find service" not in state.stderr:
            raise ConfigError(f"cannot determine prior state of {label}: {state.stderr.strip() or state.returncode}")
        was_disabled = overrides.get(label) == "true"
        if label not in overrides and path.exists():
            try:
                was_disabled = bool(plistlib.loads(path.read_bytes()).get("Disabled", False))
            except (OSError, ValueError, ExpatError, plistlib.InvalidFileException) as exc:
                raise ConfigError(f"cannot determine prior state of {path}: {exc}") from exc
        prior[name] = (path.exists() or state.returncode == 0 or was_disabled, state.returncode == 0, was_disabled)
    directory.mkdir(parents=True, exist_ok=True)
    cfg.factory.mkdir(parents=True, exist_ok=True)
    for name in sorted(names):
        path = directory / name
        label = name.removesuffix(".plist")
        target = f"{domain}/{label}"
        existed, loaded, was_disabled = prior[name]
        if name not in wanted:
            if loaded:
                _launchctl("bootout", target)
            path.unlink()
            print(f"removed {path}")
            continue
        body = wanted[name]
        if was_disabled and label not in overrides and not args.enable:
            job = plistlib.loads(body.encode())
            job["Disabled"] = True
            body = plistlib.dumps(job, sort_keys=False).decode()
        changed = not path.exists() or path.read_text() != body
        if changed:
            path.write_text(body)
            print(f"wrote {path}")
        activate = args.enable or not existed or loaded
        if not activate:
            print(f"left paused {label}; resume with: factory install --enable")
            continue
        if loaded and changed:
            _launchctl("bootout", target)
        temporary_enable = was_disabled and loaded and changed and not args.enable
        if args.enable or temporary_enable:
            _launchctl("enable", target)
        try:
            if not loaded or changed:
                _launchctl("bootstrap", domain, str(path))
        finally:
            if temporary_enable:
                _launchctl("disable", target)
        print(f"loaded {label}")
    print(f"stop with: launchctl bootout {domain}/{cfg.unit}")
    return 0

INTERPRETER_PROBE = """
import importlib
import importlib.util
import json
import sysconfig

result = {
    "origins": {},
    "purelib": sysconfig.get_path("purelib"),
    "platlib": sysconfig.get_path("platlib"),
}
try:
    for name in ("factory", "factory.cli", "factory.drain", "factory.triage", "factory.dispatch", "factory.dashboard"):
        spec = importlib.util.find_spec(name)
        result["origins"][name] = spec.origin if spec else None
        module = importlib.import_module(name)
        result["origins"][name] = module.__file__
    import factory
    result["version"] = getattr(factory, "__version__", "unknown")
    from factory.cli import COMMANDS
    for command in ("drain-check", "triage", "triage-probe", "dispatch", "dashboard"):
        entry = COMMANDS.get(command)
        if not entry:
            raise RuntimeError(f"missing {command} command")
        module, function, _ = entry
        getattr(importlib.import_module(f"factory.{module}"), function)
except Exception as exc:
    result["error"] = f"{type(exc).__name__}: {exc}"
print(json.dumps(result))
raise SystemExit("error" in result)
"""


def service_python(cfg: config.Config) -> Path:
    """Interpreter rendered into service units; keep a configured venv symlink intact."""
    value = cfg.install.get("python")
    if value is None:
        return Path(sys.executable)
    path = Path(value).expanduser()
    return path if path.is_absolute() else cfg.root / path


def systemd_argument(value: str) -> str:
    """Render one literal ExecStart argument, without shell or systemd expansion."""
    if any(ord(char) < 32 or 127 <= ord(char) < 160 for char in value):
        raise ConfigError("service interpreter path contains a control character")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    escaped = escaped.replace("$", "$$").replace("%", "%%")
    if re.fullmatch(r"[A-Za-z0-9_./:@+-]+", value):
        return escaped
    return f'"{escaped}"'


def interpreter_probe(cfg: config.Config, *, launchd: bool = False) -> tuple[bool, str]:
    """Validate a configured interpreter under the generated services' cwd and environment."""
    python = service_python(cfg)
    try:
        systemd_argument(str(python))
    except ConfigError as exc:
        return False, str(exc)
    if not python.exists():
        return False, f"{python} does not exist"
    if not python.is_file():
        return False, f"{python} is not a file"
    if not os.access(python, os.X_OK):
        return False, f"{python} is not executable"

    command = "systemctl --user show-environment"
    lines = []
    if not launchd:
        try:
            manager = sh(["systemctl", "--user", "show-environment"])
        except (OSError, UnicodeError) as exc:
            return False, f"{command} failed: {exc}; check the user systemd manager"
        if manager.returncode:
            return False, (
                f"{command} failed: {manager.stderr.strip() or manager.returncode}; "
                "check the user systemd manager"
            )
        lines = manager.stdout.removesuffix("\n").split("\n") if manager.stdout else []
    env = {}
    for number, line in enumerate(lines, 1):
        try:
            name, separator, value = line.partition("=")
            if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise ValueError("expected NAME=VALUE")
            if name in env:
                raise ValueError(f"duplicate assignment for {name}")
            if value.startswith("$'"):
                if not re.fullmatch(
                    r"\$'(?:[^'\\\x00-\x1f]|\\(?:[abfnrtv\\'\"]|[0-7]{3}|x[0-9a-fA-F]{2}))*'",
                    value,
                ):
                    raise ValueError("invalid ANSI-C quoted value")
                values = [ast.literal_eval(value[1:])]
            else:
                values = shlex.split(value, comments=False, posix=True)
            if len(values) > 1 or (value and not values):
                raise ValueError("expected one shell-quoted value")
            decoded = values[0] if values else ""
            if "\0" in decoded:
                raise ValueError("environment value contains NUL")
            env[name] = decoded
        except (ValueError, SyntaxError) as exc:
            return False, (
                f"{command} returned invalid assignment output at line {number}: {exc}; "
                "inspect and correct the user manager environment"
            )
    env["PATH"] = os.environ["PATH"]
    env.update(cfg.install["env"])
    try:
        proc = subprocess.run(
            [str(python), "-P", "-c", INTERPRETER_PROBE],
            cwd=cfg.root, env=env, capture_output=True, text=True, check=False, timeout=10,
        )
    except subprocess.TimeoutExpired:
        return False, f"{python} probe timed out after 10 seconds"
    except OSError as exc:
        return False, f"{python} could not run: {exc}"

    try:
        result = json.loads(proc.stdout.splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        detail = " ".join((proc.stderr.strip() or f"exit {proc.returncode} without probe output").split())
        return False, f"{python} could not load Factory service commands: {detail[:500]}"

    origins = result.get("origins", {})
    location = origins.get("factory")
    version = result.get("version", "unknown")
    identity = f"Factory {version} at {location}" if location else "Factory not importable"
    details = ", ".join(
        f"{name}={origins.get(name)}"
        for name in ("factory", "factory.cli", "factory.drain", "factory.triage", "factory.dispatch", "factory.dashboard")
    )
    details += f", purelib={result.get('purelib')}, platlib={result.get('platlib')}"
    identity += f" ({details})"
    installed = [Path(result[key]) for key in ("purelib", "platlib") if result.get(key)]
    for name, origin in origins.items():
        if not origin:
            continue
        # Check both spellings: resolving alone hides lexical checkout imports,
        # while lexical checks alone miss symlinks back into the checkout. A
        # directory alias in the origin's spelling (PYTHONPATH, __path__, /var on
        # Darwin) must not hide a symlinked checkout file, so also resolve each
        # directory prefix while keeping the rest of the origin lexical.
        lexical = Path(os.path.abspath(origin))
        spellings = [(lexical, False), (Path(origin).resolve(), True)] + [
            (parent.resolve() / lexical.relative_to(parent), True) for parent in lexical.parents
        ]
        for loaded, resolve in spellings:
            root = cfg.root.resolve() if resolve else Path(os.path.abspath(cfg.root))
            package_roots = [
                path.resolve() if resolve else Path(os.path.abspath(path)) for path in installed
            ]
            if loaded.is_relative_to(root) and not any(
                loaded.is_relative_to(path) for path in package_roots
            ):
                return False, (
                    f"{python} loaded {identity}; {name} comes from the repository checkout; "
                    "remove the PYTHONPATH/import override and install Factory into the interpreter"
                )
    if proc.returncode:
        error = " ".join(
            str(result.get("error") or proc.stderr.strip() or f"exit {proc.returncode}").split()
        )
        if location:
            return False, f"{python} loaded {identity}, but service commands failed: {error[:500]}"
        return False, f"{python} could not load Factory service commands: {error[:500]} ({details})"
    return True, f"{python} loads {identity}"


def systemd_environment(key: str, value: str) -> str:
    """One `Environment=` line; systemd splits unquoted assignments on whitespace, so
    `UV_EXCLUDE_NEWER=24 hours` would set `24` and drop `hours`."""
    assignment = f"{key}={value}".replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    if re.fullmatch(r"[A-Za-z0-9_./:@+,=-]+", assignment):
        return f"Environment={assignment}\n"
    return f'Environment="{assignment}"\n'


def units(cfg: config.Config, every: str, host: str) -> dict[str, str]:
    exe = f"{systemd_argument(str(service_python(cfg)))} -P -m factory"
    # At boot the user manager's PATH is the systemd default (no ~/.local/bin),
    # so gh/omp/codex vanish; carry the installing shell's PATH into the units.
    # [install].env (host config) adds one line each: policy such as UV_EXCLUDE_NEWER.
    # [install].dispatch_env goes only into the triage+dispatcher unit: its GitHub identity.
    env = f"Environment=PATH={os.environ['PATH']}\n"
    env += "".join(systemd_environment(k, v) for k, v in cfg.install["env"].items())
    dispatch_env = env + "".join(systemd_environment(k, v) for k, v in cfg.install.get("dispatch_env", {}).items())
    result = {
        f"{cfg.unit}.service": (
            f"[Unit]\nDescription=factory triage + dispatcher for {cfg.repo} (one pass)\n\n"
            # `-` prefix: an offline triage model must not stop the dispatch pass.
            f"[Service]\nType=oneshot\nWorkingDirectory={cfg.root}\n{dispatch_env}"
            f"ExecCondition={exe} drain-check\n"
            f"ExecStart=-{exe} triage\nExecStart={exe} dispatch\n"
            # Post-pass monitor, after success or failure: systemd hands it $SERVICE_RESULT,
            # so a crashed pass files itself. `-`: the monitor never fails the unit.
            f"ExecStopPost=-{exe} watch\n"
        ),
        f"{cfg.unit}.timer": (
            f"[Unit]\nDescription=Run the factory pass for {cfg.repo} every {every}\n\n"
            f"[Timer]\nOnBootSec=5min\nOnUnitActiveSec={every}\nRandomizedDelaySec=90\n\n"
            f"[Install]\nWantedBy=timers.target\n"
        ),
        f"{cfg.unit}-dashboard.service": (
            f"[Unit]\nDescription=factory dashboard for {cfg.repo}\nAfter=network.target\n\n"
            f"[Service]\nWorkingDirectory={cfg.root}\n{env}"
            f"ExecStart={exe} dashboard --host {host} --port {cfg.dashboard_port} --no-open\n"
            f"Restart=on-failure\nRestartSec=5\n\n[Install]\nWantedBy=default.target\n"
        ),
    }
    if cfg.triage_service:
        result.update({
            f"{cfg.unit}-triage-probe.service": (
                f"[Unit]\nDescription=Probe the triage model for {cfg.repo}\n\n"
                f"[Service]\nType=oneshot\nWorkingDirectory={cfg.root}\n{env}"
                f"ExecStart={exe} triage-probe\n"
            ),
            f"{cfg.unit}-triage-probe.timer": (
                f"[Unit]\nDescription=Probe the triage model for {cfg.repo} every 2 minutes\n\n"
                "[Timer]\nOnBootSec=2min\nOnUnitActiveSec=2min\nRandomizedDelaySec=30\n\n"
                "[Install]\nWantedBy=timers.target\n"
            ),
        })
    if cfg.eval_schedule:
        profile = systemd_argument(cfg.eval_profile)
        result.update({
            f"{cfg.unit}-eval.service": (
                f"[Unit]\nDescription=Run the frozen worker eval suite for {cfg.repo}\n\n"
                f"[Service]\nType=oneshot\nWorkingDirectory={cfg.root}\n{env}"
                f"ExecStart={exe} eval --profile {profile} --scheduled\n"
            ),
            f"{cfg.unit}-eval.timer": (
                f"[Unit]\nDescription=Run the frozen worker eval suite for {cfg.repo} weekly\n\n"
                "[Timer]\nOnCalendar=weekly\nPersistent=true\nRandomizedDelaySec=30min\n\n"
                "[Install]\nWantedBy=timers.target\n"
            ),
        })
    return result


def _ss_failure(exc: OSError) -> str:
    """Reason for a dashboard-port row when `ss` could not run (defined below the doctor rows so their line numbers stay put)."""
    if isinstance(exc, FileNotFoundError) and platform_identity.darwin():
        # The bind already proved something holds the port; macOS has no `ss` to name it.
        return "is in use by an unknown process (`ss` is not available on this platform)"
    return f"could not be checked (ss: {exc})"


def systemctl(*args: str) -> None:
    proc = sh(["systemctl", "--user", *args])
    if proc.returncode != 0:
        raise ConfigError(f"systemctl --user {' '.join(args)}: {proc.stderr.strip() or proc.returncode}")


def install(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="factory install",
        description="Install systemd user units or macOS launchd agents for scheduled passes and "
        "the optional dashboard. Defaults come from [install] in the host config; "
        "[install].python selects the service interpreter. --print renders without validation.",
    )
    parser.add_argument("--every", help="dispatcher interval, systemd time span (default 10min)")
    parser.add_argument(
        "--dashboard", action=argparse.BooleanOptionalAction, help="install and start the dashboard service",
    )
    parser.add_argument(
        "--host",
        help="dashboard bind address; 0.0.0.0 exposes /api/act (mutates GitHub with your gh credentials) to the LAN",
    )
    parser.add_argument("--print", action="store_true", help="print the units instead of installing them")
    parser.add_argument(
        "--enable", action="store_true",
        help="enable and start installed units even if previously stopped or disabled",
    )
    cfg = config.load()
    parser.set_defaults(**{k: cfg.install[k] for k in ("every", "dashboard", "host")})
    args = parser.parse_args(argv)

    if platform_identity.darwin() and shutil.which("systemctl") is None:
        return install_launchd(cfg, args)

    wanted = units(cfg, args.every, args.host)
    dash_unit = f"{cfg.unit}-dashboard.service"
    probe_service = f"{cfg.unit}-triage-probe.service"
    probe_timer = f"{cfg.unit}-triage-probe.timer"
    eval_service = f"{cfg.unit}-eval.service"
    eval_timer = f"{cfg.unit}-eval.timer"
    if not args.dashboard:
        wanted.pop(dash_unit)
    if args.print:
        for name, body in wanted.items():
            print(f"# {name}\n{body}")
        return 0
    if cfg.install.get("python") is not None:
        ok, detail = interpreter_probe(cfg)
        if not ok:
            raise ConfigError(f"service interpreter: {detail}")
        print(f"validated service interpreter: {detail}")
    if shutil.which("systemctl") is None:
        raise ConfigError("systemctl not found; run `factory dispatch` from cron or by hand instead")
    if args.dashboard:
        port_ok, port_detail = _dashboard_port_check(cfg, args.host, cfg.dashboard_port)
        if not port_ok:
            print(port_detail, file=sys.stderr)
            return 1

    udir = unit_dir()
    prior = {}
    for name in wanted:
        enabled = sh(["systemctl", "--user", "is-enabled", name])
        enabled_state = enabled.stdout.strip()
        if enabled.returncode != 0 and not enabled_state:
            # Older systemd reports missing units only on stderr.
            loaded = sh(["systemctl", "--user", "show", "--property=LoadState", "--value", name])
            if loaded.returncode != 0 or loaded.stdout.strip() != "not-found":
                detail = loaded.stderr.strip() or enabled.stderr.strip() or "unit not confirmed missing"
                raise ConfigError(f"cannot determine prior state of {name}: {detail}")
            enabled_state = "not-found"
        active = sh(["systemctl", "--user", "is-active", name])
        existed = (udir / name).exists() or enabled_state != "not-found"
        prior[name] = (existed, enabled.returncode == 0, active.returncode == 0)
    udir.mkdir(parents=True, exist_ok=True)
    changed = set()  # existing units whose content differs: these get restarted
    for name, body in wanted.items():
        path = udir / name
        if path.exists() and path.read_text() == body:
            continue
        if path.exists():
            changed.add(name)
        path.write_text(body)
        print(f"wrote {path}")
    if not args.dashboard and (udir / dash_unit).exists():
        systemctl("disable", "--now", dash_unit)
        (udir / dash_unit).unlink()
        print(f"removed {udir / dash_unit}")
    if not cfg.triage_service:
        if (udir / probe_timer).exists():
            systemctl("disable", "--now", probe_timer)
        for name in (probe_service, probe_timer):
            if (udir / name).exists():
                (udir / name).unlink()
                print(f"removed {udir / name}")
    if not cfg.eval_schedule:
        if (udir / eval_timer).exists():
            systemctl("disable", "--now", eval_timer)
        for name in (eval_service, eval_timer):
            if (udir / name).exists():
                (udir / name).unlink()
                print(f"removed {udir / name}")
    systemctl("daemon-reload")
    activation = [f"{cfg.unit}.timer"]
    if cfg.triage_service:
        activation.append(probe_timer)
    if cfg.eval_schedule:
        activation.append(eval_timer)
    if args.dashboard:
        activation.append(dash_unit)
    for name in activation:
        existed, enabled, active = prior[name]
        if existed and not args.enable and not (enabled and active):
            print(f"left paused {name}; resume with: systemctl --user enable --now {name} "
                  "(or rerun factory install --enable)")
            continue
        systemctl("enable", "--now", name)
        if name in changed:
            systemctl("restart", name)
        print(f"{'restarted' if name in changed else 'started'} {name}")
    if sh(["loginctl", "show-user", "--property=Linger", "--value", Path.home().name]).stdout.strip() != "yes":
        print("hint: `loginctl enable-linger` keeps user timers running after logout and at boot")
    print(f"stop with: systemctl --user disable --now {' '.join(activation)}")
    return 0
