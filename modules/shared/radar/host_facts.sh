#!/bin/sh
# Snapshot rgo-nas host facts for the Radar container.
#
# Runs on rgo-nas from /etc/crontab every 5 minutes as root and writes a small
# world-readable JSON file the non-root radar container reads:
#
#   */5 * * * * root /volume1/docker/radar/host_facts.sh >/dev/null 2>&1
#
# Targets DSM's /usr/bin/python3 (3.8), standard library only. Every section is
# isolated: a failing section is listed in "errors" instead of losing the file.
# The overrides below exist for tests; cron runs with none of them set.
set -eu

OUT="${HOST_FACTS_OUT:-/volume1/docker/radar/state/host-facts.json}"
PYTHON="${HOST_FACTS_PYTHON:-/usr/bin/python3}"
TMP="${OUT}.tmp"
mkdir -p "$(dirname "$OUT")"

"$PYTHON" -I - "$TMP" <<'PY'
import glob
import json
import os
import re
import select
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone

out_path = sys.argv[1]
now = time.time()
env = os.environ.get

VOLUME = env("HOST_FACTS_VOLUME", "/volume1")
ROOTFS = env("HOST_FACTS_ROOTFS", "/")
PROC = env("HOST_FACTS_PROC", "/proc")
DOCKER = os.path.join(VOLUME, "docker")
MIRROR = os.path.join(DOCKER, "vault-mirror")
AGENT_VAULT = os.path.join(DOCKER, "vault-agent", "vault")
MIRROR_VAULT = os.path.join(MIRROR, "vault")
PUBLISHER = os.path.join(MIRROR, "publisher")
BACKUPS = os.path.join(MIRROR, "backups")
HERMES = os.path.join(DOCKER, "hermes")
TAILSCALE = env("HOST_FACTS_TAILSCALE", "/var/packages/Tailscale/target/bin/tailscale")
VPS_IP = env("HOST_FACTS_VPS_IP", "100.69.139.47")
STATE_DIR = os.path.dirname(out_path)

errors = []
payload = {"generatedAt": datetime.fromtimestamp(now, tz=timezone.utc).isoformat()}


def section(name):
    def wrap(fn):
        try:
            fn()
        except Exception as exc:  # keep the rest of the facts
            errors.append("%s: %s" % (name, str(exc)[:80] or type(exc).__name__))
        return fn
    return wrap


def run(cmd, timeout=20):
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True, timeout=timeout, check=False)
        return p.returncode, p.stdout
    except Exception:
        return 127, ""


def usage(path):
    st = os.statvfs(path)
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    used_pct = round((1.0 - (float(free) / total)) * 100.0, 1) if total > 0 else 0.0
    return {"usedPct": used_pct, "freeBytes": free, "totalBytes": total}


def age_min(path):
    return round(max(0.0, (now - os.path.getmtime(path)) / 60.0), 1)


def newest_mtime(root):
    """Newest mtime of visible regular files below root (hidden entries skipped,
    as mirror_from_agent.sh excludes them)."""
    newest = None
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in filenames:
            if name.startswith("."):
                continue
            try:
                m = os.lstat(os.path.join(dirpath, name)).st_mtime
            except OSError:
                continue
            if newest is None or m > newest:
                newest = m
    return newest


def last_line(path, max_bytes=4096):
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - max_bytes))
        tail = f.read().decode("utf-8", "replace")
    lines = [l.strip() for l in tail.splitlines() if l.strip()]
    return lines[-1] if lines else ""


@section("volume1")
def _volume():
    vol = usage(VOLUME)
    vol["degraded"] = False
    vol["smartErrors"] = []
    payload["volume1"] = vol
    try:
        with open(os.path.join(PROC, "mdstat"), "r") as f:
            md = f.read()
        # DSM's md0 (system) and md1 (swap) are fixed 4-bay RAID1 arrays that
        # always show [U___] for empty drive bays on a 1-disk DS420+. Flag any
        # failed member "(F)" on any array, or missing slots on data arrays.
        cur = None
        for line in md.splitlines():
            m = re.match(r"^(md\d+)\s*:", line)
            if m:
                cur = m.group(1)
                if "(F)" in line:
                    vol["degraded"] = True
            elif cur and cur not in ("md0", "md1") and re.search(r"\[[U_]*_[U_]*\]", line):
                vol["degraded"] = True
    except OSError:
        pass


@section("rootfs")
def _rootfs():
    # DSM's system partition is small (md0); when it fills, DSM updates,
    # Container Manager and package installs break quietly.
    payload["rootfs"] = usage(ROOTFS)


