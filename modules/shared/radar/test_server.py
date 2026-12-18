#!/usr/bin/env python3
"""Unit tests for the Radar aggregator server and host_facts.sh."""

from __future__ import annotations

import gzip
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import server  # noqa: E402

NOW = datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc).timestamp()


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def ids(alerts: list[server.Alert]) -> dict[str, str]:
    return {a.id: a.severity for a in alerts}


HEALTHY_NAS = {
    "generatedAt": iso(NOW - 60),
    "volume1": {"usedPct": 60.0, "freeBytes": 900 * server.GIB, "degraded": False, "smartErrors": []},
    "rootfs": {"usedPct": 40.0, "freeBytes": 1200 * 1024 ** 2},
    "disks": [
        {"device": "sata1", "health": "PASSED", "reallocated": 0, "pending": 0, "offlineUncorrectable": 0, "temperatureC": 38}
    ],
    "smartAvailable": True,
    "load15": 1.0,
    "cores": 2,
    "memAvailPct": 40.0,
    "swapUsedBytes": 0,
    "couchdbDump": {"ageHours": 5.0, "sizeBytes": 1000},
    "vaultMirror": {"lagMin": 0.0, "refusal": None},
    "vaultPublish": {"pending": False, "pushedAgeMin": 300.0, "manifestAgeMin": 300.0, "blocked": None},
    "hermesDbBytes": 1.4 * server.GIB,
    "errors": [],
}


class HysteresisTests(unittest.TestCase):
    def test_requires_two_consecutive_polls(self) -> None:
        tracker = server.HysteresisTracker()
        a = server.Alert(id="nas.volume", severity="warning", title="86% full", confirm_polls=2)
        self.assertEqual(tracker.apply([a], "2026-12-16T09:00:00Z"), [])
        out = tracker.apply([a], "2026-12-16T09:05:00Z")
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].since, "2026-12-16T09:00:00Z")
        self.assertEqual(tracker.apply([], "2026-12-16T09:10:00Z"), [])
        self.assertEqual(tracker.apply([a], "2026-12-16T09:15:00Z"), [])

    def test_duplicate_ids_in_one_poll_count_once(self) -> None:
        tracker = server.HysteresisTracker()
        a = server.Alert(id="x", severity="warning", title="x", confirm_polls=2)
        self.assertEqual(tracker.apply([a, a], "t1"), [])
        self.assertEqual(len(tracker.apply([a], "t2")), 1)


