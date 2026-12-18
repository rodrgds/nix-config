#!/usr/bin/env python3
"""Collect actionable rgo-vps health facts into one JSON file for Radar.

Run as root by radar-facts.service every five minutes. Python stdlib only.
Every collector is bounded by a timeout and reports failure as null plus an
entry in collectorErrors, so "unknown" is never mistaken for "healthy".

Nothing secret or private is exported: no journal message text, no receipt
checksums, no restore-drill row counts, no Tailscale peers or addresses. Only
unit names, container names, dataset names, public domain names, process
names and timestamps/counts leave the host.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

SCHEMA_VERSION = 2
# Matches nas-backup/freshness.py MAX_AGE.
RECEIPT_MAX_AGE_HOURS = 36.0
# Weekly drill (Sun 04:00) plus a day of slack.
DRILL_MAX_AGE_HOURS = 8 * 24.0
# personal-site-content.timer runs every 30 min and the receiver waits 5 min
# for a transfer to settle; a mismatch older than this is stuck, not in flight.
SITE_PENDING_MAX_MINUTES = 45.0
# Systemd automatic restarts of a container unit worth a look.
CONTAINER_RESTART_THRESHOLD = 3
TAILSCALE_KEY_WARN_DAYS = 14.0
JOURNAL_WINDOW = "24 hours ago"
JOURNAL_MAX_LINES = "5000"
MAX_RECEIPT_BYTES = 4096
MAX_DRILL_BYTES = 64 * 1024
MAX_MANIFEST_BYTES = 4 * 1024 * 1024

# Podman health-check transient units are named <64-hex container id>-<rand>.
# Their failures duplicate the container's own health, which is reported.
HEALTHCHECK_UNIT = re.compile(r"^[0-9a-f]{64}-.*\.(service|timer)$")
RECEIPT_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
DEPLOY_UNIT = re.compile(r"^deploy-([A-Za-z0-9._-]+)\.service$")
KERNEL_OOM = re.compile(r"Killed process \d+ \(([^)]{1,64})\)")
OOMD_KILL = re.compile(r"^Killed (\S+) due to")
DEPLOY_ROLLBACK_OK = re.compile(
    r"rollback completed|^ROLLBACK_OK\b|previous tags were restored", re.IGNORECASE
)
DEPLOY_ROLLBACK_FATAL = re.compile(r"^FATAL:")
UNIT_FAILED = re.compile(r"Failed with result '([a-z-]+)'")
SAFE_NAME = re.compile(r"^[A-Za-z0-9@._:+-]{1,128}$")
SAFE_DOMAIN = re.compile(r"^[A-Za-z0-9*.-]{1,253}$")


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(stamp: Any) -> float | None:
    """Parse an RFC3339 UTC timestamp (Z or offset, optional fraction)."""
    if not isinstance(stamp, str) or not stamp:
        return None
    text = stamp.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Go emits nanoseconds; fromisoformat accepts at most microseconds.
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _hours(now: float, ts: float) -> float:
    return round((now - ts) / 3600.0, 2)


def _safe(value: Any, pattern: re.Pattern[str] = SAFE_NAME) -> str | None:
    text = str(value or "")
    return text if pattern.match(text) else None


class Runner:
    """Subprocess wrapper; tests replace it with a fake."""

    def __call__(self, cmd: list[str], timeout: float = 4.0) -> tuple[int, str]:
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout,
                check=False,
                stdin=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            return 127, ""
        except (OSError, subprocess.TimeoutExpired):
            return 124, ""
        return proc.returncode, proc.stdout


class CollectorError(Exception):
    pass


# ---------------------------------------------------------------- systemd


def failed_units(run: Runner) -> list[dict[str, str]]:
    rc, out = run(["systemctl", "list-units", "--failed", "--all", "--output=json", "--no-pager"])
    if rc != 0:
        raise CollectorError("systemctl list-units failed")
    try:
        rows = json.loads(out or "[]")
    except json.JSONDecodeError as error:
        raise CollectorError("systemctl JSON unparsable") from error
    if not isinstance(rows, list):
        raise CollectorError("systemctl JSON not a list")
    result = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        unit = str(row.get("unit", ""))
        if not unit or HEALTHCHECK_UNIT.match(unit):
            continue
        result.append(
            {
                "unit": unit,
                "sub": str(row.get("sub", "")),
                "description": str(row.get("description", ""))[:120],
            }
        )
    return result


SHOW_PROPERTIES = [
    "Id",
    "LoadState",
    "ActiveState",
    "SubState",
    "Result",
    "NRestarts",
    "ExecMainExitTimestamp",
]


def unit_states(run: Runner, units: list[str]) -> dict[str, dict[str, Any]]:
    """`systemctl show` for several units in one call (blank-line separated)."""
    if not units:
        return {}
    rc, out = run(
        [
            "systemctl",
            "show",
            "--timestamp=unix",
            "--property=" + ",".join(SHOW_PROPERTIES),
            "--",
            *units,
        ]
    )
    if rc != 0 and not out.strip():
        raise CollectorError("systemctl show failed")
    states: dict[str, dict[str, Any]] = {}
    for block in out.strip().split("\n\n"):
        fields: dict[str, str] = {}
        for line in block.splitlines():
            key, sep, value = line.partition("=")
            if sep:
                fields[key] = value
        unit = fields.get("Id")
        if not unit:
            continue
        try:
            restarts = int(fields.get("NRestarts", "0") or 0)
        except ValueError:
            restarts = 0
        exit_ts: float | None = None
        raw_exit = fields.get("ExecMainExitTimestamp", "")
        if raw_exit.startswith("@"):
            try:
                exit_ts = float(raw_exit[1:]) or None
            except ValueError:
                exit_ts = None
        states[unit] = {
            "load": fields.get("LoadState", ""),
            "active": fields.get("ActiveState", ""),
            "sub": fields.get("SubState", ""),
            "result": fields.get("Result", ""),
            "restarts": restarts,
            "lastExit": exit_ts,
        }
    return states


# ----------------------------------------------------------------- podman


def _podman_health(status: str) -> str:
    lowered = status.lower()
    for health in ("unhealthy", "healthy", "starting"):
        if f"({health})" in lowered:
            return health
    return ""


def containers(
    run: Runner,
    expected: list[str],
    units: dict[str, dict[str, Any]],
    now: float,
) -> list[dict[str, Any]]:
    """State of every expected container, plus any other unhealthy one.

    oci-containers runs rootful Podman with --rm, so a restart is a new
    container: restart loops show up in the podman-<name>.service NRestarts,
    not in Podman's own counter.
    """
    rc, out = run(["podman", "ps", "--all", "--format", "json"], timeout=6.0)
    if rc != 0:
        raise CollectorError("podman ps failed")
    try:
        rows = json.loads(out or "[]")
    except json.JSONDecodeError as error:
        raise CollectorError("podman JSON unparsable") from error
    if not isinstance(rows, list):
        raise CollectorError("podman JSON not a list")
    seen: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        names = row.get("Names") or []
        name = names[0] if isinstance(names, list) and names else ""
        name = _safe(name)
        if not name:
            continue
        status = str(row.get("Status", ""))
        started = row.get("StartedAt")
        exit_code = row.get("ExitCode")
        seen[name] = {
            "state": str(row.get("State", "")).lower(),
            "health": _podman_health(status),
            "exitCode": exit_code if isinstance(exit_code, int) else None,
            "upMinutes": (
                round((now - started) / 60.0, 1)
                if isinstance(started, (int, float)) and 0 < started <= now
                else None
            ),
        }

    result: list[dict[str, Any]] = []
    for name in expected:
        info = seen.get(name)
        unit = units.get(f"podman-{name}.service", {})
        restarts = int(unit.get("restarts", 0) or 0)
        problem = None
        if info is None:
            problem = "missing"
        elif info["state"] != "running":
            problem = "restarting" if info["state"] == "restarting" else "not-running"
        elif info["health"] == "unhealthy":
            problem = "unhealthy"
        elif restarts >= CONTAINER_RESTART_THRESHOLD:
            problem = "restart-loop"
        info = info or {"state": "absent", "health": "", "exitCode": None, "upMinutes": None}
        result.append(
            {
                "name": name,
                "expected": True,
                **info,
                "unitActive": unit.get("active") or None,
                "unitRestarts": restarts,
                "problem": problem,
            }
        )
    for name, info in sorted(seen.items()):
        if name in expected:
            continue
        # Ad-hoc and disposable containers (restore drills, deploy candidates)
        # are only interesting if they run and report unhealthy.
        if info["state"] == "running" and info["health"] == "unhealthy":
            result.append(
                {
                    "name": name,
                    "expected": False,
                    **info,
                    "unitActive": None,
                    "unitRestarts": 0,
                    "problem": "unhealthy",
                }
            )
    return result


# ---------------------------------------------------------------- backups


def backup_receipts(receipts_dir: Path, expected: list[str], now: float) -> list[dict[str, Any]]:
    """One entry per expected `dataset:kind`, so a missing receipt is visible.

    Receipts are written by nas-backup/freshness.py as
    <dir>/<dataset>.json = {verifiedAt, checksum, label, bytes, kind}.
    """
    result = []
    for entry in expected:
        dataset, _, kind = entry.partition(":")
        item: dict[str, Any] = {
            "name": dataset,
            "kind": kind or None,
            "verifiedAt": None,
            "ageHours": None,
            "problem": None,
        }
        path = receipts_dir / f"{dataset}.json"
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as handle:
                raw = handle.read(MAX_RECEIPT_BYTES + 1)
        except FileNotFoundError:
            item["problem"] = "missing"
            result.append(item)
            continue
        except OSError:
            item["problem"] = "unreadable"
            result.append(item)
            continue
        try:
            if len(raw) > MAX_RECEIPT_BYTES:
                raise ValueError
            receipt = json.loads(raw)
            stamp = receipt.get("verifiedAt") if isinstance(receipt, dict) else None
            if not isinstance(stamp, str) or not RECEIPT_STAMP.match(stamp):
                raise ValueError
            verified = _parse_utc(stamp)
            if verified is None:
                raise ValueError
        except (ValueError, UnicodeError, RecursionError):
            item["problem"] = "invalid"
            result.append(item)
            continue
        if kind and receipt.get("kind") != kind:
            item["problem"] = "invalid"
        age = _hours(now, verified)
        item["verifiedAt"] = stamp
        item["ageHours"] = age
        if item["problem"] is None:
            if age < -0.1:
                item["problem"] = "future"
            elif age > RECEIPT_MAX_AGE_HOURS:
                item["problem"] = "stale"
        result.append(item)
    return result


def restore_drill(
    path: Path, unit: dict[str, Any] | None, now: float
) -> dict[str, Any]:
    """OpenPost restore drill (nas-backup/restore_check.py, weekly Sun 04:00).

    The evidence file is only (re)written on a pass, with
    {"status": "passed", "checked_at": "...Z", "backup": ..., ...}. A failed
    run leaves the previous pass in place and fails the unit, so both the
    evidence age and the unit result are checked.
    """
    item: dict[str, Any] = {
        "ok": False,
        "status": None,
        "checkedAt": None,
        "ageHours": None,
        "unitResult": (unit or {}).get("result") or None,
        "problem": None,
    }
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_DRILL_BYTES + 1)
    except FileNotFoundError:
        item["problem"] = "missing"
        return item
    except OSError:
        item["problem"] = "unreadable"
        return item
    try:
        if len(raw) > MAX_DRILL_BYTES:
            raise ValueError
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
    except (ValueError, UnicodeError, RecursionError):
        item["problem"] = "invalid"
        return item
    status = str(data.get("status", "")).lower()[:32]
    checked = _parse_utc(data.get("checked_at"))
    item["status"] = status or None
    if checked is not None:
        item["checkedAt"] = _iso(checked)
        item["ageHours"] = _hours(now, checked)
    unit_failed = item["unitResult"] not in (None, "success")
    if status != "passed":
        item["problem"] = "failed"
    elif unit_failed:
        item["problem"] = "last-run-failed"
    elif checked is None:
        item["problem"] = "invalid"
    elif item["ageHours"] > DRILL_MAX_AGE_HOURS:
        item["problem"] = "overdue"
    item["ok"] = item["problem"] is None
    return item


def restore_checks(units: dict[str, dict[str, Any]], names: list[str]) -> list[dict[str, Any]]:
    """Restore checks without evidence files: judged by last unit result."""
    result = []
    for name in names:
        unit = units.get(name)
        if not unit or unit.get("load") == "not-found":
            result.append({"unit": name, "result": None, "lastRunAt": None, "problem": "not-found"})
            continue
        res = unit.get("result") or None
        result.append(
            {
                "unit": name,
                "result": res,
                "lastRunAt": _iso(unit.get("lastExit")),
                "problem": None if res in (None, "success") else "failed",
            }
        )
    return result


# -------------------------------------------------------- vault publishing


def _read_small(path: Path, limit: int) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            return handle.read(limit + 1)
    except OSError:
        return None


def site_publish(root: Path, unit: dict[str, Any] | None, now: float) -> dict[str, Any]:
    """Vault publishing receiver state (vault-publish/receiver.py).

    The NAS rsyncs into <root>/incoming and renames manifest.json last; the
    receiver swaps <root>/current when the tree validates. A manifest in
    incoming that differs from current/manifest.json for longer than a timer
    period is a rejected or stuck snapshot. The age of `current` alone is not
    a problem: an unchanged vault publishes nothing new.
    """
    item: dict[str, Any] = {
        "currentSwappedAt": None,
        "pending": False,
        "pendingMinutes": None,
        "unitResult": (unit or {}).get("result") or None,
        "problem": None,
    }
    try:
        item["currentSwappedAt"] = _iso((root / "current").lstat().st_mtime)
    except OSError:
        item["problem"] = "no-current"
    incoming = root / "incoming" / "manifest.json"
    raw_in = _read_small(incoming, MAX_MANIFEST_BYTES)
    if raw_in is not None:
        raw_cur = _read_small(root / "current" / "manifest.json", MAX_MANIFEST_BYTES)
        if raw_in != raw_cur:
            item["pending"] = True
            try:
                minutes = round((now - incoming.lstat().st_mtime) / 60.0, 1)
            except OSError:
                minutes = None
            item["pendingMinutes"] = minutes
            if minutes is not None and minutes > SITE_PENDING_MAX_MINUTES and item["problem"] is None:
                item["problem"] = "stuck"
    if item["problem"] is None and item["unitResult"] not in (None, "success"):
        # Exit 3 = live but site refresh failed; exit 1 = rejected snapshot.
        item["problem"] = "receiver-failed"
    return item


# ----------------------------------------------------------------- journal


def journal(run: Runner, selectors: list[str], glob: bool = False) -> list[dict[str, Any]]:
    rc, out = run(
        [
            "journalctl",
            "--since",
            JOURNAL_WINDOW,
            "--no-pager",
            "--quiet",
            "--lines",
            JOURNAL_MAX_LINES,
            "--output=json",
            "--output-fields=MESSAGE,_SYSTEMD_UNIT,UNIT",
            *selectors,
        ],
        timeout=6.0,
    )
    # Without --grep, journalctl exits 0 when nothing matches; filtering is
    # done here so no PCRE2 support or regex dialect is needed.
    # A --unit glob that matches no unit in the journal at all may exit
    # non-zero with no output; that means "no deploys", not a broken journal.
    if rc != 0 and not (glob and rc == 1 and not out.strip()):
        raise CollectorError("journalctl failed")
    entries = []
    for line in out.splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        message = entry.get("MESSAGE")
        if isinstance(message, list):  # non-UTF-8 messages are byte arrays
            try:
                message = bytes(message).decode("utf-8", "replace")
            except (TypeError, ValueError):
                message = ""
        entry["MESSAGE"] = message if isinstance(message, str) else ""
        entries.append(entry)
    return entries


def kernel_ooms(entries: list[dict[str, Any]]) -> dict[str, Any]:
    victims: list[str] = []
    count = 0
    for entry in entries:
        match = KERNEL_OOM.search(entry["MESSAGE"])
        if match:
            count += 1
            name = _safe(match.group(1))
            if name and name not in victims:
                victims.append(name)
    return {"count": count, "victims": victims[:8]}


def oomd_kills(entries: list[dict[str, Any]]) -> dict[str, Any]:
    victims: list[str] = []
    count = 0
    for entry in entries:
        match = OOMD_KILL.search(entry["MESSAGE"])
        if match:
            count += 1
            name = _safe(match.group(1).rstrip("/").rsplit("/", 1)[-1])
            if name and name not in victims:
                victims.append(name)
    return {"count": count, "victims": victims[:8]}


def _deploy_route(unit: str, routes: list[str]) -> str | None:
    match = DEPLOY_UNIT.match(unit)
    if not match:
        return None
    rest = match.group(1)
    # Route names and delivery IDs may both contain hyphens: match the
    # longest configured route name followed by "-<delivery id>".
    for route in sorted(routes, key=len, reverse=True):
        if rest.startswith(route + "-") and len(rest) > len(route) + 1:
            return route
    return "unknown"


def deploys(entries: list[dict[str, Any]], routes: list[str] | None = None) -> dict[str, Any]:
    """Webhook deploys run as transient deploy-<route>-<delivery>.service units
    started with `systemd-run --collect`, so a failed one is garbage-collected
    and never shows in failedUnits; the journal is the only record.

    Script output carries _SYSTEMD_UNIT=deploy-...; systemd's own
    "Failed with result" line carries UNIT=deploy-... (from PID 1).
    """
    routes = routes or []
    failed: set[str] = set()
    rollbacks: set[str] = set()
    fatal: set[str] = set()
    unit_routes: dict[str, str] = {}
    for entry in entries:
        message = entry["MESSAGE"]
        pid1_unit = str(entry.get("UNIT") or "")
        own_unit = str(entry.get("_SYSTEMD_UNIT") or "")
        if DEPLOY_UNIT.match(pid1_unit) and UNIT_FAILED.search(message):
            unit_routes[pid1_unit] = _deploy_route(pid1_unit, routes) or "unknown"
            failed.add(pid1_unit)
            continue
        if not DEPLOY_UNIT.match(own_unit):
            continue
        if DEPLOY_ROLLBACK_FATAL.search(message):
            fatal.add(own_unit)
        elif DEPLOY_ROLLBACK_OK.search(message):
            rollbacks.add(own_unit)
        else:
            continue
        unit_routes[own_unit] = _deploy_route(own_unit, routes) or "unknown"
    return {
        "failed": len(failed),
        "rollbacks": len(rollbacks),
        "rollbackFailures": len(fatal),
        "routes": sorted({unit_routes[u] for u in failed | rollbacks | fatal}),
    }


def caddy_tls_errors(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Caddy logs JSON to stderr; certificate obtain/renew errors carry
    logger tls.obtain / tls.renew / tls.issuance.* and level error."""
    count = 0
    domains: list[str] = []
    for entry in entries:
        message = entry["MESSAGE"]
        if '"tls.' not in message:
            continue
        try:
            data = json.loads(message)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        if data.get("level") not in ("error", "fatal", "panic"):
            continue
        if not str(data.get("logger", "")).startswith("tls."):
            continue
        count += 1
        domain = _safe(data.get("identifier"), SAFE_DOMAIN)
        if domain and domain not in domains:
            domains.append(domain)
    return {"count": count, "domains": domains[:8]}