@section("load")
def _load():
    with open(os.path.join(PROC, "loadavg"), "r") as f:
        payload["load15"] = float(f.read().split()[2])
    payload["cores"] = os.cpu_count() or 2


@section("memory")
def _memory():
    mem = {}
    with open(os.path.join(PROC, "meminfo"), "r") as f:
        for line in f:
            if ":" in line:
                k, v = line.split(":", 1)
                mem[k.strip()] = int(v.strip().split()[0]) * 1024
    total = mem.get("MemTotal", 0)
    avail = mem.get("MemAvailable", 0)
    payload["memAvailPct"] = round((float(avail) / total) * 100.0, 1) if total else 100.0
    payload["swapUsedBytes"] = max(0, mem.get("SwapTotal", 0) - mem.get("SwapFree", 0))


ATTR_IDS = {
    "5": "reallocated", "Reallocated_Sector_Ct": "reallocated",
    "197": "pending", "Current_Pending_Sector": "pending",
    "198": "offlineUncorrectable", "Offline_Uncorrectable": "offlineUncorrectable",
    "194": "temperatureC", "Temperature_Celsius": "temperatureC",
    "190": "airflowC", "Airflow_Temperature_Cel": "airflowC",
}


def parse_smart(text):
    """Health verdict and the sector/temperature attributes from smartctl -H -A."""
    out = {}
    m = re.search(r"overall-health self-assessment test result:\s*(\w+)", text)
    if m:
        out["health"] = m.group(1).upper()
    m = re.search(r"SMART Health Status:\s*(\S+)", text)  # SAS
    if m and "health" not in out:
        out["health"] = "PASSED" if m.group(1).upper() == "OK" else "FAILED"
    for line in text.splitlines():
        cols = line.split()
        if len(cols) >= 10 and cols[0].isdigit():
            key = ATTR_IDS.get(cols[0]) or ATTR_IDS.get(cols[1])
            if key:
                raw = re.match(r"\d+", cols[9])
                if raw:
                    out[key] = int(raw.group(0))
    m = re.search(r"Current Drive Temperature:\s*(\d+)", text) or re.search(r"^Temperature:\s*(\d+)", text, re.M)
    if m and "temperatureC" not in out:
        out["temperatureC"] = int(m.group(1))
    if "temperatureC" not in out and "airflowC" in out:
        out["temperatureC"] = out["airflowC"]
    out.pop("airflowC", None)
    return out


@section("smart")
def _smart():
    smartctl = env("HOST_FACTS_SMARTCTL") or shutil.which("smartctl") or next(
        (p for p in ("/usr/bin/smartctl", "/usr/sbin/smartctl", "/bin/smartctl") if os.path.exists(p)), None)
    devices = sorted(glob.glob(env("HOST_FACTS_DISK_GLOB", "/dev/sata[0-9]")))
    if not devices:
        devices = sorted(glob.glob("/dev/sd[a-z]"))
    disks = []
    if smartctl:
        for dev in devices:
            # -n standby: never spin a sleeping disk up just to read it.
            rc, out = run([smartctl, "-n", "standby", "-H", "-A", dev])
            if "STANDBY" in out.upper() and "overall-health" not in out:
                disks.append({"device": os.path.basename(dev), "standby": True})
                continue
            info = parse_smart(out)
            if "health" not in info and not any(k in info for k in ("reallocated", "temperatureC")):
                rc, out = run([smartctl, "-n", "standby", "-d", "sat", "-H", "-A", dev])
                info = parse_smart(out)
            if 0 < rc < 127 and rc & 8 and info and info.get("health") != "FAILED":
                info["health"] = "FAILED"  # smartctl exit bit 3: disk failing
            if info:
                info["device"] = os.path.basename(dev)
                disks.append(info)
    payload["disks"] = disks
    payload["smartAvailable"] = bool(disks)
    vol = payload.get("volume1")
    if isinstance(vol, dict):
        vol["smartErrors"] = [d["device"] for d in disks if d.get("health") == "FAILED"]


@section("couchdb-dump")
def _dump():
    info = {"ageHours": None, "sizeBytes": 0}
    dumps = glob.glob(os.path.join(BACKUPS, "secondbrain-*.json.gz"))
    if dumps:
        latest = max(dumps, key=os.path.getmtime)
        st = os.stat(latest)
        info = {"ageHours": round(max(0.0, (now - st.st_mtime) / 3600.0), 2), "sizeBytes": st.st_size}
    payload["couchdbDump"] = info