class NasFactsTests(unittest.TestCase):
    def test_healthy_nas_is_silent(self) -> None:
        self.assertEqual(server.evaluate_nas_facts(HEALTHY_NAS, NOW), [])

    def test_volume_swap_dump_and_hermes(self) -> None:
        data = dict(HEALTHY_NAS)
        data.update(
            {
                "volume1": {"usedPct": 93.4, "freeBytes": 200 * server.GIB, "degraded": False, "smartErrors": []},
                "swapUsedBytes": 2.6 * server.GIB,
                "couchdbDump": {"ageHours": 40.0, "sizeBytes": 12345},
                "hermesDbBytes": 2.4 * server.GIB,
            }
        )
        got = ids(server.evaluate_nas_facts(data, NOW))
        self.assertEqual(got["nas.volume"], "critical")
        self.assertEqual(got["nas.swap"], "warning")
        self.assertEqual(got["vault.couchdb-dump"], "warning")
        self.assertEqual(got["hermes.db"], "warning")
        self.assertNotIn("nas.cpu", got)

    def test_dsm_rootfs_thresholds(self) -> None:
        for pct, sev in ((79.9, None), (80.0, "warning"), (89.0, "warning"), (90.0, "critical")):
            data = dict(HEALTHY_NAS, rootfs={"usedPct": pct, "freeBytes": 100 * 1024 ** 2})
            self.assertEqual(ids(server.evaluate_nas_facts(data, NOW)).get("nas.rootfs"), sev, pct)

    def test_smart_sectors_are_critical(self) -> None:
        for key in ("reallocated", "pending", "offlineUncorrectable"):
            disk = dict(HEALTHY_NAS["disks"][0], **{key: 3})
            alerts = server.evaluate_nas_facts(dict(HEALTHY_NAS, disks=[disk]), NOW)
            health = [a for a in alerts if a.id == "nas.disk.health"]
            self.assertEqual(len(health), 1, key)
            self.assertEqual(health[0].severity, "critical")
            self.assertEqual(health[0].confirm_polls, 1)
            self.assertIn("sata1", health[0].detail)

    def test_smart_failed_and_degraded(self) -> None:
        disk = dict(HEALTHY_NAS["disks"][0], health="FAILED")
        alerts = server.evaluate_nas_facts(dict(HEALTHY_NAS, disks=[disk]), NOW)
        self.assertIn("SMART FAILED: sata1", [a for a in alerts if a.id == "nas.disk.health"][0].detail)
        vol = dict(HEALTHY_NAS["volume1"], degraded=True)
        self.assertIn("nas.disk.health", ids(server.evaluate_nas_facts(dict(HEALTHY_NAS, volume1=vol), NOW)))

    def test_disk_temperature(self) -> None:
        for temp, sev in ((51, None), (52, "warning"), (57, "warning"), (58, "critical")):
            disk = dict(HEALTHY_NAS["disks"][0], temperatureC=temp)
            got = ids(server.evaluate_nas_facts(dict(HEALTHY_NAS, disks=[disk]), NOW))
            self.assertEqual(got.get("nas.disk.temperature"), sev, temp)

    def test_smart_unavailable(self) -> None:
        got = ids(server.evaluate_nas_facts(dict(HEALTHY_NAS, disks=[], smartAvailable=False), NOW))
        self.assertEqual(got.get("nas.smart.unavailable"), "warning")

    def test_vault_mirror_lag_and_refusal(self) -> None:
        got = ids(server.evaluate_nas_facts(dict(HEALTHY_NAS, vaultMirror={"lagMin": 40.0}), NOW))
        self.assertIn("vault.mirror", got)
        got = ids(server.evaluate_nas_facts(dict(HEALTHY_NAS, vaultMirror={"lagMin": 5.0}), NOW))
        self.assertNotIn("vault.mirror", got)
        alerts = server.evaluate_nas_facts(
            dict(HEALTHY_NAS, vaultMirror={"lagMin": 0, "refusal": "mirror: only 3 notes in /x; not copying"}), NOW
        )
        self.assertEqual([a.title for a in alerts if a.id == "vault.mirror"], ["Vault mirror refusing to copy"])

    def test_vault_publish_blocked_and_stuck(self) -> None:
        blocked = dict(HEALTHY_NAS["vaultPublish"], blocked="vault-publish: incomplete mirror, retrying")
        self.assertIn("vault.publish", ids(server.evaluate_nas_facts(dict(HEALTHY_NAS, vaultPublish=blocked), NOW)))
        stuck = {"pending": True, "manifestAgeMin": 2.0, "pushedAgeMin": 60.0, "blocked": None}
        self.assertIn("vault.publish", ids(server.evaluate_nas_facts(dict(HEALTHY_NAS, vaultPublish=stuck), NOW)))
        # A dry run left behind long ago is not an active failure.
        old = {"pending": True, "manifestAgeMin": 600.0, "pushedAgeMin": 900.0, "blocked": None}
        self.assertNotIn("vault.publish", ids(server.evaluate_nas_facts(dict(HEALTHY_NAS, vaultPublish=old), NOW)))

    def test_missing_dump_partial_facts_and_stale_cron(self) -> None:
        data = dict(
            HEALTHY_NAS,
            couchdbDump={"ageHours": None, "sizeBytes": 0},
            errors=["load: [Errno 2]"],
            generatedAt=iso(NOW - 3600),
        )
        got = ids(server.evaluate_nas_facts(data, NOW))
        self.assertIn("vault.couchdb-dump", got)
        self.assertIn("nas.host-facts.partial", got)
        self.assertIn("nas.host-facts", got)


