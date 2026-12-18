#!/usr/bin/env python3
"""Radar aggregator server for Obsidian Paper Planner's Day dashboard.

Polls local NAS host facts, a GET-only Docker socket proxy, rgo-vps facts and
Glances over Tailscale, the media stack (Prowlarr, Sonarr, Radarr, Lidarr,
Bazarr, qBittorrent), Immich, PinePods, Vikunja, GitHub (OpenPost issues and
PRs, failed default-branch workflows), Tailscale device key expiry, the
personal site's Payload sync health, and public HTTPS/TLS endpoints. Emits
exception-only alerts (plus the optional PinePods queue info item) in Paper
Planner's generic Radar JSON format on GET /radar.json.

Probes run concurrently with per-probe isolation: one slow or broken upstream
never stalls the poll or hides the others. The HTTP server starts at once and
the first poll runs in the background.

Standard library only; runs non-root with a read-only rootfs.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hmac
import http.cookiejar
import http.server
import json
import os
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Mapping

GIB = 1024 ** 3
USER_AGENT = "rgo-radar/2.0"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024

DEFAULT_PUBLIC_URLS = (
    "https://rgo.pt,https://app.openpo.st,https://unprompted.to,"
    "https://openfloat.rocks,https://mind.rgo.pt,https://vault.rgo.pt"
)

# Personal-site sync sources (personal-website src/lib/personal-data/model.ts
# SYNC_SOURCES) and their systemd timer intervals in hours
# (~/.config/home modules/hosting/sites/personal.nix).
PAYLOAD_SYNC_INTERVAL_HOURS: dict[str, float] = {
    "listenbrainz": 0.25,
    "hevy": 4.0,
    "github": 6.0,
    "leetcode": 6.0,
    "wetrakr": 2.0,
    "bluesky": 1.0,
    "weather": 6.0,
}
PAYLOAD_SOURCE_LABELS = {
    "listenbrainz": "ListenBrainz",
    "hevy": "Hevy",
    "github": "GitHub",
    "leetcode": "LeetCode",
    "wetrakr": "WeTrakr",
    "bluesky": "Bluesky",
    "weather": "Weather",
}


@dataclass
class Alert:
    id: str
    severity: str  # "critical" | "warning" | "info"
    title: str
    detail: str = ""
    url: str = ""
    category: str = ""
    confirm_polls: int = 2
    since: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "severity": self.severity,
            "title": self.title,
        }
        if self.detail:
            out["detail"] = self.detail
        if self.url:
            out["url"] = self.url
        if self.category:
            out["category"] = self.category
        if self.since:
            out["since"] = self.since
        return out


@dataclass
class _Streak:
    hits: int = 0
    since: str = ""


class HysteresisTracker:
    """Only surfaces alerts after `confirm_polls` consecutive failing polls."""

    def __init__(self) -> None:
        self._streaks: dict[str, _Streak] = {}

    def apply(self, raw_alerts: list[Alert], now_iso: str) -> list[Alert]:
        seen: set[str] = set()
        confirmed: list[Alert] = []
        for alert in raw_alerts:
            if alert.id in seen:
                continue
            seen.add(alert.id)
            streak = self._streaks.get(alert.id)
            if streak is None:
                streak = _Streak(hits=1, since=now_iso)
                self._streaks[alert.id] = streak
            else:
                streak.hits += 1
            if streak.hits >= max(1, alert.confirm_polls):
                confirmed.append(replace(alert, since=alert.since or streak.since))
        for stale_id in [k for k in self._streaks if k not in seen]:
            del self._streaks[stale_id]
        return confirmed


# --------------------------------------------------------------------------
# Small helpers


def _http_json(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
    opener: urllib.request.OpenerDirector | None = None,
) -> Any:
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": USER_AGENT, **(headers or {})},
    )
    open_fn = opener.open if opener is not None else urllib.request.urlopen
    with open_fn(req, timeout=timeout) as resp:
        body = resp.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise ValueError(f"response over {MAX_RESPONSE_BYTES} bytes")
    return json.loads(body.decode("utf-8"))


def _err(exc: BaseException) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        return str(exc.reason)[:80]
    return (str(exc) or type(exc).__name__)[:80]


def _fmt_gb(num_bytes: float) -> str:
    return f"{num_bytes / GIB:.0f} GB"


def _fmt_age_hours(hours: float) -> str:
    if hours < 1.0:
        return f"{hours * 60:.0f}m"
    if hours < 48.0:
        return f"{hours:.0f}h"
    return f"{hours / 24:.0f}d"


def _plural(n: int, one: str, many: str | None = None) -> str:
    return one if n == 1 else (many or one + "s")


def _num(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_iso(ts: Any) -> float | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        cleaned = ts.strip().replace("Z", "+00:00")
        # Python < 3.11 rejects fractional seconds that are not 3 or 6 digits.
        if "." in cleaned:
            head, _, tail = cleaned.partition(".")
            frac = ""
            rest = ""
            for i, ch in enumerate(tail):
                if not ch.isdigit():
                    rest = tail[i:]
                    break
                frac += ch
            cleaned = f"{head}.{(frac + '000000')[:6]}{rest}"
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, OverflowError):
        return None


def _csv(value: str) -> list[str]:
    return [x.strip() for x in value.split(",") if x.strip()]


def _env_float(env: Mapping[str, str], key: str, default: float) -> float:
    try:
        return float(env.get(key, "") or default)
    except ValueError:
        return default


# --------------------------------------------------------------------------
# Evaluators: pure functions from upstream data to alerts


def evaluate_nas_facts(data: dict[str, Any], now: float, nas_url: str = "") -> list[Alert]:
    alerts: list[Alert] = []
    vol = data.get("volume1") or {}
    used = _num(vol.get("usedPct"))
    free = _num(vol.get("freeBytes"))
    degraded = bool(vol.get("degraded"))
    smart_failed = [str(x) for x in (vol.get("smartErrors") or [])]

    # Disk health: the DS420+ data volume is a single, unmirrored HDD.
    problems: list[str] = []
    if degraded:
        problems.append("volume degraded")
    for disk in data.get("disks") or []:
        if not isinstance(disk, dict):
            continue
        name = str(disk.get("device", "disk"))
        if str(disk.get("health", "")).upper() == "FAILED" and name not in smart_failed:
            smart_failed.append(name)
        sectors = []
        for key, label in (
            ("reallocated", "reallocated"),
            ("pending", "pending"),
            ("offlineUncorrectable", "uncorrectable"),
        ):
            count = int(_num(disk.get(key)))
            if count > 0:
                sectors.append(f"{count} {label}")
        if sectors:
            problems.append(f"{name}: {', '.join(sectors)}")
    if smart_failed:
        problems.insert(0, f"SMART FAILED: {', '.join(smart_failed)}")
    if problems:
        alerts.append(
            Alert(
                id="nas.disk.health",
                severity="critical",
                title="NAS disk health error",
                detail=" · ".join(problems)[:120] + " · single disk, back up now",
                url=nas_url,
                category="nas",
                confirm_polls=1,
            )
        )

    hottest: tuple[float, str] | None = None
    for disk in data.get("disks") or []:
        if isinstance(disk, dict) and disk.get("temperatureC") is not None:
            temp = _num(disk.get("temperatureC"))
            if hottest is None or temp > hottest[0]:
                hottest = (temp, str(disk.get("device", "disk")))
    if hottest is not None and hottest[0] >= 52.0:
        alerts.append(
            Alert(
                id="nas.disk.temperature",
                severity="critical" if hottest[0] >= 58.0 else "warning",
                title=f"NAS disk at {hottest[0]:.0f}°C",
                detail=f"{hottest[1]} · check airflow and fans",
                url=nas_url,
                category="nas",
            )
        )

    if data.get("smartAvailable") is False:
        alerts.append(
            Alert(
                id="nas.smart.unavailable",
                severity="warning",
                title="NAS SMART data unavailable",
                detail="host_facts.sh found no smartctl output",
                url=nas_url,
                category="nas",
                confirm_polls=3,
            )
        )

    if used >= 92.0:
        alerts.append(
            Alert(
                id="nas.volume",
                severity="critical",
                title=f"NAS volume1 {used:.0f}% full",
                detail=f"{_fmt_gb(free)} free · single disk",
                url=nas_url,
                category="nas",
            )
        )
    elif used >= 85.0:
        alerts.append(
            Alert(
                id="nas.volume",
                severity="warning",
                title=f"NAS volume1 {used:.0f}% full",
                detail=f"{_fmt_gb(free)} free",
                url=nas_url,
                category="nas",
            )
        )

    rootfs = data.get("rootfs") or {}
    root_used = rootfs.get("usedPct")
    if root_used is not None and _num(root_used) >= 80.0:
        pct = _num(root_used)
        alerts.append(
            Alert(
                id="nas.rootfs",
                severity="critical" if pct >= 90.0 else "warning",
                title=f"DSM system partition {pct:.0f}% full",
                detail=f"{_num(rootfs.get('freeBytes')) / (1024 ** 2):.0f} MB free · breaks DSM updates and Docker",
                url=nas_url,
                category="nas",
            )
        )

    load15 = _num(data.get("load15"))
    cores = max(1, int(_num(data.get("cores"), 2.0) or 2))
    if load15 / cores > 2.0:
        alerts.append(
            Alert(
                id="nas.cpu",
                severity="warning",
                title=f"NAS sustained load {load15:.1f}",
                detail=f"{cores} cores · 15m avg",
                url=nas_url,
                category="nas",
                confirm_polls=6,  # 30 min at 5-min poll
            )
        )

    mem_avail = _num(data.get("memAvailPct"), 100.0)
    swap_used = _num(data.get("swapUsedBytes"))
    if mem_avail < 10.0:
        alerts.append(
            Alert(
                id="nas.memory",
                severity="warning",
                title=f"NAS memory low ({mem_avail:.0f}% free)",
                detail=f"swap {swap_used / GIB:.1f} GB",
                url=nas_url,
                category="nas",
                confirm_polls=3,
            )
        )
    elif swap_used > 2.0 * GIB:
        alerts.append(
            Alert(
                id="nas.swap",
                severity="warning",
                title=f"NAS swap high ({swap_used / GIB:.1f} GB)",
                detail="check container memory",
                url=nas_url,
                category="nas",
            )
        )

    dump = data.get("couchdbDump") or {}
    dump_age = dump.get("ageHours")
    dump_size = int(_num(dump.get("sizeBytes")))
    if dump_age is not None and (_num(dump_age) > 36.0 or dump_size == 0):
        alerts.append(
            Alert(
                id="vault.couchdb-dump",
                severity="warning",
                title="Vault CouchDB backup stale",
                detail="empty dump" if dump_size == 0 else f"last dump {_num(dump_age):.0f}h ago",
                category="vault",
            )
        )
    elif "couchdbDump" in data and dump_age is None:
        alerts.append(
            Alert(
                id="vault.couchdb-dump",
                severity="warning",
                title="Vault CouchDB backup missing",
                detail="no secondbrain-*.json.gz in vault-mirror/backups",
                category="vault",
                confirm_polls=3,
            )
        )

    mirror = data.get("vaultMirror")
    if isinstance(mirror, dict):
        lag = mirror.get("lagMin")
        refusal = str(mirror.get("refusal") or "")
        if refusal:
            alerts.append(
                Alert(
                    id="vault.mirror",
                    severity="warning",
                    title="Vault mirror refusing to copy",
                    detail=refusal[:110],
                    category="vault",
                )
            )
        elif lag is not None and _num(lag) > 15.0:
            alerts.append(
                Alert(
                    id="vault.mirror",
                    severity="warning",
                    title="Vault mirror stalled",
                    detail=f"{_num(lag):.0f}m behind vault-agent",
                    category="vault",
                )
            )

    publish = data.get("vaultPublish")
    if isinstance(publish, dict):
        blocked = str(publish.get("blocked") or "")
        if blocked:
            alerts.append(
                Alert(
                    id="vault.publish",
                    severity="warning",
                    title="Vault publishing blocked",
                    detail=blocked[:110],
                    url="https://rgo.pt",
                    category="vault",
                    confirm_polls=3,
                )
            )
        elif publish.get("pending") and _num(publish.get("manifestAgeMin"), 0.0) <= 10.0 and _num(
            publish.get("pushedAgeMin"), 0.0
        ) > 15.0:
            alerts.append(
                Alert(
                    id="vault.publish",
                    severity="warning",
                    title="Vault publish not reaching rgo.pt",
                    detail="export built but push failing",
                    url="https://rgo.pt",
                    category="vault",
                    confirm_polls=3,
                )
            )

    hermes_bytes = data.get("hermesDbBytes")
    if hermes_bytes is not None and _num(hermes_bytes) > 2.0 * GIB:
        alerts.append(
            Alert(
                id="hermes.db",
                severity="warning",
                title=f"Hermes state.db is {_num(hermes_bytes) / GIB:.1f} GB",
                detail="consider vacuum/prune",
                category="nas",
            )
        )

    errors = [str(e) for e in (data.get("errors") or [])]
    if errors:
        alerts.append(
            Alert(
                id="nas.host-facts.partial",
                severity="warning",
                title="NAS host-facts partly failing",
                detail="; ".join(errors)[:110],
                category="nas",
                confirm_polls=3,
            )
        )

    gen = _parse_iso(data.get("generatedAt"))
    if gen is not None and (now - gen) > 20 * 60:
        alerts.append(
            Alert(
                id="nas.host-facts",
                severity="warning",
                title="NAS host-facts cron stale",
                detail=f"last ran {int((now - gen) // 60)}m ago",
                category="nas",
            )
        )
    return alerts


def evaluate_docker_containers(
    containers: list[dict[str, Any]],
    expected_names: set[str],
    portainer_url: str = "",
) -> list[Alert]:
    alerts: list[Alert] = []
    unhealthy: list[str] = []
    running_names: set[str] = set()
    for c in containers:
        names = c.get("Names") or []
        name = (names[0] if names else str(c.get("Id", ""))[:12]).lstrip("/")
        state = str(c.get("State", "")).lower()
        status = str(c.get("Status", "")).lower()
        if state == "running":
            running_names.add(name)
        if "(unhealthy)" in status or state == "restarting":
            unhealthy.append(name)
    if unhealthy:
        alerts.append(
            Alert(
                id="nas.containers.unhealthy",
                severity="warning",
                title=f"NAS containers unhealthy ({len(unhealthy)})",
                detail=", ".join(sorted(unhealthy)[:4]),
                url=portainer_url,
                category="nas",
            )
        )
    missing = sorted(expected_names - running_names)
    if missing:
        alerts.append(
            Alert(
                id="nas.containers.down",
                severity="warning",
                title=f"NAS containers stopped ({len(missing)})",
                detail=", ".join(missing[:4]),
                url=portainer_url,
                category="nas",
            )
        )
    return alerts


def evaluate_vps_glances(
    cpu: dict[str, Any] | None,
    mem: dict[str, Any] | None,
    fs_list: list[dict[str, Any]] | None,
    glances_url: str = "",
) -> list[Alert]:
    alerts: list[Alert] = []
    if isinstance(fs_list, list):
        for fs in fs_list:
            if isinstance(fs, dict) and fs.get("mnt_point") == "/":
                pct = _num(fs.get("percent"))
                free = _num(fs.get("free"))
                if pct >= 85.0:
                    alerts.append(
                        Alert(
                            id="vps.disk",
                            severity="critical" if pct >= 93.0 else "warning",
                            title=f"VPS disk {pct:.0f}% full",
                            detail=f"{_fmt_gb(free)} free",
                            url=glances_url,
                            category="vps",
                        )
                    )
                break
    if isinstance(cpu, dict):
        total = _num(cpu.get("total"))
        if total >= 85.0:
            alerts.append(
                Alert(
                    id="vps.cpu",
                    severity="warning",
                    title=f"VPS CPU sustained at {total:.0f}%",
                    detail="15m+ above 85%",
                    url=glances_url,
                    category="vps",
                    confirm_polls=3,
                )
            )
    if isinstance(mem, dict):
        used_pct = _num(mem.get("percent"))
        if used_pct >= 90.0:
            alerts.append(
                Alert(
                    id="vps.memory",
                    severity="warning",
                    title=f"VPS memory {used_pct:.0f}% used",
                    detail="less than 10% free",
                    url=glances_url,
                    category="vps",
                    confirm_polls=3,
                )
            )
    return alerts


def evaluate_vps_facts(facts: dict[str, Any], now: float | None = None) -> list[Alert]:
    alerts: list[Alert] = []
    collector_errors = [str(e) for e in (facts.get("collectorErrors") or []) if e]
    if collector_errors:
        alerts.append(
            Alert(
                id="vps.collector",
                severity="warning",
                title=f"VPS facts collector errors ({len(collector_errors)})",
                detail=", ".join(collector_errors[:3])[:110],
                category="vps",
            )
        )

    failed = facts.get("failedUnits") or []
    if failed:
        names = [str(u.get("unit", "")) for u in failed if isinstance(u, dict) and u.get("unit")]
        alerts.append(
            Alert(
                id="vps.units",
                severity="critical",
                title=f"VPS failed systemd units ({len(names)})",
                detail=", ".join(names[:4]),
                category="vps",
            )
        )

    # v2 schema emits `containers` with per-item `problem`; v1 emitted `podman`.
    containers_v2 = facts.get("containers")
    if isinstance(containers_v2, list):
        bad_items: list[tuple[str, str]] = []
        for c in containers_v2:
            if not isinstance(c, dict):
                continue
            prob = c.get("problem")
            if prob:
                bad_items.append((str(c.get("name", "?")), str(prob)))
        if bad_items:
            sev = (
                "critical"
                if any(prob in ("missing", "not-running", "restart-loop") for _, prob in bad_items)
                else "warning"
            )
            detail = ", ".join(f"{name} ({prob})" for name, prob in bad_items[:4])
            alerts.append(
                Alert(
                    id="vps.containers",
                    severity=sev,
                    title=f"VPS containers unhealthy ({len(bad_items)})",
                    detail=detail[:110],
                    category="vps",
                )
            )
    else:
        bad_pods = [
            str(p.get("name", ""))
            for p in (facts.get("podman") or [])
            if isinstance(p, dict)
            and ("unhealthy" in str(p.get("health", "")).lower() or str(p.get("state", "")).lower() == "restarting")
        ]
        if bad_pods:
            alerts.append(
                Alert(
                    id="vps.containers",
                    severity="warning",
                    title=f"VPS containers unhealthy ({len(bad_pods)})",
                    detail=", ".join(bad_pods[:4]),
                    category="vps",
                )
            )

    backup_parts: list[str] = []
    for r in facts.get("backupReceipts") or []:
        if not isinstance(r, dict):
            continue
        name = str(r.get("name", "?"))
        prob = r.get("problem")
        age = r.get("ageHours")
        if prob:
            if prob == "stale" and age is not None:
                backup_parts.append(f"{name} ({_num(age):.0f}h)")
            else:
                backup_parts.append(f"{name} ({prob})")
        elif age is not None and _num(age) > 36.0:
            backup_parts.append(f"{name} ({_num(age):.0f}h)")
    missing_raw = facts.get("missingBackups")
    if isinstance(missing_raw, list):
        for m in missing_raw:
            mname = str(m.get("name", "?")) if isinstance(m, dict) else str(m)
            backup_parts.append(f"{mname} (missing)")
    elif isinstance(missing_raw, (int, float)) and missing_raw > 0:
        backup_parts.append(f"{int(missing_raw)} datasets (missing)")
    if backup_parts:
        alerts.append(
            Alert(
                id="backup.freshness",
                severity="critical",
                title=f"VPS backups stale or missing ({len(backup_parts)})",
                detail=", ".join(backup_parts[:3]),
                category="backup",
            )
        )

    drill = facts.get("restoreDrill")
    if isinstance(drill, dict):
        age = drill.get("ageHours")
        prob = drill.get("problem")
        if prob == "overdue":
            alerts.append(
                Alert(
                    id="backup.restore",
                    severity="warning",
                    title="OpenPost restore drill overdue",
                    detail=f"last ran {_num(age) / 24:.0f}d ago" if age is not None else "overdue",
                    category="backup",
                )
            )
        elif prob or not drill.get("ok"):
            detail = str(prob or drill.get("status") or drill.get("error") or "failed")
            if prob == "last-run-failed" and drill.get("unitResult"):
                detail = f"unit {drill.get('unitResult')}"
            alerts.append(
                Alert(
                    id="backup.restore",
                    severity="critical",
                    title="OpenPost restore drill failed",
                    detail=detail[:110],
                    category="backup",
                )
            )
        elif age is not None and _num(age) > 8 * 24:
            alerts.append(
                Alert(
                    id="backup.restore",
                    severity="warning",
                    title="OpenPost restore drill overdue",
                    detail=f"last ran {_num(age) / 24:.0f}d ago",
                    category="backup",
                )
            )

    restore_checks = facts.get("restoreChecks")
    if isinstance(restore_checks, list):
        bad_checks = [
            f"{c.get('unit', '?')} ({c.get('result') or c.get('problem')})"
            for c in restore_checks
            if isinstance(c, dict) and c.get("problem")
        ]
        if bad_checks:
            alerts.append(
                Alert(
                    id="backup.restore.checks",
                    severity="critical",
                    title=f"VPS backup check failed ({len(bad_checks)})",
                    detail=", ".join(bad_checks[:3])[:110],
                    category="backup",
                )
            )

    oom = facts.get("oom")
    if isinstance(oom, dict):
        k = oom.get("kernel") if isinstance(oom.get("kernel"), dict) else {}
        d = oom.get("oomd") if isinstance(oom.get("oomd"), dict) else {}
        ooms = int(_num(k.get("count"))) + int(_num(d.get("count")))
        victims = [str(v) for v in (k.get("victims") or []) + (d.get("victims") or []) if v]
        oom_detail = f"killed: {', '.join(dict.fromkeys(victims))[:90]}" if victims else "check journalctl / systemd-oomd"
    else:
        ooms = int(_num(facts.get("oomKills24h"))) + int(_num(facts.get("oomdKills24h")))
        oom_detail = "check journalctl / systemd-oomd"
    if ooms > 0:
        alerts.append(
            Alert(
                id="vps.oom",
                severity="warning",
                title=f"VPS OOM kill in last 24h ({ooms})",
                detail=oom_detail,
                category="vps",
                confirm_polls=1,
            )
        )

    deploys = facts.get("deploys")
    if isinstance(deploys, dict):
        rb_fail = int(_num(deploys.get("rollbackFailures")))
        rb = int(_num(deploys.get("rollbacks")))
        failed_d = int(_num(deploys.get("failed")))
        routes = [str(r) for r in (deploys.get("routes") or []) if r]
        route_detail = ", ".join(routes[:4]) if routes else "check webhook-deploy journal"
        if rb_fail > 0:
            alerts.append(
                Alert(
                    id="vps.deploy",
                    severity="critical",
                    title=f"VPS deploy rollback FAILED ({rb_fail} in 24h)",
                    detail=route_detail,
                    category="vps",
                    confirm_polls=1,
                )
            )
        elif rb > 0 or failed_d > 0:
            summary_bits = []
            if rb:
                summary_bits.append(f"{rb} rolled back")
            if failed_d:
                summary_bits.append(f"{failed_d} failed")
            alerts.append(
                Alert(
                    id="vps.deploy",
                    severity="warning",
                    title=f"VPS deploy issues in 24h ({', '.join(summary_bits)})",
                    detail=route_detail,
                    category="vps",
                    confirm_polls=1,
                )
            )
    else:
        rollbacks = int(_num(facts.get("deployRollbacks24h")))
        if rollbacks > 0:
            alerts.append(
                Alert(
                    id="vps.deploy",
                    severity="warning",
                    title=f"VPS deploy rollback in last 24h ({rollbacks})",
                    detail="check webhook-deploy journal",
                    category="vps",
                    confirm_polls=1,
                )
            )

    caddy_tls = facts.get("caddyTlsErrors")
    if isinstance(caddy_tls, dict):
        acme = int(_num(caddy_tls.get("count")))
        domains = [str(d) for d in (caddy_tls.get("domains") or []) if d]
        acme_detail = ", ".join(domains[:4]) if domains else "check caddy journal"
    else:
        acme = int(_num(facts.get("acmeErrors24h")))
        acme_detail = "check caddy journal"
    if acme > 0:
        alerts.append(
            Alert(
                id="vps.acme",
                severity="warning",
                title=f"VPS certificate renewal errors ({acme} in 24h)",
                detail=acme_detail,
                category="vps",
                confirm_polls=1,
            )
        )

    ts = facts.get("tailscale")
    if isinstance(ts, dict):
        state = ts.get("backendState")
        if ts.get("problem") == "not-running" or (state is not None and str(state) != "Running"):
            alerts.append(
                Alert(
                    id="vps.tailscale",
                    severity="critical",
                    title=f"VPS Tailscale {state or 'not running'}",
                    detail="NAS polling and deploys use the tailnet",
                    category="vps",
                )
            )
        days = ts.get("keyExpiryDays")
        if not ts.get("keyExpiryDisabled") and days is not None and _num(days, 999.0) <= 14.0:
            d = _num(days)
            alerts.append(
                Alert(
                    id="vps.tailscale.key",
                    severity="critical" if d <= 3.0 else "warning",
                    title=f"VPS Tailscale key expires in {max(0, int(d))}d",
                    detail="disable key expiry or re-authenticate",
                    url="https://login.tailscale.com/admin/machines",
                    category="vps",
                    confirm_polls=1,
                )
            )

    sp = facts.get("sitePublish")
    if isinstance(sp, dict):
        sp_prob = sp.get("problem")
        if sp_prob == "no-current":
            alerts.append(
                Alert(
                    id="vault.receiver",
                    severity="critical",
                    title="rgo.pt has no live vault snapshot",
                    detail="personal-site-content current symlink missing",
                    url="https://rgo.pt",
                    category="vault",
                )
            )
        elif sp_prob == "receiver-failed":
            alerts.append(
                Alert(
                    id="vault.receiver",
                    severity="warning",
                    title="rgo.pt rejected the vault export",
                    detail=f"personal-site-content.service: {sp.get('unitResult') or 'failed'}",
                    url="https://rgo.pt",
                    category="vault",
                )
            )
        elif sp_prob == "stuck":
            mins = sp.get("pendingMinutes")
            alerts.append(
                Alert(
                    id="vault.receiver",
                    severity="warning",
                    title="Vault export stuck pending on rgo.pt",
                    detail=f"pending for {_num(mins):.0f}m" if mins is not None else "incoming differs from current",
                    url="https://rgo.pt",
                    category="vault",
                )
            )
    else:
        vp = facts.get("vaultPublish")
        if isinstance(vp, dict) and vp.get("ok") is False:
            alerts.append(
                Alert(
                    id="vault.receiver",
                    severity="warning",
                    title="rgo.pt rejected the vault export",
                    detail=str(vp.get("error") or vp.get("status") or "personal-site-content failed")[:110],
                    url="https://rgo.pt",
                    category="vault",
                )
            )
    return alerts


def evaluate_site_content(
    nas_facts: dict[str, Any] | None,
    vps_facts: dict[str, Any] | None,
    now: float | None = None,
) -> list[Alert]:
    """Cross-check: the NAS pushed an export the VPS never made live."""
    if not isinstance(nas_facts, dict) or not isinstance(vps_facts, dict):
        return []
    publish = nas_facts.get("vaultPublish")
    if not isinstance(publish, dict):
        return []
    pushed_age = publish.get("pushedAgeMin")
    live_age = vps_facts.get("siteContentAgeMin")
    if live_age is None:
        sp = vps_facts.get("sitePublish")
        if isinstance(sp, dict) and sp.get("currentSwappedAt"):
            swapped = _parse_iso(sp.get("currentSwappedAt"))
            if swapped is not None:
                ref_now = time.time() if now is None else now
                live_age = max(0.0, (ref_now - swapped) / 60.0)
    if pushed_age is None or live_age is None:
        return []
    gap = _num(live_age) - _num(pushed_age)
    if _num(pushed_age) >= 10.0 and gap > 30.0:
        return [
            Alert(
                id="vault.receiver",
                severity="warning",
                title="Pushed vault content not live on rgo.pt",
                detail=f"pushed {_num(pushed_age):.0f}m ago, live snapshot {_num(live_age):.0f}m old",
                url="https://rgo.pt",
                category="vault",
            )
        ]
    return []


def evaluate_prowlarr(
    statuses: list[dict[str, Any]],
    indexers: list[dict[str, Any]],
    health: list[dict[str, Any]],
    now: float,
    url: str = "",
) -> list[Alert]:
    alerts: list[Alert] = []
    names_by_id = {
        int(i["id"]): str(i.get("name", f"#{i['id']}")) for i in indexers if isinstance(i, dict) and "id" in i
    }
    disabled: list[str] = []
    for st in statuses:
        initial = _parse_iso(st.get("initialFailure"))
        till = _parse_iso(st.get("disabledTill"))
        if till and till > now and (initial is None or (now - initial) >= 6 * 3600):
            idx_id = int(_num(st.get("indexerId")))
            disabled.append(names_by_id.get(idx_id, f"indexer #{idx_id}"))
    if disabled:
        alerts.append(
            Alert(
                id="media.prowlarr.indexers",
                severity="warning",
                title=f"{len(disabled)} Prowlarr {_plural(len(disabled), 'indexer')} disabled",
                detail=", ".join(sorted(disabled)[:4]),
                url=url,
                category="media",
            )
        )
    errors = [str(h.get("message", "")).strip() for h in health if str(h.get("type", "")).lower() == "error"]
    if errors:
        alerts.append(
            Alert(
                id="media.prowlarr.health",
                severity="warning",
                title="Prowlarr health error",
                detail=errors[0][:100],
                url=url,
                category="media",
            )
        )
    return alerts


def evaluate_arr_health(app_name: str, health: list[dict[str, Any]], url: str = "") -> list[Alert]:
    errors = [
        str(h.get("message", "")).strip()
        for h in health
        if isinstance(h, dict) and str(h.get("type", "")).lower() == "error"
    ]
    if not errors:
        return []
    return [
        Alert(
            id=f"media.{app_name.lower()}",
            severity="warning",
            title=f"{app_name} health error ({len(errors)})",
            detail=errors[0][:100],
            url=url,
            category="media",
        )
    ]


def evaluate_bazarr_health(payload: Any, url: str = "") -> list[Alert]:
    """Bazarr /api/system/health returns {"data": [{"object": ..., "issue": ...}]}."""
    items = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(items, list) or not items:
        return []
    issues = []
    for item in items:
        if isinstance(item, dict):
            obj = str(item.get("object", "")).strip()
            issue = str(item.get("issue", "")).strip()
            issues.append(f"{obj}: {issue}" if obj and issue else (issue or obj))
        else:
            issues.append(str(item))
    issues = [i for i in issues if i]
    if not issues:
        return []
    return [
        Alert(
            id="media.bazarr",
            severity="warning",
            title=f"Bazarr health issue ({len(issues)})",
            detail=issues[0][:100],
            url=url,
            category="media",
        )
    ]


def evaluate_qbittorrent(
    transfer_info: dict[str, Any] | None,
    torrents: list[dict[str, Any]] | None,
    url: str = "",
) -> list[Alert]:
    alerts: list[Alert] = []
    if isinstance(transfer_info, dict):
        conn = str(transfer_info.get("connection_status", ""))
        if conn != "connected":
            alerts.append(
                Alert(
                    id="media.vpn",
                    severity="warning",
                    title=f"qBittorrent VPN status: {conn or 'disconnected'}",
                    detail="check gluetun",
                    url=url,
                    category="media",
                )
            )
    broken = [
        t
        for t in (torrents or [])
        if isinstance(t, dict) and str(t.get("state", "")) in ("error", "missingFiles")
    ]
    if broken:
        names = [str(t.get("name", "?"))[:40] for t in broken]
        alerts.append(
            Alert(
                id="media.qbit.errored",
                severity="warning",
                title=f"{len(broken)} {_plural(len(broken), 'torrent')} errored",
                detail=", ".join(names[:3]),
                url=url,
                category="media",
            )
        )
    return alerts


def evaluate_immich_storage(storage: dict[str, Any] | None, url: str = "") -> list[Alert]:
    if not isinstance(storage, dict):
        return []
    pct = storage.get("diskUsagePercentage")
    if pct is None:
        return []
    used = _num(pct)
    if used < 85.0:
        return []
    return [
        Alert(
            id="immich.storage",
            severity="critical" if used >= 95.0 else "warning",
            title=f"Immich storage {used:.0f}% full",
            detail=f"{storage.get('diskAvailable', '?')} free",
            url=url,
            category="nas",
        )
    ]


def evaluate_pinepods_queue(
    episodes: list[dict[str, Any]],
    min_hours: float,
    url: str = "",
) -> list[Alert]:
    """Summarize queued PinePods episodes when total remaining hours >= min_hours."""
    total_sec = 0.0
    count = 0
    for ep in episodes:
        if not isinstance(ep, dict):
            continue
        if ep.get("completed") or ep.get("Completed"):
            continue
        dur = _num(ep.get("episodeduration") or ep.get("episode_duration") or ep.get("duration"))
        pos = _num(ep.get("listenduration") or ep.get("listen_duration"))
        rem = max(0.0, dur - pos) if dur > 0 else 0.0
        total_sec += rem
        count += 1
    hours = total_sec / 3600.0
    if count == 0 or hours < min_hours:
        return []
    return [
        Alert(
            id="pinepods.queue",
            severity="info",
            title=f"{hours:.1f}h in PinePods queue",
            detail=f"{count} {_plural(count, 'episode')} queued",
            url=url,
            category="podcasts",
            confirm_polls=1,
        )
    ]


def parse_stale_overrides(value: str) -> dict[str, float]:
    """`listenbrainz=3,hevy=12` -> {"listenbrainz": 3.0, "hevy": 12.0} (hours)."""
    out: dict[str, float] = {}
    for part in _csv(value):
        key, sep, raw = part.partition("=")
        if not sep:
            continue
        try:
            out[key.strip().lower()] = float(raw)
        except ValueError:
            continue
    return out


def payload_stale_hours(source: str, overrides: Mapping[str, float] | None = None) -> float:
    if overrides and source in overrides:
        return overrides[source]
    interval = PAYLOAD_SYNC_INTERVAL_HOURS.get(source)
    if interval is None:
        return 24.0
    # Three missed runs, and never less than two hours past one interval.
    return max(3.0 * interval, interval + 2.0)


def evaluate_payload_sync(
    sources: list[dict[str, Any]],
    now: float,
    health_observed_at: str | None = None,
    health_stale_hours: float = 30.0,
    overrides: Mapping[str, float] | None = None,
    url: str = "",
) -> list[Alert]:
    """Flag personal-site sync sources that failed or went stale.

    `sources` are Payload `data_sources` docs: id, label, status
    (pending|running|healthy|error), last_synced_at, last_success_at, last_error.
    """
    problems: list[tuple[str, str]] = []
    for src in sources:
        if not isinstance(src, dict):
            continue
        sid = str(src.get("id", "")).lower()
        if not sid:
            continue
        label = str(src.get("label") or PAYLOAD_SOURCE_LABELS.get(sid, sid))
        status = str(src.get("status") or "")
        success = _parse_iso(src.get("last_success_at"))
        if success is None:
            if status == "error":
                err = str(src.get("last_error") or "error").strip().splitlines()[0][:60]
                problems.append((label, f"never synced: {err}"))
            continue  # pending, never run: not actionable yet
        age_h = max(0.0, (now - success) / 3600.0)
        window = payload_stale_hours(sid, overrides)
        interval = PAYLOAD_SYNC_INTERVAL_HOURS.get(sid, window / 3.0)
        if status == "error" and age_h > max(2.0 * interval, 0.75):
            err = str(src.get("last_error") or "error").strip().splitlines()[0][:60]
            problems.append((label, f"{err} ({_fmt_age_hours(age_h)})"))
        elif age_h > window:
            problems.append((label, f"stale {_fmt_age_hours(age_h)}"))

    alerts: list[Alert] = []
    if problems:
        alerts.append(
            Alert(
                id="site.sync",
                severity="warning",
                title=f"rgo.pt sync: {len(problems)} {_plural(len(problems), 'source')} failing",
                detail=" · ".join(f"{name} {why}" for name, why in problems)[:120],
                url=url,
                category="site",
            )
        )

    if health_stale_hours > 0 and health_observed_at is not None:
        observed = _parse_iso(health_observed_at)
        if observed is not None:
            age_h = (now - observed) / 3600.0
            if age_h > health_stale_hours:
                alerts.append(
                    Alert(
                        id="site.health-connect",
                        severity="warning",
                        title="Health Connect webhook silent",
                        detail=f"last upload {_fmt_age_hours(age_h)} ago · check HC Webhook on the phone",
                        url=url,
                        category="site",
                    )
                )
    return alerts


def evaluate_tailscale_devices(
    devices: list[dict[str, Any]],
    now: float,
    ignore: set[str] | None = None,
    warn_days: float = 14.0,
    crit_days: float = 3.0,
    active_days: float = 30.0,
) -> list[Alert]:
    """Devices with key expiry enabled whose node key expires soon.

    Devices not seen for `active_days` are ignored so long-retired machines
    stay quiet.
    """
    ignore = {i.lower() for i in (ignore or set())}
    soon: list[tuple[float, str]] = []
    for dev in devices:
        if not isinstance(dev, dict) or dev.get("keyExpiryDisabled"):
            continue
        name = str(dev.get("hostname") or str(dev.get("name", "")).split(".")[0] or dev.get("id", "?"))
        if name.lower() in ignore or str(dev.get("name", "")).lower() in ignore:
            continue
        expires = _parse_iso(dev.get("expires"))
        if expires is None or expires <= 0:
            continue  # "0001-01-01T00:00:00Z" means no expiry
        last_seen = _parse_iso(dev.get("lastSeen"))
        if last_seen is not None and (now - last_seen) > active_days * 86400 and not dev.get("connectedToControl"):
            continue
        days = (expires - now) / 86400.0
        if days <= warn_days:
            soon.append((days, name))
    if not soon:
        return []
    soon.sort()
    worst = soon[0][0]
    detail = ", ".join(f"{n} ({'expired' if d < 0 else f'{max(0, int(d))}d'})" for d, n in soon[:4])
    return [
        Alert(
            id="tailscale.keys",
            severity="critical" if worst <= crit_days else "warning",
            title=f"Tailscale key expiry: {len(soon)} {_plural(len(soon), 'device')}",
            detail=detail,
            url="https://login.tailscale.com/admin/machines",
            category="infra",
            confirm_polls=1,
        )
    ]


_GH_DECISIVE = {"success", "failure", "timed_out", "startup_failure"}
_GH_FAILED = {"failure", "timed_out", "startup_failure"}


def evaluate_github_workflows(repo: str, branch: str, runs: list[dict[str, Any]]) -> list[Alert]:
    """Alert when the latest decisive completed run of any workflow on `branch` failed.

    Cancelled/skipped/neutral runs are not decisive and are passed over.
    """
    latest: dict[Any, dict[str, Any]] = {}
    for run in sorted(
        (r for r in runs if isinstance(r, dict)),
        key=lambda r: str(r.get("created_at") or r.get("run_started_at") or ""),
        reverse=True,
    ):
        if run.get("head_branch") not in (None, branch):
            continue
        if run.get("status") not in (None, "completed"):
            continue
        if str(run.get("conclusion")) not in _GH_DECISIVE:
            continue
        key = run.get("workflow_id") or run.get("name")
        latest.setdefault(key, run)
    failed = [r for r in latest.values() if str(r.get("conclusion")) in _GH_FAILED]
    if not failed:
        return []
    failed.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    names = [str(r.get("name") or "workflow") for r in failed]
    return [
        Alert(
            id=f"github.ci.{repo}",
            severity="warning",
            title=f"{repo.split('/')[-1]} CI failing on {branch}",
            detail=", ".join(names[:3]),
            url=str(failed[0].get("html_url") or f"https://github.com/{repo}/actions"),
            category="github",
            confirm_polls=1,
        )
    ]


def evaluate_vikunja_overdue(tasks: list[dict[str, Any]], now: float, url: str = "") -> list[Alert]:
    overdue = []
    for t in tasks:
        if not isinstance(t, dict) or t.get("done"):
            continue
        due = _parse_iso(t.get("due_date"))
        if due and due > 0 and due < now:
            overdue.append(str(t.get("title", "")))
    if not overdue:
        return []
    return [
        Alert(
            id="vikunja.overdue",
            severity="warning",
            title=f"{len(overdue)} overdue high-priority Vikunja {_plural(len(overdue), 'task')}",
            detail=", ".join(overdue[:3])[:90],
            url=url,
            category="tasks",
            confirm_polls=1,
        )
    ]


def probe_public_url(url: str, timeout: float = 8.0) -> list[Alert]:
    alerts: list[Alert] = []
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or url
    port = parsed.port or (443 if parsed.scheme == "https" else 80)

    try:
        req = urllib.request.Request(url, method="GET", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = resp.status
            if code >= 500:
                alerts.append(
                    Alert(
                        id=f"uptime.{host}",
                        severity="critical",
                        title=f"{host} returned HTTP {code}",
                        detail="public probe failed",
                        url=url,
                        category="uptime",
                    )
                )
    except urllib.error.HTTPError as err:
        if err.code >= 500:
            alerts.append(
                Alert(
                    id=f"uptime.{host}",
                    severity="critical",
                    title=f"{host} returned HTTP {err.code}",
                    detail="public probe failed",
                    url=url,
                    category="uptime",
                )
            )
    except Exception as exc:
        alerts.append(
            Alert(
                id=f"uptime.{host}",
                severity="critical",
                title=f"{host} unreachable",
                detail=_err(exc),
                url=url,
                category="uptime",
            )
        )
        return alerts

    if parsed.scheme == "https":
        try:
            ctx = ssl.create_default_context()
            with socket.create_connection((host, port), timeout=timeout) as sock:
                with ctx.wrap_socket(sock, server_hostname=host) as tls:
                    cert = tls.getpeercert()
            not_after = cert.get("notAfter") if cert else None
            if not_after:
                exp = parsedate_to_datetime(str(not_after))
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                days_left = (exp - datetime.now(timezone.utc)).total_seconds() / 86400.0
                if days_left < 14.0:
                    alerts.append(
                        Alert(
                            id=f"tls.{host}",
                            severity="critical" if days_left < 5.0 else "warning",
                            title=f"TLS cert for {host} expires in {max(0, int(days_left))}d",
                            detail="auto-renewal may have failed",
                            url=url,
                            category="uptime",
                        )
                    )
        except Exception:
            pass
    return alerts


# --------------------------------------------------------------------------
# Probes: fetch from one upstream and evaluate. Each returns its own alerts;
# unexpected exceptions are isolated by the collector.

ProbeFn = Callable[[float, dict], list]


def _unreachable(alert_id: str, title: str, exc: BaseException, category: str, severity: str = "warning") -> Alert:
    return Alert(id=alert_id, severity=severity, title=title, detail=_err(exc), category=category)


def build_probes(env: Mapping[str, str], nas_facts_path: Path | None, state: dict) -> list[tuple[str, ProbeFn]]:
    """Return the enabled probes for this environment as (name, fn) pairs."""
    probes: list[tuple[str, ProbeFn]] = []

    # 1. NAS host facts
    if nas_facts_path is not None:

        def nas_facts(now: float, ctx: dict) -> list[Alert]:
            if not nas_facts_path.is_file():
                return [
                    Alert(
                        id="nas.host-facts",
                        severity="warning",
                        title="NAS host-facts missing",
                        detail="check the host_facts.sh cron entry",
                        category="nas",
                        confirm_polls=3,
                    )
                ]
            try:
                data = json.loads(nas_facts_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return [Alert(id="nas.host-facts", severity="warning", title="NAS host-facts unreadable", category="nas")]
            if not isinstance(data, dict):
                return [Alert(id="nas.host-facts", severity="warning", title="NAS host-facts unreadable", category="nas")]
            ctx["nas_facts"] = data
            return evaluate_nas_facts(data, now, env.get("NAS_URL", ""))

        probes.append(("nas-facts", nas_facts))

    # 2. NAS Docker containers via GET-only socket proxy
    docker_url = env.get("DOCKER_PROXY_URL", "").rstrip("/")
    if docker_url:

        def docker(now: float, ctx: dict) -> list[Alert]:
            expected = set(_csv(env.get("EXPECTED_NAS_CONTAINERS", "")))
            try:
                containers = _http_json(f"{docker_url}/containers/json?all=1")
            except Exception as exc:
                return [_unreachable("nas.docker-proxy", "NAS Docker proxy unreachable", exc, "nas")]
            if not isinstance(containers, list):
                return []
            return evaluate_docker_containers(containers, expected, env.get("PORTAINER_URL", ""))

        probes.append(("docker", docker))

    # 3. VPS Glances (CPU, RAM, root disk) — file pulled via host_facts.sh or direct URL
    glances_file = env.get("VPS_GLANCES_FILE", "").strip()
    glances_url = env.get("VPS_GLANCES_URL", "").rstrip("/")
    if glances_file or glances_url:

        def glances(now: float, ctx: dict) -> list[Alert]:
            pub_url = env.get("VPS_GLANCES_PUBLIC_URL", glances_url)
            if glances_file:
                p = Path(glances_file)
                if not p.is_file():
                    return [
                        Alert(
                            id="vps.glances",
                            severity="critical",
                            title="VPS Glances snapshot missing",
                            detail="rgo-nas could not pull Glances over Tailscale",
                            url=pub_url,
                            category="vps",
                        )
                    ]
                try:
                    snap = json.loads(p.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    return [_unreachable("vps.glances", "VPS Glances snapshot unreadable", exc, "vps", "critical")]
                if not isinstance(snap, dict):
                    return []
                alerts = evaluate_vps_glances(snap.get("cpu"), snap.get("mem"), snap.get("fs"), pub_url)
                gen = _parse_iso(snap.get("generatedAt"))
                if gen is not None and now - gen > 20 * 60:
                    alerts.append(
                        Alert(
                            id="vps.glances",
                            severity="critical",
                            title="VPS Glances unreachable over Tailscale",
                            detail=f"last pulled {int((now - gen) // 60)}m ago",
                            url=pub_url,
                            category="vps",
                        )
                    )
                return alerts
            try:
                cpu = _http_json(f"{glances_url}/api/4/cpu")
                mem = _http_json(f"{glances_url}/api/4/mem")
                fs_list = _http_json(f"{glances_url}/api/4/fs")
            except Exception as exc:
                return [
                    _unreachable("vps.glances", "VPS Glances unreachable over Tailscale", exc, "vps", "critical")
                ]
            return evaluate_vps_glances(cpu, mem, fs_list, pub_url)

        probes.append(("vps-glances", glances))

    # 4. VPS facts — file pulled via host_facts.sh or direct URL
    vps_facts_file = env.get("VPS_FACTS_FILE", "").strip()
    vps_facts_url = env.get("VPS_FACTS_URL", "").rstrip("/")
    if vps_facts_file or vps_facts_url:

        def vps_facts(now: float, ctx: dict) -> list[Alert]:
            if vps_facts_file:
                p = Path(vps_facts_file)
                if not p.is_file():
                    return [
                        Alert(
                            id="vps.facts",
                            severity="warning",
                            title="VPS facts snapshot missing",
                            detail="rgo-nas could not pull facts.json over Tailscale",
                            category="vps",
                        )
                    ]
                try:
                    facts = json.loads(p.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    return [_unreachable("vps.facts", "VPS facts snapshot unreadable", exc, "vps")]
            else:
                try:
                    facts = _http_json(f"{vps_facts_url}/facts.json")
                except Exception as exc:
                    return [_unreachable("vps.facts", "VPS facts endpoint unreachable", exc, "vps")]
            if not isinstance(facts, dict):
                return []
            ctx["vps_facts"] = facts
            alerts = evaluate_vps_facts(facts, now)
            # If Payload API isn't polled directly, evaluate siteSync exported from VPS CMS DB.
            if not (env.get("PAYLOAD_URL") and env.get("PAYLOAD_API_KEY")):
                sync = facts.get("siteSync")
                if isinstance(sync, dict) and isinstance(sync.get("sources"), list):
                    overrides = parse_stale_overrides(env.get("PAYLOAD_STALE_HOURS", ""))
                    health_hours = _env_float(env, "PAYLOAD_HEALTH_STALE_HOURS", 30.0)
                    alerts.extend(
                        evaluate_payload_sync(
                            sync["sources"],
                            now,
                            health_observed_at=sync.get("healthLatestAt"),
                            health_stale_hours=health_hours,
                            overrides=overrides,
                            url=env.get("PAYLOAD_PUBLIC_URL", "https://cms.rgo.pt/admin"),
                        )
                    )
            gen = _parse_iso(facts.get("generatedAt"))
            if gen is not None and now - gen > 20 * 60:
                alerts.append(
                    Alert(
                        id="vps.facts.stale",
                        severity="warning",
                        title="VPS facts stale",
                        detail=f"radar-facts.timer last ran {int((now - gen) // 60)}m ago",
                        category="vps",
                    )
                )
            return alerts

        probes.append(("vps-facts", vps_facts))

    # 5. Media stack
    prowlarr_url = env.get("PROWLARR_URL", "").rstrip("/")
    prowlarr_key = env.get("PROWLARR_API_KEY", "")
    if prowlarr_url and prowlarr_key:

        def prowlarr(now: float, ctx: dict) -> list[Alert]:
            hdrs = {"X-Api-Key": prowlarr_key}
            try:
                statuses = _http_json(f"{prowlarr_url}/api/v1/indexerstatus", hdrs)
                indexers = _http_json(f"{prowlarr_url}/api/v1/indexer", hdrs)
                health = _http_json(f"{prowlarr_url}/api/v1/health", hdrs)
            except Exception as exc:
                return [_unreachable("media.prowlarr", "Prowlarr unreachable", exc, "media")]
            return evaluate_prowlarr(
                statuses if isinstance(statuses, list) else [],
                indexers if isinstance(indexers, list) else [],
                health if isinstance(health, list) else [],
                now,
                env.get("PROWLARR_PUBLIC_URL", prowlarr_url),
            )

        probes.append(("prowlarr", prowlarr))

    for app_name, env_prefix, api_ver in (
        ("Sonarr", "SONARR", "v3"),
        ("Radarr", "RADARR", "v3"),
        ("Lidarr", "LIDARR", "v1"),
    ):
        base = env.get(f"{env_prefix}_URL", "").rstrip("/")
        key = env.get(f"{env_prefix}_API_KEY", "")
        if base and key:

            def arr(now: float, ctx: dict, app_name=app_name, env_prefix=env_prefix, api_ver=api_ver, base=base, key=key):
                try:
                    health = _http_json(f"{base}/api/{api_ver}/health", {"X-Api-Key": key})
                except Exception as exc:
                    return [_unreachable(f"media.{app_name.lower()}", f"{app_name} unreachable", exc, "media")]
                if not isinstance(health, list):
                    return []
                return evaluate_arr_health(app_name, health, env.get(f"{env_prefix}_PUBLIC_URL", base))

            probes.append((app_name.lower(), arr))

    bazarr_url = env.get("BAZARR_URL", "").rstrip("/")
    bazarr_key = env.get("BAZARR_API_KEY", "")
    if bazarr_url and bazarr_key:

        def bazarr(now: float, ctx: dict) -> list[Alert]:
            try:
                payload = _http_json(f"{bazarr_url}/api/system/health", {"X-API-KEY": bazarr_key})
            except Exception as exc:
                return [_unreachable("media.bazarr", "Bazarr unreachable", exc, "media")]
            return evaluate_bazarr_health(payload, env.get("BAZARR_PUBLIC_URL", bazarr_url))

        probes.append(("bazarr", bazarr))

    qbit_url = env.get("QBIT_URL", "").rstrip("/")
    if qbit_url:

        def qbit(now: float, ctx: dict) -> list[Alert]:
            public = env.get("QBIT_PUBLIC_URL", qbit_url)
            try:
                cj = http.cookiejar.CookieJar()
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
                q_user = env.get("QBIT_USER", "")
                q_pass = env.get("QBIT_PASS", "")
                if q_user and q_pass:
                    body = urllib.parse.urlencode({"username": q_user, "password": q_pass}).encode()
                    login = urllib.request.Request(
                        f"{qbit_url}/api/v2/auth/login",
                        data=body,
                        headers={"Referer": qbit_url, "User-Agent": USER_AGENT},
                    )
                    with opener.open(login, timeout=8) as resp:
                        resp.read(1024)
                info = _http_json(f"{qbit_url}/api/v2/transfer/info", timeout=8, opener=opener)
                torrents = _http_json(f"{qbit_url}/api/v2/torrents/info?filter=errored", timeout=8, opener=opener)
            except Exception as exc:
                return [_unreachable("media.vpn", "qBittorrent unreachable", exc, "media")]
            return evaluate_qbittorrent(
                info if isinstance(info, dict) else None,
                torrents if isinstance(torrents, list) else [],
                public,
            )

        probes.append(("qbittorrent", qbit))

    # 6. Immich
    immich_url = env.get("IMMICH_URL", "").rstrip("/")
    immich_key = env.get("IMMICH_API_KEY", "")
    if immich_url and immich_key:

        def immich(now: float, ctx: dict) -> list[Alert]:
            public = env.get("IMMICH_PUBLIC_URL", immich_url)
            try:
                ping = _http_json(f"{immich_url}/api/server/ping")
                if not isinstance(ping, dict) or ping.get("res") != "pong":
                    raise ValueError("unexpected ping reply")
                storage = _http_json(f"{immich_url}/api/server/storage", {"x-api-key": immich_key})
            except Exception as exc:
                return [_unreachable("immich.server", "Immich unreachable", exc, "nas")]
            return evaluate_immich_storage(storage if isinstance(storage, dict) else None, public)

        probes.append(("immich", immich))

    # 7. PinePods podcast queue hours (info only; silent on failure)
    pinepods_url = env.get("PINEPODS_URL", "").rstrip("/")
    pinepods_key = env.get("PINEPODS_API_KEY", "")
    if pinepods_url and pinepods_key:

        def pinepods(now: float, ctx: dict) -> list[Alert]:
            uid = env.get("PINEPODS_USER_ID", "1")
            try:
                data = _http_json(
                    f"{pinepods_url}/api/data/get_queued_episodes?user_id={urllib.parse.quote(uid)}",
                    {"Api-Key": pinepods_key},
                )
            except Exception:
                return []
            episodes = data.get("data", data) if isinstance(data, dict) else data
            if not isinstance(episodes, list):
                return []
            return evaluate_pinepods_queue(
                episodes,
                min_hours=_env_float(env, "PINEPODS_MIN_HOURS", 6.0),
                url=env.get("PINEPODS_PUBLIC_URL", pinepods_url),
            )

        probes.append(("pinepods", pinepods))

    # 8. Public HTTPS uptime & TLS expiry, one probe per URL
    for pub in _csv(env.get("PUBLIC_URLS", DEFAULT_PUBLIC_URLS)):

        def public(now: float, ctx: dict, pub=pub) -> list[Alert]:
            return probe_public_url(pub)

        probes.append((f"uptime:{urllib.parse.urlparse(pub).hostname or pub}", public))

    # 9. GitHub: OpenPost issues/PRs, failed default-branch workflows
    gh_token = env.get("GITHUB_TOKEN", "")
    if gh_token:
        gh_hdrs = {
            "Authorization": f"Bearer {gh_token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "Accept": "application/vnd.github+json",
        }
        gh_org = env.get("GITHUB_ORG", "getopenpost")
        gh_user = env.get("GITHUB_USER", "rodrgds")

        def gh_token_alert(exc: BaseException) -> list[Alert]:
            if isinstance(exc, urllib.error.HTTPError) and exc.code == 401:
                return [
                    Alert(
                        id="github.token",
                        severity="warning",
                        title="GitHub token rejected",
                        detail="renew GITHUB_TOKEN in radar.env",
                        url="https://github.com/settings/tokens",
                        category="github",
                    )
                ]
            return []

        def github_issues(now: float, ctx: dict) -> list[Alert]:
            alerts: list[Alert] = []
            try:
                cutoff = datetime.fromtimestamp(now - 48 * 3600, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                q = urllib.parse.quote(
                    f"org:{gh_org} is:issue is:open comments:0 created:<{cutoff} -author:{gh_user}"
                )
                res = _http_json(f"https://api.github.com/search/issues?q={q}&per_page=5", gh_hdrs)
                total = int(_num(res.get("total_count")))
                if total > 0:
                    first = (res.get("items") or [{}])[0]
                    alerts.append(
                        Alert(
                            id="openpost.issues",
                            severity="warning",
                            title=f"{total} unanswered {gh_org} {_plural(total, 'issue')} (>48h)",
                            detail=str(first.get("title", ""))[:80],
                            url=f"https://github.com/issues?q=org%3A{gh_org}+is%3Aissue+is%3Aopen+comments%3A0",
                            category="github",
                            confirm_polls=1,
                        )
                    )
                pq = urllib.parse.quote(f"org:{gh_org} is:pr is:open review-requested:{gh_user}")
                pres = _http_json(f"https://api.github.com/search/issues?q={pq}&per_page=5", gh_hdrs)
                ptotal = int(_num(pres.get("total_count")))
                if ptotal > 0:
                    alerts.append(
                        Alert(
                            id="openpost.prs",
                            severity="info",
                            title=f"{ptotal} {gh_org} {_plural(ptotal, 'PR')} awaiting your review",
                            url="https://github.com/pulls/review-requested",
                            category="github",
                            confirm_polls=1,
                        )
                    )
            except Exception as exc:
                return gh_token_alert(exc)
            return alerts

        probes.append(("github-issues", github_issues))

        branches: dict[str, str] = state.setdefault("github_default_branch", {})
        for spec in _csv(env.get("GITHUB_WORKFLOW_REPOS", "")):
            repo, _, pinned = spec.partition("@")
            repo = repo.strip().strip("/")
            if repo.count("/") != 1:
                continue

            def workflows(now: float, ctx: dict, repo=repo, pinned=pinned.strip()) -> list[Alert]:
                try:
                    branch = pinned or branches.get(repo, "")
                    if not branch:
                        info = _http_json(f"https://api.github.com/repos/{repo}", gh_hdrs)
                        branch = str(info.get("default_branch") or "main")
                        branches[repo] = branch
                    q = urllib.parse.urlencode(
                        {
                            "branch": branch,
                            "status": "completed",
                            "per_page": "30",
                            "exclude_pull_requests": "true",
                        }
                    )
                    res = _http_json(f"https://api.github.com/repos/{repo}/actions/runs?{q}", gh_hdrs)
                except Exception as exc:
                    return gh_token_alert(exc)
                runs = res.get("workflow_runs") if isinstance(res, dict) else None
                return evaluate_github_workflows(repo, branch, runs if isinstance(runs, list) else [])

            probes.append((f"github-ci:{repo}", workflows))

    # 10. Vikunja overdue high-priority tasks (priority >= 3)
    vik_url = env.get("VIKUNJA_URL", "").rstrip("/")
    vik_token = env.get("VIKUNJA_TOKEN", "")
    if vik_url and vik_token:

        def vikunja(now: float, ctx: dict) -> list[Alert]:
            try:
                tasks = _http_json(
                    f"{vik_url}/api/v1/tasks/all?filter=done%20%3D%20false%20%26%26%20priority%20%3E%3D%203",
                    {"Authorization": f"Bearer {vik_token}"},
                )
            except Exception:
                return []
            if not isinstance(tasks, list):
                return []
            return evaluate_vikunja_overdue(tasks, now, env.get("VIKUNJA_PUBLIC_URL", vik_url))

        probes.append(("vikunja", vikunja))

    # 11. Personal site (rgo.pt) Payload sync health
    payload_url = env.get("PAYLOAD_URL", "").rstrip("/")
    payload_key = env.get("PAYLOAD_API_KEY", "")
    if payload_url and payload_key:

        def payload(now: float, ctx: dict) -> list[Alert]:
            hdrs = {"Authorization": f"users API-Key {payload_key}"}
            admin = env.get("PAYLOAD_PUBLIC_URL", payload_url)
            try:
                res = _http_json(f"{payload_url}/api/data_sources?limit=100&depth=0", hdrs)
                docs = res.get("docs") if isinstance(res, dict) else None
                health_at = None
                health_hours = _env_float(env, "PAYLOAD_HEALTH_STALE_HOURS", 30.0)
                if health_hours > 0:
                    hres = _http_json(
                        f"{payload_url}/api/health_days?limit=1&depth=0&sort=-observed_at", hdrs
                    )
                    hdocs = hres.get("docs") if isinstance(hres, dict) else None
                    if isinstance(hdocs, list) and hdocs and isinstance(hdocs[0], dict):
                        health_at = hdocs[0].get("observed_at")
            except Exception as exc:
                if isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 403):
                    return [
                        Alert(
                            id="site.payload",
                            severity="warning",
                            title="Payload rejected Radar's API key",
                            detail=_err(exc),
                            url=f"{admin}/admin",
                            category="site",
                        )
                    ]
                return [
                    Alert(
                        id="site.payload",
                        severity="warning",
                        title="Payload CMS unreachable",
                        detail=_err(exc),
                        category="site",
                        confirm_polls=3,
                    )
                ]
            return evaluate_payload_sync(
                docs if isinstance(docs, list) else [],
                now,
                health_observed_at=health_at,
                health_stale_hours=health_hours,
                overrides=parse_stale_overrides(env.get("PAYLOAD_STALE_HOURS", "")),
                url=f"{admin}/admin/collections/data_sources",
            )

        probes.append(("payload", payload))

    # 12. Tailscale device key expiry
    ts_key = env.get("TAILSCALE_API_KEY", "")
    if ts_key:
        tailnet = env.get("TAILSCALE_TAILNET", "-") or "-"

        def tailscale(now: float, ctx: dict) -> list[Alert]:
            try:
                res = _http_json(
                    f"https://api.tailscale.com/api/v2/tailnet/{urllib.parse.quote(tailnet)}/devices",
                    {"Authorization": f"Bearer {ts_key}"},
                )
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    return [
                        Alert(
                            id="tailscale.api",
                            severity="warning",
                            title="Tailscale API key rejected",
                            detail="API keys expire; renew TAILSCALE_API_KEY",
                            url="https://login.tailscale.com/admin/settings/keys",
                            category="infra",
                        )
                    ]
                return []
            except Exception:
                return []
            devices = res.get("devices") if isinstance(res, dict) else None
            return evaluate_tailscale_devices(
                devices if isinstance(devices, list) else [],
                now,
                ignore=set(_csv(env.get("TAILSCALE_IGNORE_DEVICES", ""))),
            )

        probes.append(("tailscale", tailscale))

    return probes


# --------------------------------------------------------------------------
# Collector


class RadarCollector:
    def __init__(
        self,
        nas_facts_path: Path | None,
        env: Mapping[str, str] | None = None,
        probes: list[tuple[str, ProbeFn]] | None = None,
        max_workers: int = 6,
        probe_timeout: float = 60.0,
        poll_seconds: int = 300,
    ) -> None:
        self.nas_facts_path = nas_facts_path
        self.env = env if env is not None else os.environ
        self.tracker = HysteresisTracker()
        self.max_workers = max(1, max_workers)
        self.probe_timeout = probe_timeout
        self.poll_seconds = poll_seconds
        self.started_at = time.time()
        self._state: dict = {}
        self._probes = probes
        self._last_raw: dict[str, list[Alert]] = {}
        self._lock = threading.Lock()
        self._poll_lock = threading.Lock()
        self._last_poll: float | None = None
        self._snapshot: dict[str, Any] = {
            "version": 1,
            "generatedAt": datetime.now(timezone.utc).isoformat(),
            "items": [],
        }

    def probes(self) -> list[tuple[str, ProbeFn]]:
        if self._probes is not None:
            return self._probes
        return build_probes(self.env, self.nas_facts_path, self._state)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._snapshot)

    def health(self, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        with self._lock:
            last = self._last_poll
        ready = last is not None
        if ready:
            ok = (now - last) <= 3 * max(30, self.poll_seconds) + 120
        else:
            ok = (now - self.started_at) <= 600
        return {
            "ok": ok,
            "ready": ready,
            "lastPoll": datetime.fromtimestamp(last, tz=timezone.utc).isoformat() if last else None,
        }

    def _run_probes(self, now: float, ctx: dict) -> list[Alert]:
        probes = self.probes()
        raw: list[Alert] = []
        if not probes:
            return raw
        pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=min(self.max_workers, len(probes)), thread_name_prefix="radar-probe"
        )
        try:
            futures = {pool.submit(fn, now, ctx): name for name, fn in probes}
            done, pending = concurrent.futures.wait(futures, timeout=self.probe_timeout)
            for fut in done:
                name = futures[fut]
                try:
                    alerts = list(fut.result() or [])
                except Exception as exc:
                    print(f"radar probe {name} failed: {exc!r}", file=sys.stderr, flush=True)
                    raw.extend(self._last_raw.get(name, []))
                    raw.append(
                        Alert(
                            id=f"radar.probe.{name}",
                            severity="warning",
                            title=f"Radar probe {name} failing",
                            detail=_err(exc),
                            category="radar",
                            confirm_polls=3,
                        )
                    )
                    continue
                self._last_raw[name] = alerts
                raw.extend(alerts)
            for fut in pending:
                name = futures[fut]
                fut.cancel()
                print(f"radar probe {name} timed out", file=sys.stderr, flush=True)
                # Keep its last verdict so a slow upstream does not reset hysteresis.
                raw.extend(self._last_raw.get(name, []))
                raw.append(
                    Alert(
                        id=f"radar.probe.{name}",
                        severity="warning",
                        title=f"Radar probe {name} timing out",
                        detail=f"no answer within {self.probe_timeout:.0f}s",
                        category="radar",
                        confirm_polls=3,
                    )
                )
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return raw

    def poll_once(self) -> dict[str, Any]:
        with self._poll_lock:
            now = time.time()
            now_iso = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
            ctx: dict[str, Any] = {}
            raw = self._run_probes(now, ctx)

            # Cross-checks that need more than one upstream.
            cross = evaluate_site_content(ctx.get("nas_facts"), ctx.get("vps_facts"), now)
            if cross and not any(a.id == "vault.receiver" for a in raw):
                raw.extend(cross)

            confirmed = self.tracker.apply(raw, now_iso)
            order = {"critical": 0, "warning": 1, "info": 2}
            confirmed.sort(key=lambda a: (order.get(a.severity, 3), a.since, a.id))
            snap = {
                "version": 1,
                "generatedAt": now_iso,
                "items": [a.to_dict() for a in confirmed],
            }
            with self._lock:
                self._snapshot = snap
                self._last_poll = now
            return snap


def make_handler(collector: RadarCollector, token: str):
    class Handler(http.server.BaseHTTPRequestHandler):
        timeout = 15  # drop idle or slow clients
        server_version = "radar"
        sys_version = ""

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            if path == "/healthz":
                h = collector.health()
                self._send_json(200 if h["ok"] else 503, h)
                return
            if path not in ("/", "/radar.json"):
                self._send_json(404, {"error": "not found"})
                return
            auth = self.headers.get("Authorization", "")
            expected = f"Bearer {token}"
            if not token or not hmac.compare_digest(auth.encode("utf-8"), expected.encode("utf-8")):
                self._send_json(401, {"error": "unauthorized"})
                return
            self._send_json(200, collector.snapshot())

        def log_message(self, format: str, *args: Any) -> None:
            return

    return Handler


def start_poller(collector: RadarCollector, poll_seconds: int, stop: threading.Event | None = None) -> threading.Thread:
    """Poll now in the background, again after a minute (to confirm 2-poll
    alerts quickly after a restart), then every `poll_seconds`."""
    stop = stop or threading.Event()

    def loop() -> None:
        delay_after_first = min(60, max(30, poll_seconds))
        first = True
        while not stop.is_set():
            try:
                collector.poll_once()
            except Exception as exc:
                print(f"radar poll error: {exc!r}", file=sys.stderr, flush=True)
            wait = delay_after_first if first else max(30, poll_seconds)
            first = False
            if stop.wait(wait):
                return

    t = threading.Thread(target=loop, name="radar-poller", daemon=True)
    t.start()
    return t


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Radar JSON feed server for Paper Planner")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3008)
    parser.add_argument("--token-file", type=Path, default=None)
    parser.add_argument("--nas-facts", type=Path, default=None)
    parser.add_argument("--poll-seconds", type=int, default=300)
    parser.add_argument("--max-workers", type=int, default=6)
    parser.add_argument("--probe-timeout", type=float, default=60.0)
    args = parser.parse_args(argv)

    token = ""
    if args.token_file and args.token_file.is_file():
        token = args.token_file.read_text(encoding="utf-8").strip()
    if len(token) < 16:
        print("radar: refusing to start without a bearer token of 16+ characters (--token-file)", file=sys.stderr)
        return 2

    collector = RadarCollector(
        args.nas_facts,
        max_workers=args.max_workers,
        probe_timeout=args.probe_timeout,
        poll_seconds=args.poll_seconds,
    )
    httpd = http.server.ThreadingHTTPServer((args.host, args.port), make_handler(collector, token))
    httpd.daemon_threads = True
    start_poller(collector, args.poll_seconds)
    print(f"radar listening on {args.host}:{args.port}", flush=True)
    httpd.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
