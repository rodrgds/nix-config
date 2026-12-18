#!/usr/bin/env python3
"""Unit tests for vps_facts.py. Run: python3 -m unittest test_vps_facts.py"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import vps_facts as vf  # noqa: E402

NOW = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc).timestamp()


def stamp(hours_ago: float) -> str:
    return datetime.fromtimestamp(NOW - hours_ago * 3600, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def jline(**fields) -> str:
    return json.dumps(fields)


class FakeRun:
    """Maps a command prefix (tuple) or a predicate to (rc, stdout)."""

    def __init__(self, routes=None):
        self.routes = routes or []
        self.calls: list[list[str]] = []

    def add(self, match, rc, out=""):
        self.routes.append((match, rc, out))
        return self

    def __call__(self, cmd, timeout=4.0):
        self.calls.append(cmd)
        for match, rc, out in self.routes:
            if callable(match):
                if match(cmd):
                    return rc, out
            elif all(part in cmd for part in match):
                return rc, out
        return 127, ""


class FailedUnitsTest(unittest.TestCase):
    def test_parses_and_filters_healthcheck_units(self):
        rows = [
            {"unit": "openpost-media-backup.service", "sub": "failed", "description": "x"},
            {"unit": "a" * 64 + "-6f1b2c.service", "sub": "failed", "description": "/usr/bin/podman healthcheck"},
            {"unit": "", "sub": "failed"},
        ]
        run = FakeRun().add(("list-units", "--failed"), 0, json.dumps(rows))
        self.assertEqual(
            vf.failed_units(run),
            [{"unit": "openpost-media-backup.service", "sub": "failed", "description": "x"}],
        )
        self.assertIn("--output=json", run.calls[0])

    def test_empty(self):
        run = FakeRun().add(("list-units",), 0, "[]")
        self.assertEqual(vf.failed_units(run), [])

    def test_errors_raise(self):
        with self.assertRaises(vf.CollectorError):
            vf.failed_units(FakeRun().add(("list-units",), 1, ""))
        with self.assertRaises(vf.CollectorError):
            vf.failed_units(FakeRun().add(("list-units",), 0, "UNIT LOAD ACTIVE"))


class UnitStatesTest(unittest.TestCase):
    def test_parses_blocks(self):
        out = (
            "Id=podman-openpost.service\nLoadState=loaded\nActiveState=active\nSubState=running\n"
            "Result=success\nNRestarts=4\nExecMainExitTimestamp=\n\n"
            "Id=openpost-restore-drill.service\nLoadState=loaded\nActiveState=inactive\nSubState=dead\n"
            "Result=exit-code\nNRestarts=0\nExecMainExitTimestamp=@1765800000\n"
        )
        states = vf.unit_states(FakeRun().add(("show",), 0, out), ["a", "b"])
        self.assertEqual(states["podman-openpost.service"]["restarts"], 4)
        self.assertIsNone(states["podman-openpost.service"]["lastExit"])
        self.assertEqual(states["openpost-restore-drill.service"]["result"], "exit-code")
        self.assertEqual(states["openpost-restore-drill.service"]["lastExit"], 1765800000.0)

    def test_no_units_no_call(self):
        run = FakeRun()
        self.assertEqual(vf.unit_states(run, []), {})
        self.assertEqual(run.calls, [])


def podman_row(name, state="running", status="Up 2 hours", started=None, exit_code=0):
    return {
        "Names": [name],
        "State": state,
        "Status": status,
        "StartedAt": started if started is not None else int(NOW - 7200),
        "ExitCode": exit_code,
    }


class ContainersTest(unittest.TestCase):
    def run_with(self, rows):
        return FakeRun().add(("podman", "ps"), 0, json.dumps(rows))

    def test_problems(self):
        rows = [
            podman_row("openpost", status="Up 2 hours (healthy)"),
            podman_row("montra-api", status="Up 3 minutes (unhealthy)"),
            podman_row("montra-web", state="exited", status="Exited (1) 3 minutes ago", exit_code=1),
            podman_row("montra-worker", state="restarting", status="Restarting"),
            podman_row("umami", status="Up 1 minute"),
            podman_row("openpost-restore-tmp", state="exited", exit_code=1),
            podman_row("stray", status="Up 5 hours (unhealthy)"),
        ]
        expected = ["openpost", "montra-api", "montra-web", "montra-worker", "umami", "openfloat"]
        units = {"podman-umami.service": {"restarts": 5, "active": "active"}}
        result = {c["name"]: c for c in vf.containers(self.run_with(rows), expected, units, NOW)}
        self.assertIsNone(result["openpost"]["problem"])
        self.assertEqual(result["openpost"]["health"], "healthy")
        self.assertEqual(result["openpost"]["upMinutes"], 120.0)
        self.assertEqual(result["montra-api"]["problem"], "unhealthy")
        self.assertEqual(result["montra-web"]["problem"], "not-running")
        self.assertEqual(result["montra-web"]["exitCode"], 1)
        self.assertEqual(result["montra-worker"]["problem"], "restarting")
        self.assertEqual(result["umami"]["problem"], "restart-loop")
        self.assertEqual(result["umami"]["unitRestarts"], 5)
        self.assertEqual(result["openfloat"]["problem"], "missing")
        self.assertEqual(result["openfloat"]["state"], "absent")
        # Disposable exited containers are ignored; unexpected unhealthy ones reported.
        self.assertNotIn("openpost-restore-tmp", result)
        self.assertEqual(result["stray"]["problem"], "unhealthy")
        self.assertFalse(result["stray"]["expected"])

    def test_starting_is_not_a_problem(self):
        rows = [podman_row("openpost", status="Up 10 seconds (starting)")]
        result = vf.containers(self.run_with(rows), ["openpost"], {}, NOW)
        self.assertEqual(result[0]["health"], "starting")
        self.assertIsNone(result[0]["problem"])

    def test_podman_failure_raises(self):
        with self.assertRaises(vf.CollectorError):
            vf.containers(FakeRun().add(("podman",), 125, ""), ["x"], {}, NOW)
        with self.assertRaises(vf.CollectorError):
            vf.containers(FakeRun().add(("podman",), 0, "{not json"), ["x"], {}, NOW)


class ReceiptsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, dataset, kind="gzip", hours=1.0, **override):
        receipt = {
            "verifiedAt": stamp(hours),
            "checksum": "a" * 64,
            "label": f"{dataset}/snapshot-20261216T110000000000Z-" + "b" * 32,
            "bytes": 1234,
            "kind": kind,
        }
        receipt.update(override)
        (self.dir / f"{dataset}.json").write_text(json.dumps(receipt))

    def test_fresh_stale_missing_invalid(self):
        self.write("montra-db", hours=2)
        self.write("openpost-media", kind="tar-gzip", hours=40)
        self.write("umami-db", kind="tar-gzip")  # kind mismatch
        (self.dir / "vaultwarden.json").write_text("{nope")
        self.write("unprompted-db", verifiedAt="2026-12-16 10:00")
        expected = [
            "montra-db:gzip",
            "openpost-db:gzip",
            "openpost-media:tar-gzip",
            "umami-db:gzip",
            "vaultwarden:tar-gzip",
            "unprompted-db:gzip",
        ]
        result = {r["name"]: r for r in vf.backup_receipts(self.dir, expected, NOW)}
        self.assertEqual(len(result), 6)
        self.assertIsNone(result["montra-db"]["problem"])
        self.assertEqual(result["montra-db"]["ageHours"], 2.0)
        self.assertEqual(result["openpost-db"]["problem"], "missing")
        self.assertIsNone(result["openpost-db"]["ageHours"])
        self.assertEqual(result["openpost-media"]["problem"], "stale")
        self.assertEqual(result["umami-db"]["problem"], "invalid")
        self.assertEqual(result["vaultwarden"]["problem"], "invalid")
        self.assertEqual(result["unprompted-db"]["problem"], "invalid")
        # Secrets-adjacent receipt fields never leave the host.
        for item in result.values():
            self.assertNotIn("checksum", item)
            self.assertNotIn("label", item)

    def test_future_receipt(self):
        self.write("montra-db", hours=-2)
        result = vf.backup_receipts(self.dir, ["montra-db:gzip"], NOW)
        self.assertEqual(result[0]["problem"], "future")

    def test_symlinked_receipt_is_unreadable(self):
        target = self.dir / "elsewhere.json"
        target.write_text("{}")
        os.symlink(target, self.dir / "montra-db.json")
        result = vf.backup_receipts(self.dir, ["montra-db:gzip"], NOW)
        self.assertEqual(result[0]["problem"], "unreadable")

    def test_missing_directory_marks_all_missing(self):
        result = vf.backup_receipts(self.dir / "absent", ["a:gzip", "b:gzip"], NOW)
        self.assertEqual([r["problem"] for r in result], ["missing", "missing"])


class RestoreDrillTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "restore-drill-latest.json"

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, **fields):
        evidence = {
            "status": "passed",
            "checked_at": stamp(24),
            "backup": "openpost-db/snapshot-x",
            "backup_bytes": 10,
            "public_tables": 40,
            "users": 12,
            "workspaces": 3,
            "publications": 99,
            "database_media": 5,
            "media_files": 5,
        }
        evidence.update(fields)
        self.path.write_text(json.dumps(evidence))

    def test_pass(self):
        self.write()
        result = vf.restore_drill(self.path, {"result": "success"}, NOW)
        self.assertTrue(result["ok"])
        self.assertIsNone(result["problem"])
        self.assertEqual(result["ageHours"], 24.0)
        self.assertEqual(result["checkedAt"], stamp(24))
        # Business counts are not exported.
        self.assertNotIn("users", result)
        self.assertNotIn("publications", result)

    def test_last_run_failed_keeps_old_pass(self):
        self.write()
        result = vf.restore_drill(self.path, {"result": "exit-code"}, NOW)
        self.assertFalse(result["ok"])
        self.assertEqual(result["problem"], "last-run-failed")

    def test_overdue(self):
        self.write(checked_at=stamp(9 * 24))
        result = vf.restore_drill(self.path, {"result": "success"}, NOW)
        self.assertEqual(result["problem"], "overdue")
        self.assertFalse(result["ok"])

    def test_failed_status(self):
        self.write(status="failed")
        self.assertEqual(vf.restore_drill(self.path, None, NOW)["problem"], "failed")

    def test_missing_and_invalid(self):
        self.assertEqual(vf.restore_drill(self.path, None, NOW)["problem"], "missing")
        self.path.write_text("[]")
        self.assertEqual(vf.restore_drill(self.path, None, NOW)["problem"], "invalid")
        self.write(checked_at="yesterday")
        self.assertEqual(vf.restore_drill(self.path, None, NOW)["problem"], "invalid")

    def test_unit_unknown_after_reboot_is_fine(self):
        self.write()
        self.assertTrue(vf.restore_drill(self.path, None, NOW)["ok"])


class RestoreChecksTest(unittest.TestCase):
    def test_results(self):
        units = {
            "personal-cms-backup-check.service": {"load": "loaded", "result": "exit-code", "lastExit": NOW - 60},
            "ok.service": {"load": "loaded", "result": "success", "lastExit": None},
            "gone.service": {"load": "not-found", "result": ""},
        }
        result = vf.restore_checks(units, ["personal-cms-backup-check.service", "ok.service", "gone.service"])
        self.assertEqual(result[0]["problem"], "failed")
        self.assertEqual(result[0]["lastRunAt"], stamp(1 / 60))
        self.assertIsNone(result[1]["problem"])
        self.assertEqual(result[2]["problem"], "not-found")


class SitePublishTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        snap = self.root / "snapshots" / "20261216T100000Z-abcdefabcdef"
        snap.mkdir(parents=True)
        (snap / "manifest.json").write_text('{"files": 1}')
        os.symlink("snapshots/20261216T100000Z-abcdefabcdef", self.root / "current")
        (self.root / "incoming").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def incoming(self, text, minutes_ago):
        path = self.root / "incoming" / "manifest.json"
        path.write_text(text)
        when = NOW - minutes_ago * 60
        os.utime(path, (when, when))

    def test_in_sync(self):
        self.incoming('{"files": 1}', 600)
        result = vf.site_publish(self.root, {"result": "success"}, NOW)
        self.assertFalse(result["pending"])
        self.assertIsNone(result["problem"])
        self.assertIsNotNone(result["currentSwappedAt"])

    def test_mismatch_in_flight_is_not_a_problem(self):
        self.incoming('{"files": 2}', 10)
        result = vf.site_publish(self.root, {"result": "success"}, NOW)
        self.assertTrue(result["pending"])
        self.assertEqual(result["pendingMinutes"], 10.0)
        self.assertIsNone(result["problem"])

    def test_stuck_mismatch(self):
        self.incoming('{"files": 2}', 120)
        result = vf.site_publish(self.root, {"result": "exit-code"}, NOW)
        self.assertEqual(result["problem"], "stuck")

    def test_receiver_failed(self):
        self.incoming('{"files": 1}', 600)
        result = vf.site_publish(self.root, {"result": "exit-code"}, NOW)
        self.assertEqual(result["problem"], "receiver-failed")

    def test_no_current(self):
        os.unlink(self.root / "current")
        self.assertEqual(vf.site_publish(self.root, None, NOW)["problem"], "no-current")

    def test_no_incoming_manifest(self):
        result = vf.site_publish(self.root, None, NOW)
        self.assertFalse(result["pending"])
        self.assertIsNone(result["problem"])


class JournalTest(unittest.TestCase):
    def test_parses_and_decodes_bytes(self):
        out = "\n".join(
            [
                jline(MESSAGE="hello", _SYSTEMD_UNIT="x.service"),
                jline(MESSAGE=list(b"Killed process 9 (python3)")),
                "garbage",
            ]
        )
        entries = vf.journal(FakeRun().add(("journalctl",), 0, out), ["_TRANSPORT=kernel"])
        self.assertEqual([e["MESSAGE"] for e in entries], ["hello", "Killed process 9 (python3)"])

    def test_failure_raises_but_empty_glob_is_ok(self):
        with self.assertRaises(vf.CollectorError):
            vf.journal(FakeRun().add(("journalctl",), 1, ""), ["--unit=caddy.service"])
        self.assertEqual(vf.journal(FakeRun().add(("journalctl",), 1, ""), ["--unit=deploy-*.service"], glob=True), [])
        with self.assertRaises(vf.CollectorError):
            vf.journal(FakeRun().add(("journalctl",), 1, "boom"), ["--unit=deploy-*.service"], glob=True)

    def test_window_and_fields(self):
        run = FakeRun().add(("journalctl",), 0, "")
        vf.journal(run, ["_TRANSPORT=kernel"])
        cmd = run.calls[0]
        self.assertIn("24 hours ago", cmd)
        self.assertIn("--output=json", cmd)
        # Kernel OOMs must include previous boots: -k would imply -b.
        self.assertNotIn("-k", cmd)
        self.assertNotIn("-b", cmd)


def entry(message, **fields):
    return {"MESSAGE": message, **fields}


class OomTest(unittest.TestCase):
    def test_kernel(self):
        entries = [
            entry("Out of memory: Killed process 1234 (postgres) total-vm:100kB, anon-rss:1kB"),
            entry("Memory cgroup out of memory: Killed process 55 (bun) total-vm:1kB"),
            entry("oom-kill:constraint=CONSTRAINT_MEMCG,task=bun,pid=55"),
            entry("oom_reaper: reaped process 55 (bun)"),
            entry("Out of memory: Killed process 77 (postgres)"),
        ]
        self.assertEqual(vf.kernel_ooms(entries), {"count": 3, "victims": ["postgres", "bun"]})

    def test_oomd(self):
        entries = [
            entry(
                "Killed /system.slice/podman-montra-embedding.service due to memory pressure for "
                "/system.slice being 85.00% > 80.00% for > 20s with reclaim activity"
            ),
            entry("Swap is currently not detected; memory pressure usage will be degraded"),
        ]
        self.assertEqual(vf.oomd_kills(entries), {"count": 1, "victims": ["podman-montra-embedding.service"]})


class DeploysTest(unittest.TestCase):
    ROUTES = ["personal-website", "openpost", "montra", "unprompted", "openfloat"]

    def test_classification(self):
        entries = [
            entry("Deployment failed; verified OpenPost rollback completed.", _SYSTEMD_UNIT="deploy-openpost-a1b2.service"),
            entry(
                "deploy-openpost-a1b2.service: Failed with result 'exit-code'.",
                _SYSTEMD_UNIT="init.scope",
                UNIT="deploy-openpost-a1b2.service",
            ),
            entry(
                "FATAL: Montra deployment and rollback verification both failed.",
                _SYSTEMD_UNIT="deploy-montra-c3-d4.service",
            ),
            entry("ROLLBACK_OK openfloat", _SYSTEMD_UNIT="deploy-openfloat-9.service"),
            entry(
                "deploy-personal-website-0f3e-11aa.service: Failed with result 'exit-code'.",
                _SYSTEMD_UNIT="init.scope",
                UNIT="deploy-personal-website-0f3e-11aa.service",
            ),
            entry("DEPLOY_OK openfloat abc", _SYSTEMD_UNIT="deploy-openfloat-10.service"),
            entry("unrelated rollback completed", _SYSTEMD_UNIT="webhook-deploy.service"),
        ]
        result = vf.deploys(entries, self.ROUTES)
        self.assertEqual(result["rollbacks"], 2)
        self.assertEqual(result["rollbackFailures"], 1)
        self.assertEqual(result["failed"], 2)
        self.assertEqual(result["routes"], ["montra", "openfloat", "openpost", "personal-website"])

    def test_unknown_route(self):
        entries = [entry("rollback completed", _SYSTEMD_UNIT="deploy-mystery-1.service")]
        self.assertEqual(vf.deploys(entries, self.ROUTES)["routes"], ["unknown"])

    def test_empty(self):
        self.assertEqual(
            vf.deploys([], self.ROUTES), {"failed": 0, "rollbacks": 0, "rollbackFailures": 0, "routes": []}
        )


class CaddyTest(unittest.TestCase):
    def test_tls_errors(self):
        def caddy(**data):
            return entry(json.dumps(data))

        entries = [
            caddy(level="error", ts=1.0, logger="tls.obtain", msg="could not get certificate from issuer", identifier="app.openpo.st"),
            caddy(level="error", ts=2.0, logger="tls.renew", msg="will retry", identifier="app.openpo.st"),
            caddy(level="info", ts=3.0, logger="tls.obtain", msg="certificate obtained successfully", identifier="rgo.pt"),
            caddy(level="error", ts=4.0, logger="http.log.error", msg="dial tcp: refused"),
            caddy(level="error", ts=5.0, logger="tls.issuance.acme", msg="bad", identifier="evil name with spaces"),
            entry("plain text line"),
        ]
        self.assertEqual(vf.caddy_tls_errors(entries), {"count": 3, "domains": ["app.openpo.st"]})


class TailscaleTest(unittest.TestCase):
    def status(self, **override):
        data = {
            "BackendState": "Running",
            "Self": {"HostName": "rgo-vps", "TailscaleIPs": ["100.69.139.47"], "KeyExpiry": stamp(-24 * 100)},
            "Peer": {"x": {"HostName": "secret-peer"}},
        }
        data.update(override)
        return FakeRun().add(("tailscale", "status"), 0, json.dumps(data))

    def test_healthy_and_no_private_fields(self):
        result = vf.tailscale(self.status(), NOW)
        self.assertEqual(result["backendState"], "Running")
        self.assertEqual(result["keyExpiryDays"], 100.0)
        self.assertFalse(result["keyExpiryDisabled"])
        self.assertIsNone(result["problem"])
        self.assertNotIn("100.69.139.47", json.dumps(result))
        self.assertNotIn("secret-peer", json.dumps(result))

    def test_key_expiring(self):
        run = self.status(Self={"KeyExpiry": "2026-12-20T12:00:00.123456789Z"})
        result = vf.tailscale(run, NOW)
        self.assertEqual(result["keyExpiryDays"], 4.0)
        self.assertEqual(result["problem"], "key-expiring")

    def test_expiry_disabled(self):
        for self_block in ({}, {"KeyExpiry": "0001-01-01T00:00:00Z"}):
            result = vf.tailscale(self.status(Self=self_block), NOW)
            self.assertTrue(result["keyExpiryDisabled"])
            self.assertIsNone(result["problem"])

    def test_not_running(self):
        result = vf.tailscale(self.status(BackendState="NeedsLogin"), NOW)
        self.assertEqual(result["problem"], "not-running")

    def test_absent_and_broken(self):
        self.assertIsNone(vf.tailscale(FakeRun(), NOW))
        with self.assertRaises(vf.CollectorError):
            vf.tailscale(FakeRun().add(("tailscale",), 1, ""), NOW)


class CollectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        receipts = self.root / "receipts"
        receipts.mkdir()
        (receipts / "montra-db.json").write_text(
            json.dumps({"verifiedAt": stamp(3), "kind": "gzip", "checksum": "a" * 64, "label": "l", "bytes": 1})
        )
        self.config = {
            "expectedDatasets": ["montra-db:gzip", "openpost-db:gzip"],
            "expectedContainers": ["openpost"],
            "deployRoutes": ["openpost"],
            "receiptsDir": str(receipts),
            "restoreDrillFile": str(self.root / "drill.json"),
            "restoreCheckUnits": ["personal-cms-backup-check.service"],
            "siteContentRoot": str(self.root / "site"),
        }

    def tearDown(self):
        self.tmp.cleanup()

    def full_run(self):
        show = (
            "Id=podman-openpost.service\nLoadState=loaded\nActiveState=active\nResult=success\nNRestarts=0\n\n"
            "Id=personal-cms-backup-check.service\nLoadState=loaded\nActiveState=inactive\nResult=success\n"
        )
        kernel = jline(MESSAGE="Out of memory: Killed process 3 (node)")
        deploy = jline(MESSAGE="Deployment failed; verified rollback completed.", _SYSTEMD_UNIT="deploy-openpost-1.service")
        return (
            FakeRun()
            .add(("list-units",), 0, "[]")
            .add(("show",), 0, show)
            .add(("podman", "ps"), 0, json.dumps([podman_row("openpost", status="Up (healthy)")]))
            .add(("_TRANSPORT=kernel",), 0, kernel)
            .add(("--unit=systemd-oomd.service",), 0, "")
            .add(("--unit=deploy-*.service",), 0, deploy)
            .add(("--unit=caddy.service",), 0, "")
            .add(("tailscale",), 0, json.dumps({"BackendState": "Running", "Self": {}}))
        )

    def test_full_payload(self):
        payload = vf.collect(self.config, self.full_run(), NOW)
        self.assertEqual(payload["schemaVersion"], 2)
        self.assertEqual(payload["collectorErrors"], [])
        self.assertEqual(payload["failedUnits"], [])
        self.assertEqual(payload["containers"][0]["problem"], None)
        self.assertEqual([r["problem"] for r in payload["backupReceipts"]], [None, "missing"])
        self.assertEqual(payload["restoreDrill"]["problem"], "missing")
        self.assertEqual(payload["restoreChecks"][0]["problem"], None)
        self.assertEqual(payload["sitePublish"]["problem"], "no-current")
        self.assertEqual(payload["oom"]["kernel"], {"count": 1, "victims": ["node"]})
        self.assertEqual(payload["oomKills24h"], 1)
        self.assertEqual(payload["oomdKills24h"], 0)
        self.assertEqual(payload["deploys"]["rollbacks"], 1)
        self.assertEqual(payload["deployRollbacks24h"], 1)
        self.assertEqual(payload["caddyTlsErrors"], {"count": 0, "domains": []})
        self.assertTrue(payload["tailscale"]["keyExpiryDisabled"])
        json.dumps(payload)  # serialisable

    def test_broken_collectors_are_reported_not_hidden(self):
        run = FakeRun().add(("tailscale",), 0, json.dumps({"BackendState": "Running", "Self": {}}))
        payload = vf.collect(self.config, run, NOW)
        self.assertIsNone(payload["failedUnits"])
        self.assertIsNone(payload["containers"])
        self.assertIsNone(payload["restoreChecks"])
        self.assertIsNone(payload["oom"]["kernel"])
        self.assertIsNone(payload["deploys"])
        names = {e.split(":")[0] for e in payload["collectorErrors"]}
        self.assertTrue({"failedUnits", "unitStates", "containers", "journal.kernel", "journal.caddy"} <= names)
        # Receipts are file-based and still reported.
        self.assertEqual(len(payload["backupReceipts"]), 2)

    def test_optional_sections_disabled(self):
        config = {"expectedDatasets": [], "expectedContainers": []}
        payload = vf.collect(config, self.full_run(), NOW)
        self.assertIsNone(payload["restoreDrill"])
        self.assertIsNone(payload["sitePublish"])
        self.assertEqual(payload["backupReceipts"], [])

    def test_main_writes_atomically(self):
        out = self.root / "out" / "facts.json"
        config_path = self.root / "config.json"
        config_path.write_text(json.dumps({"expectedDatasets": [], "expectedContainers": []}))
        original = vf.Runner
        vf.Runner = lambda: self.full_run()  # type: ignore[assignment]
        try:
            self.assertEqual(vf.main(["--out", str(out), "--config", str(config_path)]), 0)
        finally:
            vf.Runner = original  # type: ignore[assignment]
        data = json.loads(out.read_text())
        self.assertEqual(data["schemaVersion"], 2)
        self.assertEqual(oct(out.stat().st_mode & 0o777), "0o644")
        self.assertEqual(sorted(p.name for p in out.parent.iterdir()), ["facts.json"])


if __name__ == "__main__":
    unittest.main()