class VpsTests(unittest.TestCase):
    def test_glances(self) -> None:
        g = server.evaluate_vps_glances(
            {"total": 88.0}, {"percent": 92.0}, [{"mnt_point": "/", "percent": 87.0, "free": 12 * server.GIB}]
        )
        self.assertEqual(ids(g), {"vps.disk": "warning", "vps.cpu": "warning", "vps.memory": "warning"})

    def test_facts_core_signals(self) -> None:
        f = server.evaluate_vps_facts(
            {
                "failedUnits": [{"unit": "caddy.service"}],
                "podman": [{"name": "openpost-web", "state": "running", "health": "unhealthy"}],
                "backupReceipts": [{"name": "openpost", "ageHours": 42.0}],
                "restoreDrill": {"ok": False, "ageHours": 2.0, "status": "failed"},
                "oomKills24h": 1,
                "oomdKills24h": 0,
                "deployRollbacks24h": 0,
            }
        )
        self.assertEqual(
            set(ids(f)), {"vps.units", "vps.containers", "backup.freshness", "backup.restore", "vps.oom"}
        )

    def test_optional_new_fields(self) -> None:
        f = server.evaluate_vps_facts(
            {
                "missingBackups": ["personal-cms"],
                "acmeErrors24h": 2,
                "tailscale": {"backendState": "NeedsLogin", "keyExpiryDays": 2.5},
                "vaultPublish": {"ok": False, "error": "manifest mismatch"},
            }
        )
        got = ids(f)
        self.assertEqual(got["backup.freshness"], "critical")
        self.assertIn("personal-cms (missing)", [a for a in f if a.id == "backup.freshness"][0].detail)
        self.assertEqual(got["vps.acme"], "warning")
        self.assertEqual(got["vps.tailscale"], "critical")
        self.assertEqual(got["vps.tailscale.key"], "critical")
        self.assertEqual(got["vault.receiver"], "warning")

    def test_optional_fields_quiet_when_healthy(self) -> None:
        f = server.evaluate_vps_facts(
            {
                "missingBackups": [],
                "acmeErrors24h": 0,
                "tailscale": {"backendState": "Running", "keyExpiryDays": None},
                "siteContentAgeMin": 900.0,
                "vaultPublish": {"ok": True},
            }
        )
        self.assertEqual(f, [])

    def test_v2_vps_facts_schema(self) -> None:
        v2_bad = {
            "schemaVersion": 2,
            "generatedAt": iso(NOW - 60),
            "collectorErrors": ["caddy: journal failed"],
            "failedUnits": [{"unit": "caddy.service", "sub": "failed", "description": "Caddy"}],
            "containers": [
                {"name": "openpost-web", "expected": True, "state": "running", "health": "healthy", "problem": None},
                {"name": "montra-api", "expected": True, "state": "absent", "health": "", "problem": "missing"},
            ],
            "backupReceipts": [
                {"name": "openpost-db", "ageHours": 2.0, "problem": None},
                {"name": "montra-db", "ageHours": None, "problem": "missing"},
                {"name": "umami-db", "ageHours": 41.0, "problem": "stale"},
            ],
            "restoreDrill": {"ok": False, "status": "passed", "ageHours": 10.0, "unitResult": "exit-code", "problem": "last-run-failed"},
            "restoreChecks": [{"unit": "personal-cms-backup-check.service", "result": "exit-code", "problem": "failed"}],
            "sitePublish": {"currentSwappedAt": iso(NOW - 600), "pending": True, "pendingMinutes": 52.0, "unitResult": "success", "problem": "stuck"},
            "oom": {"kernel": {"count": 1, "victims": ["node"]}, "oomd": {"count": 0, "victims": []}},
            "deploys": {"failed": 1, "rollbacks": 0, "rollbackFailures": 1, "routes": ["openpost"]},
            "caddyTlsErrors": {"count": 2, "domains": ["rgo.pt"]},
            "tailscale": {"backendState": "Running", "keyExpiryDisabled": False, "keyExpiryDays": 2.0, "problem": "key-expiring"},
        }
        got = ids(server.evaluate_vps_facts(v2_bad, NOW))
        self.assertEqual(
            got,
            {
                "vps.collector": "warning",
                "vps.units": "critical",
                "vps.containers": "critical",
                "backup.freshness": "critical",
                "backup.restore": "critical",
                "backup.restore.checks": "critical",
                "vault.receiver": "warning",
                "vps.oom": "warning",
                "vps.deploy": "critical",
                "vps.acme": "warning",
                "vps.tailscale.key": "critical",
            },
        )
        v2_ok = {
            "schemaVersion": 2,
            "generatedAt": iso(NOW - 60),
            "collectorErrors": [],
            "failedUnits": [],
            "containers": [{"name": "openpost-web", "expected": True, "state": "running", "health": "healthy", "problem": None}],
            "backupReceipts": [{"name": "openpost-db", "ageHours": 2.0, "problem": None}],
            "restoreDrill": {"ok": True, "status": "passed", "ageHours": 10.0, "unitResult": "success", "problem": None},
            "restoreChecks": [{"unit": "personal-cms-backup-check.service", "result": "success", "problem": None}],
            "sitePublish": {"currentSwappedAt": iso(NOW - 600), "pending": False, "pendingMinutes": None, "unitResult": "success", "problem": None},
            "oom": {"kernel": {"count": 0, "victims": []}, "oomd": {"count": 0, "victims": []}},
            "deploys": {"failed": 0, "rollbacks": 0, "rollbackFailures": 0, "routes": []},
            "caddyTlsErrors": {"count": 0, "domains": []},
            "tailscale": {"backendState": "Running", "keyExpiryDisabled": True, "keyExpiryDays": 1.0, "problem": None},
        }
        self.assertEqual(server.evaluate_vps_facts(v2_ok, NOW), [])

    def test_site_content_cross_check(self) -> None:
        nas = {"vaultPublish": {"pushedAgeMin": 60.0}}
        self.assertEqual(ids(server.evaluate_site_content(nas, {"siteContentAgeMin": 400.0})), {"vault.receiver": "warning"})
        self.assertEqual(server.evaluate_site_content(nas, {"siteContentAgeMin": 61.0}), [])
        # v2 sitePublish.currentSwappedAt support
        v2_stale = {"sitePublish": {"currentSwappedAt": iso(NOW - 400 * 60)}}
        v2_fresh = {"sitePublish": {"currentSwappedAt": iso(NOW - 61 * 60)}}
        self.assertEqual(ids(server.evaluate_site_content(nas, v2_stale, NOW)), {"vault.receiver": "warning"})
        self.assertEqual(server.evaluate_site_content(nas, v2_fresh, NOW), [])
        # A push that just happened gets time to land.
        self.assertEqual(server.evaluate_site_content({"vaultPublish": {"pushedAgeMin": 2.0}}, {"siteContentAgeMin": 400.0}), [])
        self.assertEqual(server.evaluate_site_content(None, {"siteContentAgeMin": 400.0}), [])


