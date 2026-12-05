"""Isolated host identity, claim TTL, doctor, and triage-host behavior."""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, onboard, triage


class HostConfigTest(unittest.TestCase):
    def load(self, root: Path, host: dict, repo_toml: str = '[repo]\nslug = "acme/widgets"\n') -> config.Config:
        (root / config.CONFIG_NAME).write_text(repo_toml)
        with mock.patch.object(config, "repo_root", return_value=root), \
                mock.patch.object(config, "host_config", return_value=host):
            return config.load(root)

    def test_scalar_defaults_and_repo_override_layer(self) -> None:
        host = {
            "defaults": {"host_name": "default", "triage_host": "triage", "claim_ttl": "1h30m"},
            "repo": {"acme/widgets": {"host_name": "tank", "claim_ttl": "45m"}},
        }
        with tempfile.TemporaryDirectory() as directory:
            cfg = self.load(Path(directory), host)
        self.assertEqual((cfg.host_name, cfg.triage_host, cfg.claim_ttl), ("tank", "triage", "45m"))
        self.assertEqual(cfg.claim_ttl_seconds, 45 * 60)

    def test_invalid_host_identity_and_claim_ttl_are_rejected(self) -> None:
        invalid = (
            ("host_name", ""),
            ("host_name", "-tank"),
            ("host_name", "tänk"),
            ("host_name", "a" * 46),
            ("triage_host", "tank two"),
            ("claim_ttl", ""),
            ("claim_ttl", "0s"),
            ("claim_ttl", "1"),
            ("claim_ttl", "1fortnight"),
            ("claim_ttl", 2),
        )
        for key, value in invalid:
            with self.subTest(key=key, value=value), tempfile.TemporaryDirectory() as directory, \
                    self.assertRaises(config.ConfigError):
                self.load(Path(directory), {"defaults": {key: value}})

    def test_claim_ttl_units_define_exact_recovery_deadline(self) -> None:
        for duration, seconds in (("1s", 1), ("1m", 60), ("1h", 3600), ("1d", 86400),
                                  ("1d2h3m4s", 93784)):
            with self.subTest(duration=duration), tempfile.TemporaryDirectory() as directory:
                cfg = self.load(Path(directory), {"defaults": {"claim_ttl": duration}})
                self.assertEqual(cfg.claim_ttl_seconds, seconds)

    def test_host_scalars_are_not_allowed_in_repository_config(self) -> None:
        for key, value in (("host_name", '"tank"'), ("triage_host", '"tank"'), ("claim_ttl", '"2h"')):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as directory, \
                    self.assertRaisesRegex(config.ConfigError, "host-only"):
                self.load(
                    Path(directory), {},
                    f'{key} = {value}\n[repo]\nslug = "acme/widgets"\n',
                )

    def doctor_rows(self, cfg: config.Config, host: dict) -> dict[str, dict]:
        def command(argv, **_kwargs):
            if argv[:3] == ["gh", "api", "--paginate"]:
                return subprocess.CompletedProcess(argv, 0, "[]", "")
            if argv == ["gh", "api", "user"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"login": "factory"}), "")
            stdout = ""
            if argv[:3] == ["gh", "repo", "view"]:
                stdout = "ADMIN\n"
            elif argv[:3] == ["gh", "label", "list"]:
                stdout = json.dumps([*config.LABELS])
            elif argv[:4] == ["git", "config", "user.name"]:
                stdout = "Factory\n"
            elif argv[:3] == ["systemctl", "--user", "is-active"]:
                stdout = "active\n"
            return subprocess.CompletedProcess(argv, 0, stdout, "")

        output = io.StringIO()
        with mock.patch.object(onboard.config, "load", return_value=cfg), \
                mock.patch.object(onboard.config, "host_config", return_value=host), \
                mock.patch.object(onboard.config, "host_config_path", return_value=cfg.root / "host.toml"), \
                mock.patch("factory.claims.repository_host_problem", return_value=None), \
                mock.patch.object(onboard.config, "engine_drift", return_value=None), \
                mock.patch.object(onboard, "sh", side_effect=command), \
                mock.patch.object(onboard, "sha256", return_value=None), \
                mock.patch.object(onboard, "workflows", return_value=[]), \
                mock.patch.object(onboard, "report_stage_success"), \
                mock.patch.object(onboard, "ssh_signing_key_status", return_value=None), \
                mock.patch.object(onboard, "unit_dir", return_value=cfg.root / "units"), \
                mock.patch.object(onboard, "_dashboard_port_check", return_value=(True, "free")), \
                mock.patch.object(onboard.shutil, "which", return_value="/bin/tool"), \
                mock.patch.object(triage, "probe_endpoint", return_value=(True, "ok")), \
                mock.patch("factory.workspace.key_directory_problem", return_value=None), \
                mock.patch("factory.workspace.access_file_problem", return_value=None), \
                contextlib.redirect_stdout(output):
            onboard.doctor(["--json"])
        return {row["label"]: row for row in json.loads(output.getvalue())["rows"]}

    def test_doctor_reports_effective_host_claim_fields(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cfg = config.Config(root, "acme/widgets", host_name="tank", triage_host="triage", claim_ttl="90m")
            rows = self.doctor_rows(cfg, {"defaults": {"host_name": "tank", "triage_host": "triage", "claim_ttl": "90m"}})
        self.assertEqual(rows["host_name"]["detail"], "tank")
        self.assertEqual(rows["triage_host"]["detail"], "triage")
        self.assertEqual(rows["claim_ttl"]["detail"], "90m")

    def test_doctor_hides_default_ttl_without_multi_host_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cfg = config.Config(Path(directory), "acme/widgets", triage_host="triage")
            rows = self.doctor_rows(cfg, {"defaults": {"triage_host": "triage"}})
        self.assertIn("triage_host", rows)
        self.assertNotIn("host_name", rows)
        self.assertNotIn("claim_ttl", rows)

    def test_doctor_reports_explicit_ttl_without_host_name(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cfg = config.Config(Path(directory), "acme/widgets", claim_ttl="15m")
            rows = self.doctor_rows(cfg, {"repo": {"acme/widgets": {"claim_ttl": "15m"}}})
        self.assertEqual(rows["claim_ttl"]["detail"], "15m")



class HostClaimConfigPrecedenceTest(unittest.TestCase):
    load = HostConfigTest.load

    def test_relocation_preserves_effective_repo_scalars_and_nested_tables(self):
        import tomllib

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cfg = config.Config(root, "acme/widgets", raw_repo={
                "host_name": "ultron", "triage_host": "tank", "claim_ttl": "30m",
                "install": {"every": "5min"}, "dashboard": {"port": 8822},
            })
            fix = onboard.relocation_fix(cfg, reveal=True)
            host = tomllib.loads(fix["toml"])
            host["defaults"] = {
                "host_name": "tank", "triage_host": "other", "claim_ttl": "2h",
                "install": {"every": "10min"}, "dashboard": {"port": 8811},
            }
            effective = self.load(root, host)

        self.assertEqual((effective.host_name, effective.triage_host, effective.claim_ttl),
                         ("ultron", "tank", "30m"))
        self.assertEqual(effective.install["every"], "5min")
        self.assertEqual(effective.dashboard_port, 8822)
        self.assertEqual(
            {entry["table"]: set(entry["keys"]) for entry in fix["tables"]},
            {
                '[repo."acme/widgets"]': {"host_name", "triage_host", "claim_ttl"},
                '[repo."acme/widgets".install]': {"install.every"},
                '[repo."acme/widgets".dashboard]': {"dashboard.port"},
            },
        )


class HostDispatchCapTest(unittest.TestCase):
    load = HostConfigTest.load
    doctor_rows = HostConfigTest.doctor_rows
    repo_toml = '[repo]\nslug = "acme/widgets"\n[dispatch]\nmax_active = 4\n'

    def test_host_cap_only_lowers_repository_limit(self) -> None:
        for cap, expected in ((1, 1), (4, 4), (8, 4), (None, 4)):
            with self.subTest(cap=cap), tempfile.TemporaryDirectory() as directory:
                host = {"repo": {"acme/widgets": {
                    "dispatch": {} if cap is None else {"max_active_cap": cap},
                }}}
                cfg = self.load(Path(directory), host, self.repo_toml)
                self.assertEqual(cfg.max_active, expected)

    def test_host_repository_cap_overrides_default_cap(self) -> None:
        for override, expected in (({}, 1), ({"max_active_cap": 3}, 3),
                                   ({"max_active_cap": 8}, 4)):
            with self.subTest(override=override), tempfile.TemporaryDirectory() as directory:
                host = {
                    "defaults": {"dispatch": {"max_active_cap": 1}},
                    "repo": {"acme/widgets": {"dispatch": override}},
                }
                cfg = self.load(Path(directory), host, self.repo_toml)
                self.assertEqual(cfg.max_active, expected)

    def test_host_cap_cannot_raise_builtin_limit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cfg = self.load(Path(directory), {"defaults": {"dispatch": {"max_active_cap": 8}}})
            self.assertEqual(cfg.max_active, 2)

    def test_invalid_caps_are_rejected(self) -> None:
        for cap in (0, -1, True, 1.5, "2", [], {}):
            with self.subTest(cap=cap), tempfile.TemporaryDirectory() as directory, \
                    self.assertRaisesRegex(config.ConfigError, "max_active_cap must be a positive integer"):
                self.load(Path(directory), {"defaults": {"dispatch": {"max_active_cap": cap}}},
                          self.repo_toml)

    def test_cap_is_host_only(self) -> None:
        with tempfile.TemporaryDirectory() as directory, \
                self.assertRaisesRegex(config.ConfigError, "max_active_cap is host-only"):
            self.load(Path(directory), {}, self.repo_toml + "max_active_cap = 1\n")

    def test_doctor_reports_effective_limit_without_relocating_repository_limit(self) -> None:
        for cap, expected in ((1, "1"), (8, "4"), (None, "4")):
            with self.subTest(cap=cap), tempfile.TemporaryDirectory() as directory:
                host = {} if cap is None else {"defaults": {"dispatch": {"max_active_cap": cap}}}
                cfg = self.load(Path(directory), host, self.repo_toml)
                rows = self.doctor_rows(cfg, host)
                self.assertEqual(rows["dispatch.max_active"]["detail"], expected)
                self.assertEqual(rows["host settings committed"]["detail"], "none")
                if host:
                    self.assertEqual(rows["host config"]["status"], "PASS")

    def test_doctor_capacity_is_informational(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            host = {"defaults": {"dispatch": {"max_active_cap": 1}}}
            cfg = self.load(Path(directory), host, self.repo_toml)
            rows = self.doctor_rows(cfg, host)
        self.assertEqual(rows["dispatch.max_active"]["status"], "INFO")

    def test_dispatch_admits_no_more_tickets_at_host_cap(self) -> None:
        from factory import dispatch

        with tempfile.TemporaryDirectory() as directory:
            cfg = self.load(Path(directory), {"defaults": {"dispatch": {"max_active_cap": 1}}},
                            self.repo_toml)
            dispatch.configure(cfg)
            with mock.patch.object(dispatch, "active_tickets", return_value=[42]), \
                    mock.patch.object(dispatch, "frontier") as frontier, \
                    contextlib.redirect_stdout(io.StringIO()):
                dispatch.ticket_pass(1, dry_run=True)
            frontier.assert_not_called()


def setUpModule() -> None:
    from unittest.mock import patch

    abi = patch("factory.darwin_observer.abi_facts",
                return_value=("darwin", "arm64", 8, "little", (27, 2)))
    abi.start()
    unittest.addModuleCleanup(abi.stop)


if __name__ == "__main__":
    unittest.main()