@section("vault-mirror")
def _mirror():
    # mirror_from_agent.sh is silent on success (rsync -a), so its log only
    # changes on refusal. Freshness is the newest file in each copy: rsync -a
    # keeps source mtimes, so a working mirror has the same newest mtime.
    info = {"lagMin": None, "refusal": None}
    src = newest_mtime(AGENT_VAULT) if os.path.isdir(AGENT_VAULT) else None
    dst = newest_mtime(MIRROR_VAULT) if os.path.isdir(MIRROR_VAULT) else None
    if src is not None and dst is not None and src > dst and now - src > 120:
        info["lagMin"] = round((src - dst) / 60.0, 1)
    elif src is not None and dst is not None:
        info["lagMin"] = 0.0
    log = os.path.join(PUBLISHER, "mirror.log")
    if os.path.isfile(log) and age_min(log) <= 10:
        line = last_line(log)
        if "not copying" in line or ("rsync" in line.lower() and "error" in line.lower()):
            info["refusal"] = line[:200]
    payload["vaultMirror"] = info


BLOCKING = ("incomplete mirror", "failed:", "Traceback", "is corrupt", "no published notes")


@section("vault-publish")
def _publish():
    # publisher.py writes manifest.json when an export changed and
    # pushed-manifest.json only after rsync succeeded.
    info = {"pending": False, "pushedAgeMin": None, "manifestAgeMin": None, "blocked": None}
    built = os.path.join(PUBLISHER, "manifest.json")
    pushed = os.path.join(PUBLISHER, "pushed-manifest.json")
    if os.path.isfile(pushed):
        info["pushedAgeMin"] = age_min(pushed)
    if os.path.isfile(built):
        info["manifestAgeMin"] = age_min(built)
        with open(built, "rb") as a:
            built_bytes = a.read()
        pushed_bytes = b""
        if os.path.isfile(pushed):
            with open(pushed, "rb") as b:
                pushed_bytes = b.read()
        info["pending"] = built_bytes != pushed_bytes
    log = os.path.join(PUBLISHER, "publisher.log")
    if os.path.isfile(log) and age_min(log) <= 10:
        line = last_line(log)
        if any(marker in line for marker in BLOCKING):
            info["blocked"] = line[:200]
    payload["vaultPublish"] = info


@section("hermes")
def _hermes():
    payload["hermesDbBytes"] = None
    for candidate in ("data/state.db", "home/.hermes/state.db", "state.db"):
        path = os.path.join(HERMES, candidate)
        if os.path.isfile(path):
            payload["hermesDbBytes"] = os.path.getsize(path)
            break


def _ts_http_json(host, port, path, timeout=8.0):
    """Fetch JSON over Synology's userspace Tailscale via `tailscale nc`."""
    proc = subprocess.Popen(
        [TAILSCALE, "nc", host, str(port)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        req = (
            "GET %s HTTP/1.0\r\nHost: %s\r\nConnection: close\r\n\r\n" % (path, host)
        ).encode("ascii")
        proc.stdin.write(req)
        proc.stdin.flush()
        chunks = []
        deadline = time.time() + timeout
        fd = proc.stdout.fileno()
        while True:
            rem = deadline - time.time()
            if rem <= 0:
                raise TimeoutError("tailscale nc timed out")
            ready, _, _ = select.select([fd], [], [], min(rem, 1.0))
            if not ready:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        raw = b"".join(chunks)
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass
    sep = raw.find(b"\r\n\r\n")
    if sep < 0:
        raise ValueError("invalid HTTP response")
    head = raw[:sep].decode("latin-1", "replace").splitlines()
    if not head or " 200 " not in head[0]:
        raise ValueError("HTTP error: %s" % (head[0] if head else "empty"))
    return json.loads(raw[sep + 4 :].decode("utf-8"))


def _write_json_atomic(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


@section("vps-pull")
def _vps_pull():
    if not VPS_IP or not os.path.isfile(TAILSCALE):
        return
    facts = _ts_http_json(VPS_IP, 9109, "/facts.json")
    _write_json_atomic(os.path.join(STATE_DIR, "vps-facts.json"), facts)
    glances = {
        "generatedAt": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
        "cpu": _ts_http_json(VPS_IP, 61208, "/api/4/cpu"),
        "mem": _ts_http_json(VPS_IP, 61208, "/api/4/mem"),
        "fs": _ts_http_json(VPS_IP, 61208, "/api/4/fs"),
    }
    _write_json_atomic(os.path.join(STATE_DIR, "vps-glances.json"), glances)


payload["errors"] = errors
with open(out_path, "w") as f:
    json.dump(payload, f, indent=2)
    f.write("\n")
os.chmod(out_path, 0o644)
PY

mv -f "$TMP" "$OUT"