class MediaTests(unittest.TestCase):
    def test_prowlarr_and_arr_health(self) -> None:
        p = server.evaluate_prowlarr(
            [{"indexerId": 7, "initialFailure": iso(NOW - 8 * 3600), "disabledTill": iso(NOW + 3600)}],
            [{"id": 7, "name": "1337x"}],
            [{"type": "warning", "message": "ignore me"}, {"type": "error", "message": "API down"}],
            NOW,
        )
        self.assertEqual(set(ids(p)), {"media.prowlarr.indexers", "media.prowlarr.health"})
        self.assertIn("1337x", p[0].detail)
        self.assertEqual(server.evaluate_arr_health("Sonarr", [{"type": "warning", "message": "noisy"}]), [])
        self.assertEqual(ids(server.evaluate_arr_health("Lidarr", [{"type": "error", "message": "x"}])), {"media.lidarr": "warning"})

    def test_bazarr(self) -> None:
        self.assertEqual(server.evaluate_bazarr_health({"data": []}), [])
        alerts = server.evaluate_bazarr_health({"data": [{"object": "Sonarr", "issue": "Cannot connect"}]})
        self.assertEqual(ids(alerts), {"media.bazarr": "warning"})
        self.assertEqual(alerts[0].detail, "Sonarr: Cannot connect")

    def test_qbittorrent_vpn_and_errored(self) -> None:
        self.assertEqual(server.evaluate_qbittorrent({"connection_status": "connected"}, []), [])
        got = server.evaluate_qbittorrent(
            {"connection_status": "firewalled"},
            [
                {"name": "Some.Show.S01", "state": "missingFiles"},
                {"name": "Album", "state": "error"},
                {"name": "Fine", "state": "uploading"},
            ],
        )
        self.assertEqual(ids(got), {"media.vpn": "warning", "media.qbit.errored": "warning"})
        self.assertEqual([a.title for a in got if a.id == "media.qbit.errored"], ["2 torrents errored"])

    def test_immich_storage(self) -> None:
        self.assertEqual(server.evaluate_immich_storage({"diskUsagePercentage": 70.0}), [])
        self.assertEqual(ids(server.evaluate_immich_storage({"diskUsagePercentage": 86.2})), {"immich.storage": "warning"})
        self.assertEqual(ids(server.evaluate_immich_storage({"diskUsagePercentage": 96})), {"immich.storage": "critical"})

    def test_pinepods_queue_hours(self) -> None:
        episodes = [
            {"episodeduration": 3600 * 5, "listenduration": 1800, "completed": False},
            {"episodeduration": 3600 * 4, "listenduration": 0, "completed": False},
            {"episodeduration": 3600 * 10, "listenduration": 0, "completed": True},
        ]
        alerts = server.evaluate_pinepods_queue(episodes, min_hours=6.0, url="https://podcasts.example.com")
        self.assertEqual(len(alerts), 1)
        self.assertEqual((alerts[0].id, alerts[0].severity), ("pinepods.queue", "info"))
        self.assertEqual(alerts[0].title, "8.5h in PinePods queue")
        self.assertEqual(alerts[0].detail, "2 episodes queued")
        self.assertEqual(server.evaluate_pinepods_queue(episodes, min_hours=10.0), [])


class PayloadSyncTests(unittest.TestCase):
    def source(self, sid: str, age_h: float, status: str = "healthy", error: str | None = None) -> dict:
        return {
            "id": sid,
            "label": server.PAYLOAD_SOURCE_LABELS.get(sid, sid),
            "status": status,
            "last_synced_at": iso(NOW - 60),
            "last_success_at": iso(NOW - age_h * 3600),
            "last_error": error,
        }

    def test_healthy_sources_are_silent(self) -> None:
        sources = [self.source(s, i * 0.9) for s, i in server.PAYLOAD_SYNC_INTERVAL_HOURS.items()]
        self.assertEqual(server.evaluate_payload_sync(sources, NOW, health_observed_at=iso(NOW - 3600)), [])

    def test_stale_windows_per_source(self) -> None:
        self.assertEqual(server.payload_stale_hours("listenbrainz"), 2.25)
        self.assertEqual(server.payload_stale_hours("hevy"), 12.0)
        self.assertEqual(server.payload_stale_hours("github"), 18.0)
        self.assertEqual(server.payload_stale_hours("unknown"), 24.0)
        self.assertEqual(server.payload_stale_hours("hevy", {"hevy": 30.0}), 30.0)
        alerts = server.evaluate_payload_sync([self.source("listenbrainz", 3.0), self.source("hevy", 10.0)], NOW)
        self.assertEqual(ids(alerts), {"site.sync": "warning"})
        self.assertIn("ListenBrainz stale 3h", alerts[0].detail)
        self.assertNotIn("Hevy", alerts[0].detail)

    def test_error_status_flags_after_two_intervals(self) -> None:
        fresh = server.evaluate_payload_sync([self.source("github", 1.0, "error", "Upstream request failed (502)")], NOW)
        self.assertEqual(fresh, [])
        alerts = server.evaluate_payload_sync([self.source("github", 13.0, "error", "Upstream request failed (502)")], NOW)
        self.assertIn("GitHub Upstream request failed (502) (13h)", alerts[0].detail)

    def test_pending_and_never_synced(self) -> None:
        pending = {"id": "bluesky", "status": "pending", "last_success_at": None}
        self.assertEqual(server.evaluate_payload_sync([pending], NOW), [])
        broken = {"id": "wetrakr", "label": "WeTrakr", "status": "error", "last_success_at": None, "last_error": "403\nmore"}
        alerts = server.evaluate_payload_sync([broken], NOW)
        self.assertIn("WeTrakr never synced: 403", alerts[0].detail)

    def test_health_connect_webhook(self) -> None:
        alerts = server.evaluate_payload_sync([], NOW, health_observed_at=iso(NOW - 40 * 3600))
        self.assertEqual(ids(alerts), {"site.health-connect": "warning"})
        self.assertEqual(server.evaluate_payload_sync([], NOW, health_observed_at=iso(NOW - 40 * 3600), health_stale_hours=0), [])
        # Payload returns millisecond timestamps.
        self.assertIsNotNone(server._parse_iso("2026-01-31T09:00:00.000Z"))

    def test_parse_overrides(self) -> None:
        self.assertEqual(server.parse_stale_overrides("listenbrainz=3, hevy=12,bad,x=y"), {"listenbrainz": 3.0, "hevy": 12.0})