# --------------------------------------------------------------- tailscale


def tailscale(run: Runner, now: float) -> dict[str, Any] | None:
    rc, out = run(["tailscale", "status", "--json", "--peers=false"])
    if rc == 127:
        return None
    if rc != 0:
        raise CollectorError("tailscale status failed")
    try:
        data = json.loads(out)
    except json.JSONDecodeError as error:
        raise CollectorError("tailscale JSON unparsable") from error
    if not isinstance(data, dict):
        raise CollectorError("tailscale JSON not an object")
    state = _safe(data.get("BackendState")) or None
    me = data.get("Self") if isinstance(data.get("Self"), dict) else {}
    expiry = _parse_utc(me.get("KeyExpiry"))
    # Zero time (0001-01-01) or absent means key expiry is disabled.
    days = round((expiry - now) / 86400.0, 1) if expiry and expiry > 0 else None
    problem = None
    if state != "Running":
        problem = "not-running"
    elif days is not None and days < TAILSCALE_KEY_WARN_DAYS:
        problem = "key-expiring"
    return {
        "backendState": state,
        "keyExpiryDisabled": days is None,
        "keyExpiryDays": days,
        "problem": problem,
    }


# ----------------------------------------------------------------- collect


def site_sync(db_path: Path, expected_sources: list[str]) -> dict[str, Any]:
    """Read personal-site sync timestamps and latest Health Connect timestamp read-only."""
    if not db_path.is_file():
        raise CollectorError("personal CMS database missing")
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            rows = con.execute(
                "SELECT id, label, status, last_synced_at, last_success_at FROM data_sources ORDER BY id"
            ).fetchall()
            health_row = con.execute("SELECT max(observed_at) FROM health_days").fetchone()
        finally:
            con.close()
    except sqlite3.Error as error:
        raise CollectorError("personal CMS query failed") from error

    allowed = set(expected_sources)
    sources = []
    for row in rows:
        sid = _safe(row[0])
        if not sid:
            continue
        if allowed and sid not in allowed:
            continue
        status = _safe(row[2]) or "unknown"
        sources.append(
            {
                "id": sid,
                "label": str(row[1] or sid)[:64],
                "status": status,
                "last_synced_at": str(row[3]) if row[3] else None,
                "last_success_at": str(row[4]) if row[4] else None,
            }
        )
    latest_health = str(health_row[0]) if health_row and health_row[0] else None
    return {"sources": sources, "healthLatestAt": latest_health}