class TailscaleTests(unittest.TestCase):
    def dev(self, name: str, days: float, disabled: bool = False, seen_days_ago: float = 0.0) -> dict:
        return {
            "hostname": name,
            "name": f"{name}.long-barometric.ts.net",
            "keyExpiryDisabled": disabled,
            "expires": iso(NOW + days * 86400),
            "lastSeen": iso(NOW - seen_days_ago * 86400),
        }

    def test_expiry_windows(self) -> None:
        self.assertEqual(server.evaluate_tailscale_devices([self.dev("rgo-vps", 30)], NOW), [])
        self.assertEqual(server.evaluate_tailscale_devices([self.dev("rgo-vps", 5, disabled=True)], NOW), [])
        warn = server.evaluate_tailscale_devices([self.dev("rgo-laptop", 10)], NOW)
        self.assertEqual(ids(warn), {"tailscale.keys": "warning"})
        crit = server.evaluate_tailscale_devices([self.dev("rgo-laptop", 10), self.dev("rgo-nas", 2)], NOW)
        self.assertEqual(ids(crit), {"tailscale.keys": "critical"})
        self.assertTrue(crit[0].detail.startswith("rgo-nas (2d)"))

    def test_ignores_retired_unset_and_listed(self) -> None:
        devices = [
            self.dev("old-phone", -100, seen_days_ago=120),
            {"hostname": "x", "keyExpiryDisabled": False, "expires": "0001-01-01T00:00:00Z"},
            self.dev("tv", 1),
        ]
        self.assertEqual(server.evaluate_tailscale_devices(devices, NOW, ignore={"TV"}), [])
        expired = server.evaluate_tailscale_devices([self.dev("rgo-desktop", -1)], NOW)
        self.assertIn("expired", expired[0].detail)


class GithubWorkflowTests(unittest.TestCase):
    def run_(self, wid: int, name: str, conclusion: str, minutes_ago: int, branch: str = "main") -> dict:
        return {
            "workflow_id": wid,
            "name": name,
            "head_branch": branch,
            "status": "completed",
            "conclusion": conclusion,
            "created_at": iso(NOW - minutes_ago * 60),
            "html_url": f"https://github.com/o/r/actions/runs/{wid}{minutes_ago}",
        }

    def test_only_latest_decisive_run_per_workflow(self) -> None:
        runs = [
            self.run_(1, "CI", "success", 10),
            self.run_(1, "CI", "failure", 60),  # fixed since
            self.run_(2, "Deploy", "cancelled", 5),  # not decisive
            self.run_(2, "Deploy", "failure", 30),
            self.run_(3, "Lint", "failure", 1, branch="feature"),
        ]
        alerts = server.evaluate_github_workflows("rodrgds/montra", "main", runs)
        self.assertEqual(ids(alerts), {"github.ci.rodrgds/montra": "warning"})
        self.assertEqual(alerts[0].detail, "Deploy")
        self.assertEqual(alerts[0].title, "montra CI failing on main")
        self.assertEqual(alerts[0].url, "https://github.com/o/r/actions/runs/230")

    def test_green_is_silent(self) -> None:
        self.assertEqual(server.evaluate_github_workflows("o/r", "main", [self.run_(1, "CI", "success", 1)]), [])


class VikunjaTests(unittest.TestCase):
    def test_overdue(self) -> None:
        tasks = [
            {"title": "Pay rent", "due_date": iso(NOW - 3600)},
            {"title": "No due", "due_date": "0001-01-01T00:00:00Z"},
            {"title": "Later", "due_date": iso(NOW + 3600)},
        ]
        alerts = server.evaluate_vikunja_overdue(tasks, NOW)
        self.assertEqual(alerts[0].title, "1 overdue high-priority Vikunja task")


class ProbeWiringTests(unittest.TestCase):
    def test_only_configured_probes_are_enabled(self) -> None:
        names = [n for n, _ in server.build_probes({"PUBLIC_URLS": ""}, None, {})]
        self.assertEqual(names, [])
        env = {
            "PUBLIC_URLS": "https://rgo.pt",
            "BAZARR_URL": "http://b",
            "BAZARR_API_KEY": "k",
            "PAYLOAD_URL": "https://cms.rgo.pt",
            "PAYLOAD_API_KEY": "k",
            "TAILSCALE_API_KEY": "k",
            "GITHUB_TOKEN": "t",
            "GITHUB_WORKFLOW_REPOS": "getopenpost/openpost, rodrgds/montra@release, bogus",
            "IMMICH_URL": "http://i",
            "IMMICH_API_KEY": "k",
        }
        names = [n for n, _ in server.build_probes(env, Path("/nonexistent"), {})]
        for expected in (
            "nas-facts",
            "bazarr",
            "immich",
            "uptime:rgo.pt",
            "github-issues",
            "github-ci:getopenpost/openpost",
            "github-ci:rodrgds/montra",
            "payload",
            "tailscale",
        ):
            self.assertIn(expected, names)
        self.assertNotIn("github-ci:bogus", names)

    def test_missing_nas_facts_file_alerts(self) -> None:
        probes = dict(server.build_probes({"PUBLIC_URLS": ""}, Path("/nonexistent/host-facts.json"), {}))
        self.assertEqual(ids(probes["nas-facts"](NOW, {})), {"nas.host-facts": "warning"})


class FakeUpstream:
    """A local HTTP server answering fixed JSON per path, recording headers."""

    def __init__(self, routes: dict[str, tuple[int, object]]) -> None:
        self.routes = routes
        self.seen: list[tuple[str, dict[str, str]]] = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.seen.append((self.path, dict(self.headers)))
                status, body = outer.routes.get(self.path, (404, {"error": "nope"}))
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a) -> None:
                return

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class ProbeHttpTests(unittest.TestCase):
    def test_payload_probe_uses_real_slugs_and_api_key_header(self) -> None:
        now = time.time()
        up = FakeUpstream(
            {
                "/api/data_sources?limit=100&depth=0": (
                    200,
                    {"docs": [{"id": "listenbrainz", "label": "ListenBrainz", "status": "healthy", "last_success_at": iso(now - 5 * 3600)}]},
                ),
                "/api/health_days?limit=1&depth=0&sort=-observed_at": (200, {"docs": [{"observed_at": iso(now - 3600)}]}),
            }
        )
        try:
            env = {"PUBLIC_URLS": "", "PAYLOAD_URL": up.url, "PAYLOAD_API_KEY": "abc"}
            probe = dict(server.build_probes(env, None, {}))["payload"]
            self.assertEqual(ids(probe(now, {})), {"site.sync": "warning"})
            self.assertEqual(up.seen[0][1].get("Authorization"), "users API-Key abc")
        finally:
            up.close()

    def test_bazarr_probe_and_unreachable(self) -> None:
        up = FakeUpstream({"/api/system/health": (200, {"data": [{"object": "Radarr", "issue": "down"}]})})
        try:
            env = {"PUBLIC_URLS": "", "BAZARR_URL": up.url, "BAZARR_API_KEY": "k"}
            probe = dict(server.build_probes(env, None, {}))["bazarr"]
            self.assertEqual(ids(probe(NOW, {})), {"media.bazarr": "warning"})
            self.assertEqual(up.seen[0][1].get("X-Api-Key") or up.seen[0][1].get("X-API-KEY"), "k")
        finally:
            up.close()
        probe = dict(server.build_probes({"PUBLIC_URLS": "", "BAZARR_URL": up.url, "BAZARR_API_KEY": "k"}, None, {}))["bazarr"]
        self.assertEqual([a.title for a in probe(NOW, {})], ["Bazarr unreachable"])

    def test_vps_facts_probe_fills_context(self) -> None:
        now = time.time()
        up = FakeUpstream({"/facts.json": (200, {"generatedAt": iso(now), "siteContentAgeMin": 5.0})})
        try:
            ctx: dict = {}
            probe = dict(server.build_probes({"PUBLIC_URLS": "", "VPS_FACTS_URL": up.url}, None, {}))["vps-facts"]
            self.assertEqual(probe(now, ctx), [])
            self.assertEqual(ctx["vps_facts"]["siteContentAgeMin"], 5.0)
        finally:
            up.close()