def collect(config: dict[str, Any], run: Runner | None = None, now: float | None = None) -> dict[str, Any]:
    run = run or Runner()
    now = time.time() if now is None else now
    errors: list[str] = []

    expected_containers = [c for c in config.get("expectedContainers", []) if _safe(c)]
    restore_units = [u for u in config.get("restoreCheckUnits", []) if _safe(u)]
    drill_unit = config.get("restoreDrillUnit") or "openpost-restore-drill.service"
    site_unit = config.get("siteContentUnit") or "personal-site-content.service"
    receipts_dir = Path(config.get("receiptsDir", "/var/lib/nas-backup/receipts"))
    drill_file = config.get("restoreDrillFile")
    site_root = config.get("siteContentRoot")
    cms_db = config.get("personalCmsDb")
    sync_sources = list(config.get("personalSyncSources") or [])

    def guard(name: str, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except CollectorError as error:
            errors.append(f"{name}: {error}")
        except Exception:  # noqa: BLE001 - one broken collector must not hide the rest
            errors.append(f"{name}: unexpected error")
        return None

    show_units = [f"podman-{c}.service" for c in expected_containers] + restore_units
    if drill_file:
        show_units.append(drill_unit)
    if site_root:
        show_units.append(site_unit)

    # Independent subprocesses run concurrently to stay well under 5 s.
    with ThreadPoolExecutor(max_workers=8) as pool:
        f_failed = pool.submit(guard, "failedUnits", lambda: failed_units(run))
        f_units = pool.submit(guard, "unitStates", lambda: unit_states(run, show_units))
        f_kernel = pool.submit(guard, "journal.kernel", lambda: journal(run, ["_TRANSPORT=kernel"]))
        f_oomd = pool.submit(guard, "journal.oomd", lambda: journal(run, ["--unit=systemd-oomd.service"]))
        f_deploy = pool.submit(guard, "journal.deploy", lambda: journal(run, ["--unit=deploy-*.service"], glob=True))
        f_caddy = pool.submit(guard, "journal.caddy", lambda: journal(run, ["--unit=caddy.service"]))
        f_ts = pool.submit(guard, "tailscale", lambda: tailscale(run, now))
        units = f_units.result()
        units_known = units is not None
        units = units or {}
        f_pods = pool.submit(guard, "containers", lambda: containers(run, expected_containers, units, now))

        kernel = f_kernel.result()
        oomd = f_oomd.result()
        deploy = f_deploy.result()
        caddy = f_caddy.result()
        payload: dict[str, Any] = {
            "schemaVersion": SCHEMA_VERSION,
            "generatedAt": _iso(now),
            "collectorErrors": errors,
            "failedUnits": f_failed.result(),
            "containers": f_pods.result(),
            "backupReceipts": guard(
                "backupReceipts",
                lambda: backup_receipts(receipts_dir, config.get("expectedDatasets", []), now),
            ),
            "restoreDrill": (
                guard(
                    "restoreDrill",
                    lambda: restore_drill(Path(drill_file), units.get(drill_unit), now),
                )
                if drill_file
                else None
            ),
            "restoreChecks": restore_checks(units, restore_units) if units_known else None,
            "sitePublish": (
                guard("sitePublish", lambda: site_publish(Path(site_root), units.get(site_unit), now))
                if site_root
                else None
            ),
            "siteSync": (
                guard("siteSync", lambda: site_sync(Path(cms_db), sync_sources))
                if cms_db
                else None
            ),
            "oom": {
                "kernel": kernel_ooms(kernel) if kernel is not None else None,
                "oomd": oomd_kills(oomd) if oomd is not None else None,
            },
            "deploys": deploys(deploy, config.get("deployRoutes", [])) if deploy is not None else None,
            "caddyTlsErrors": caddy_tls_errors(caddy) if caddy is not None else None,
            "tailscale": f_ts.result(),
        }
    # Flat counters kept for the first server.py consumer.
    payload["oomKills24h"] = (payload["oom"]["kernel"] or {}).get("count", 0)
    payload["oomdKills24h"] = (payload["oom"]["oomd"] or {}).get("count", 0)
    payload["deployRollbacks24h"] = (payload["deploys"] or {}).get("rollbacks", 0) + (
        payload["deploys"] or {}
    ).get("rollbackFailures", 0)
    payload["collectorErrors"] = sorted(errors)
    return payload


def write_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Write rgo-vps Radar facts JSON")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args(argv)
    config = json.loads(args.config.read_text(encoding="utf-8"))
    write_atomic(args.out, collect(config))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