class CollectorTests(unittest.TestCase):
    def test_probes_run_concurrently(self) -> None:
        def slow(now, ctx):
            time.sleep(0.4)
            return [server.Alert(id=f"x.{threading.get_ident()}", severity="info", title="x", confirm_polls=1)]

        c = server.RadarCollector(None, env={}, probes=[(f"p{i}", slow) for i in range(6)], max_workers=6)
        start = time.monotonic()
        snap = c.poll_once()
        self.assertLess(time.monotonic() - start, 1.5)
        self.assertEqual(len(snap["items"]), 6)

    def test_failing_probe_is_isolated(self) -> None:
        def boom(now, ctx):
            raise RuntimeError("kaput")

        def ok(now, ctx):
            return [server.Alert(id="ok", severity="warning", title="ok", confirm_polls=1)]

        c = server.RadarCollector(None, env={}, probes=[("boom", boom), ("ok", ok)])
        for _ in range(2):
            snap = c.poll_once()
            self.assertEqual([i["id"] for i in snap["items"]], ["ok"])
        snap = c.poll_once()  # third consecutive failure surfaces
        self.assertEqual({i["id"] for i in snap["items"]}, {"ok", "radar.probe.boom"})

    def test_slow_probe_times_out_and_keeps_last_verdict(self) -> None:
        calls = {"n": 0}

        def flaky(now, ctx):
            calls["n"] += 1
            if calls["n"] > 1:
                time.sleep(1.5)
            return [server.Alert(id="nas.volume", severity="warning", title="full", confirm_polls=2)]

        c = server.RadarCollector(None, env={}, probes=[("flaky", flaky)], probe_timeout=0.3)
        self.assertEqual(c.poll_once()["items"], [])
        start = time.monotonic()
        snap = c.poll_once()
        self.assertLess(time.monotonic() - start, 1.0)
        # Carried-forward verdict confirms on the second poll despite the timeout.
        self.assertEqual([i["id"] for i in snap["items"]], ["nas.volume"])

    def test_cross_check_and_sorting(self) -> None:
        def nas(now, ctx):
            ctx["nas_facts"] = {"vaultPublish": {"pushedAgeMin": 60.0}}
            return [server.Alert(id="b", severity="info", title="b", confirm_polls=1)]

        def vps(now, ctx):
            ctx["vps_facts"] = {"siteContentAgeMin": 500.0}
            return [server.Alert(id="a", severity="critical", title="a", confirm_polls=1)]

        c = server.RadarCollector(None, env={}, probes=[("nas", nas), ("vps", vps)])
        c.poll_once()
        snap = c.poll_once()
        self.assertEqual([i["id"] for i in snap["items"]], ["a", "vault.receiver", "b"])

    def test_health_states(self) -> None:
        c = server.RadarCollector(None, env={}, probes=[], poll_seconds=300)
        h = c.health()
        self.assertEqual((h["ok"], h["ready"], h["lastPoll"]), (True, False, None))
        self.assertFalse(c.health(now=c.started_at + 3600)["ok"])
        c.poll_once()
        h = c.health()
        self.assertTrue(h["ok"] and h["ready"])
        self.assertIsNotNone(h["lastPoll"])
        self.assertFalse(c.health(now=time.time() + 3 * 300 + 121)["ok"])


class HttpServerTests(unittest.TestCase):
    def test_bearer_auth_healthz_and_nonblocking_start(self) -> None:
        release = threading.Event()

        def blocked(now, ctx):
            release.wait(5)
            return [server.Alert(id="slow", severity="warning", title="slow", confirm_polls=1)]

        collector = server.RadarCollector(None, env={}, probes=[("blocked", blocked)], probe_timeout=10)
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(collector, "secret-xyz-0123456789"))
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        stop = threading.Event()
        server.start_poller(collector, 300, stop)
        base = f"http://127.0.0.1:{port}"
        try:
            # Answers while the first poll is still blocked.
            with urllib.request.urlopen(f"{base}/healthz", timeout=2) as resp:
                body = json.loads(resp.read())
                self.assertEqual((resp.status, body["ok"], body["ready"], body["lastPoll"]), (200, True, False, None))
            for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "secret-xyz-0123456789"}):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(urllib.request.Request(f"{base}/radar.json", headers=headers), timeout=2)
                self.assertEqual(ctx.exception.code, 401)
            req = urllib.request.Request(f"{base}/radar.json", headers={"Authorization": "Bearer secret-xyz-0123456789"})
            with urllib.request.urlopen(req, timeout=2) as resp:
                self.assertEqual(resp.headers["Cache-Control"], "no-store")
                self.assertEqual(json.loads(resp.read())["items"], [])
            release.set()
            deadline = time.time() + 3
            while not collector.health()["ready"] and time.time() < deadline:
                time.sleep(0.05)
            with urllib.request.urlopen(req, timeout=2) as resp:
                body = json.loads(resp.read())
                self.assertEqual(body["version"], 1)
                self.assertEqual([i["id"] for i in body["items"]], ["slow"])
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{base}/other", timeout=2)
            self.assertEqual(ctx.exception.code, 404)
        finally:
            stop.set()
            release.set()
            httpd.shutdown()
            httpd.server_close()

    def test_empty_token_denies_everything(self) -> None:
        collector = server.RadarCollector(None, env={}, probes=[])
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(collector, ""))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{httpd.server_address[1]}/radar.json", headers={"Authorization": "Bearer "}
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=2)
            self.assertEqual(ctx.exception.code, 401)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_main_refuses_without_token(self) -> None:
        self.assertEqual(server.main(["--port", "0"]), 2)


SMART_OK = """smartctl 6.5
=== START OF READ SMART DATA SECTION ===
SMART overall-health self-assessment test result: PASSED

ID# ATTRIBUTE_NAME          FLAG     VALUE WORST THRESH TYPE      UPDATED  WHEN_FAILED RAW_VALUE
  5 Reallocated_Sector_Ct   0x0033   100   100   005    Pre-fail  Always       -       8
194 Temperature_Celsius     0x0002   171   171   000    Old_age   Always       -       53 (Min/Max 20/58)
197 Current_Pending_Sector  0x0022   100   100   000    Old_age   Always       -       0
198 Offline_Uncorrectable   0x0008   100   100   000    Old_age   Offline      -       0
"""


@unittest.skipUnless(sys.platform != "win32", "needs a POSIX shell")
class HostFactsScriptTests(unittest.TestCase):
    def test_syntax(self) -> None:
        subprocess.run(["sh", "-n", str(HERE / "host_facts.sh")], check=True)

    def test_fixture_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vol = root / "volume1"
            proc = root / "proc"
            proc.mkdir()
            (proc / "loadavg").write_text("0.5 0.7 1.25 1/200 1234\n")
            (proc / "meminfo").write_text(
                "MemTotal: 10000000 kB\nMemAvailable: 2500000 kB\nSwapTotal: 4000000 kB\nSwapFree: 3000000 kB\n"
            )
            (proc / "mdstat").write_text("md2 : active raid1 sata1p5[0]\n      [1/1] [U]\n")
            dev = root / "dev"
            dev.mkdir()
            (dev / "sata1").write_text("")
            smartctl = root / "smartctl"
            smartctl.write_text("#!/bin/sh\ncat <<'EOF'\n" + SMART_OK + "EOF\n")
            smartctl.chmod(0o755)

            mirror = vol / "docker" / "vault-mirror"
            agent = vol / "docker" / "vault-agent" / "vault"
            for d in (mirror / "vault" / "site", mirror / "publisher", mirror / "backups", agent / "site", vol / "docker" / "hermes" / "data"):
                d.mkdir(parents=True)
            now = time.time()
            old, new = now - 3 * 3600, now - 1800
            for base, mtime in ((mirror / "vault", old), (agent, new)):
                note = base / "site" / "note.md"
                note.write_text("x")
                os.utime(note, (mtime, mtime))
            hidden = agent / ".obsidian"
            hidden.mkdir()
            (hidden / "newer.json").write_text("{}")
            dump = mirror / "backups" / "secondbrain-20261215T034000Z.json.gz"
            with gzip.open(dump, "wb") as f:
                f.write(b"{}")
            os.utime(dump, (now - 7200, now - 7200))
            (mirror / "publisher" / "manifest.json").write_text('{"files": [1]}')
            pushed = mirror / "publisher" / "pushed-manifest.json"
            pushed.write_text('{"files": []}')
            os.utime(pushed, (now - 3600, now - 3600))
            (mirror / "publisher" / "publisher.log").write_text(
                "vault-publish: pushed 3 files\nvault-publish: incomplete mirror, retrying next run: 1 note(s)\n"
            )
            (mirror / "publisher" / "mirror.log").write_text("mirror: only 3 notes in /x; not copying\n")
            (vol / "docker" / "hermes" / "data" / "state.db").write_bytes(b"0" * 1234)

            out = root / "state" / "host-facts.json"
            env = dict(
                os.environ,
                HOST_FACTS_OUT=str(out),
                HOST_FACTS_PYTHON=sys.executable,
                HOST_FACTS_VOLUME=str(vol),
                HOST_FACTS_ROOTFS=tmp,
                HOST_FACTS_PROC=str(proc),
                HOST_FACTS_SMARTCTL=str(smartctl),
                HOST_FACTS_DISK_GLOB=str(dev / "sata[0-9]"),
            )
            subprocess.run(["sh", str(HERE / "host_facts.sh")], check=True, env=env)
            facts = json.loads(out.read_text())

        self.assertEqual(facts["errors"], [])
        self.assertEqual(facts["load15"], 1.25)
        self.assertEqual(facts["memAvailPct"], 25.0)
        self.assertEqual(facts["swapUsedBytes"], 1000000 * 1024)
        self.assertFalse(facts["volume1"]["degraded"])
        self.assertIn("usedPct", facts["rootfs"])
        self.assertEqual(
            facts["disks"],
            [{"health": "PASSED", "reallocated": 8, "temperatureC": 53, "pending": 0, "offlineUncorrectable": 0, "device": "sata1"}],
        )
        self.assertTrue(facts["smartAvailable"])
        self.assertAlmostEqual(facts["couchdbDump"]["ageHours"], 2.0, delta=0.1)
        self.assertAlmostEqual(facts["vaultMirror"]["lagMin"], 150.0, delta=1.0)
        self.assertIn("not copying", facts["vaultMirror"]["refusal"])
        self.assertTrue(facts["vaultPublish"]["pending"])
        self.assertIn("incomplete mirror", facts["vaultPublish"]["blocked"])
        self.assertEqual(facts["hermesDbBytes"], 1234)

        got = ids(server.evaluate_nas_facts(facts, time.time()))
        self.assertEqual(got["nas.disk.health"], "critical")
        self.assertEqual(got["nas.disk.temperature"], "warning")
        self.assertIn("vault.mirror", got)
        self.assertIn("vault.publish", got)


if __name__ == "__main__":
    unittest.main()
