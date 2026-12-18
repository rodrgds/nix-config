# Radar ("Worry About" feed for Obsidian Paper Planner)

Radar collects health and priority signals from `rgo-nas`, `rgo-vps`, the
media stack, Immich, PinePods, Vikunja, GitHub, Tailscale, the rgo.pt Payload
sync and public HTTPS endpoints. It serves them as one JSON feed for Paper
Planner's **Day** view.

Rule one: it reports exceptions only. When everything is healthy, `items` is
empty except for low-key `info` items (the PinePods queue, PRs awaiting your
review).

## Architecture

- **VPS (`default.nix`, `vps_facts.py`)**: every 5 minutes,
  `radar-facts.timer` writes failed systemd units, Podman health, `nas-backup`
  receipt freshness, the OpenPost restore drill, OOM and rollback counts and
  the live site-content age to `/run/radar-facts/facts.json`. The file is
  served read-only on `100.69.139.47:9109`, reachable over Tailscale only,
  like Glances on `:61208`.
- **NAS (`/volume1/docker/radar`)**:
  - `host_facts.sh` runs as root from `/etc/crontab` every 5 minutes and writes
    `state/host-facts.json`. It uses DSM's Python 3.8 and the standard
    library. Each section is isolated: a failing section is listed in
    `errors` and the rest of the file is still written.
  - `docker-proxy` (`tecnativa/docker-socket-proxy`) exposes Docker
    **GET-only** (`POST=0`, `CONTAINERS=1`) on an internal bridge network.
  - `radar` (`server.py`, Python 3.13 standard library only) runs non-root
    with a read-only rootfs and no capabilities. It serves `/radar.json`
    (Bearer token) and `/healthz` on `127.0.0.1:3008` for the `home-nas`
    Cloudflare tunnel (`radar.rgo.pt`).

### Polling

- The HTTP server starts at once and the first poll runs in the background.
  A second poll follows a minute later, so alerts that need two polls show up
  quickly after a restart. After that it polls every `--poll-seconds` (300).
- Probes run concurrently (`--max-workers 6`). Each probe is isolated:
  - A probe that raises keeps its last verdict and, after 3 polls, adds
    `radar.probe.<name>`.
  - A probe that misses `--probe-timeout` (60 s) also keeps its last verdict,
    so a slow upstream does not reset hysteresis, and adds
    `radar.probe.<name>` after 3 polls.
- Hysteresis: an alert shows only after `confirm_polls` consecutive polls
  (default 2) and clears on the first clean poll. `since` is when the streak
  started. Items are sorted critical, then warning, then info.
- `/healthz` (no auth) returns `{"ok", "ready", "lastPoll"}`. It returns 503
  when the last poll is older than 3 intervals plus 2 minutes, or when no poll
  has finished within 10 minutes of start. The Compose healthcheck calls it
  with `python3 -c`, since the image has no curl.
- `/radar.json` needs `Authorization: Bearer <token>`, compared in constant
  time, and is sent with `Cache-Control: no-store`. The server refuses to
  start without a token of at least 16 characters.

## Signals

| ID | Severity | Condition | Source |
| --- | --- | --- | --- |
| `nas.disk.health` | critical (1 poll) | RAID degraded, SMART `FAILED`, or any `Reallocated_Sector_Ct`, `Current_Pending_Sector` or `Offline_Uncorrectable` above 0 | host facts |
| `nas.disk.temperature` | warning at ≥ 52 °C, critical at ≥ 58 °C | hottest disk | host facts |
| `nas.smart.unavailable` | warning (3 polls) | no smartctl output for any disk | host facts |
| `nas.volume` | warning at ≥ 85 %, critical at ≥ 92 % | `/volume1` usage | host facts |
| `nas.rootfs` | warning at ≥ 80 %, critical at ≥ 90 % | DSM system partition `/` (a full rootfs breaks DSM updates and Docker) | host facts |
| `nas.cpu` | warning (6 polls) | 15-minute load per core > 2 | host facts |
| `nas.memory` / `nas.swap` | warning | < 10 % RAM available (3 polls) / swap > 2 GB | host facts |
| `vault.couchdb-dump` | warning | newest `secondbrain-*.json.gz` older than 36 h, empty, or missing | host facts |
| `vault.mirror` | warning | `vault-mirror/vault` more than 15 min behind `vault-agent/vault`, or `mirror.log` shows a recent refusal | host facts |
| `vault.publish` | warning (3 polls) | the last line of `publisher.log` (written in the last 10 min) shows a blocked run, or a new export has been built but not pushed for > 15 min | host facts |
| `vault.receiver` | warning | VPS `vaultPublish.ok` is false, or the live site snapshot is > 30 min older than the NAS's last push | VPS + host facts |
| `hermes.db` | warning | `hermes/data/state.db` > 2 GB | host facts |
| `nas.host-facts` | warning | facts missing or unreadable, or the cron is > 20 min stale | host facts |
| `nas.host-facts.partial` | warning (3 polls) | a host-facts section failed | host facts |
| `nas.containers.unhealthy` / `.down` | warning | unhealthy or restarting containers; names in `EXPECTED_NAS_CONTAINERS` not running | Docker proxy |
| `vps.disk` | warning at ≥ 85 %, critical at ≥ 93 % | VPS `/` | Glances |
| `vps.cpu` / `vps.memory` | warning (3 polls) | CPU ≥ 85 % / memory ≥ 90 % | Glances |
| `vps.glances` | critical | Glances unreachable over Tailscale | Glances |
| `vps.units` | critical | failed systemd units | VPS facts |
| `vps.containers` | warning | unhealthy or restarting Podman containers | VPS facts |
| `backup.freshness` | critical | receipt older than 36 h, or anything in `missingBackups` | VPS facts |
| `backup.restore` | critical if failed, warning if > 8 days old | OpenPost restore drill | VPS facts |
| `vps.oom` / `vps.deploy` / `vps.acme` | warning (1 poll) | OOM kills / deploy rollbacks / `acmeErrors24h` in the last 24 h | VPS facts |
| `vps.tailscale` | critical | VPS `tailscale.backendState` is not `Running` | VPS facts |
| `vps.tailscale.key` | warning at ≤ 14 days, critical at ≤ 3 days | VPS `tailscale.keyExpiryDays` | VPS facts |
| `vps.facts` / `vps.facts.stale` | warning | endpoint unreachable / `generatedAt` > 20 min old | VPS facts |
| `media.prowlarr.indexers` | warning | indexer disabled after failing for ≥ 6 h | Prowlarr |
| `media.prowlarr.health`, `media.sonarr`, `media.radarr`, `media.lidarr` | warning | `type: error` health checks, or unreachable | *arr |
| `media.bazarr` | warning | `/api/system/health` lists any issue, or unreachable | Bazarr |
| `media.vpn` | warning | qBittorrent `connection_status` is not `connected` (gluetun), or unreachable | qBittorrent |
| `media.qbit.errored` | warning | torrents in `error` or `missingFiles` state | qBittorrent |
| `immich.server` / `immich.storage` | warning; storage critical at ≥ 95 % | ping fails / storage ≥ 85 % | Immich |
| `pinepods.queue` | info | queued listening time ≥ `PINEPODS_MIN_HOURS` | PinePods |
| `uptime.<host>` / `tls.<host>` | critical; TLS warning at < 14 days, critical at < 5 days | 5xx or unreachable; certificate expiry | public URLs |
| `openpost.issues` | warning | `GITHUB_ORG` issues open > 48 h with no comment, not yours | GitHub |
| `openpost.prs` | info | PRs requesting your review | GitHub |
| `github.ci.<owner/repo>` | warning | for any workflow, the latest decisive run (success, failure, timed out or startup failure) on the default branch failed. Cancelled and skipped runs are ignored | GitHub |
| `github.token` | warning | GitHub answers 401 | GitHub |
| `vikunja.overdue` | warning | undone tasks with priority ≥ 3 past their due date | Vikunja |
| `site.sync` | warning | a `data_sources` row's last success is older than its window, or its status is `error` and it last succeeded more than 2 intervals ago | Payload |
| `site.health-connect` | warning | newest `health_days.observed_at` older than `PAYLOAD_HEALTH_STALE_HOURS` (30) | Payload |
| `site.payload` | warning | Payload unreachable (3 polls) or the API key is rejected | Payload |
| `tailscale.keys` | warning at ≤ 14 days, critical at ≤ 3 days | devices with key expiry enabled. Devices offline for 30+ days are ignored | Tailscale API |
| `tailscale.api` | warning | the Tailscale API key is rejected (API keys expire) | Tailscale API |
| `radar.probe.<name>` | warning (3 polls) | a probe raised or timed out | Radar |

### Personal site sync windows

`data_sources` rows (`id`, `label`, `status` pending/running/healthy/error,
`last_synced_at`, `last_success_at`, `last_error`) are written by the site's
`src/lib/personal-data/sync.ts`. Their intervals come from the
`personal-data-sync-*` timers in `modules/hosting/sites/personal.nix`. A
source is stale after `max(3 × interval, interval + 2 h)`:

| Source | Timer | Stale after |
| --- | --- | --- |
| ListenBrainz | 15 min | 2.25 h |
| Bluesky | 1 h | 3 h |
| WeTrakr | 2 h | 6 h |
| Hevy | 4 h | 12 h |
| GitHub, LeetCode, Weather | 6 h | 18 h |
| any other | | 24 h |

To override a window, set `PAYLOAD_STALE_HOURS=listenbrainz=3,hevy=24`.
Sources that are `pending` and have never succeeded stay quiet.

Health Connect uploads go to `health_days` through the webhook, not through
`data_sources`. Radar reads the newest `observed_at`.

### Host-facts file

`state/host-facts.json` contains:

- `generatedAt`
- `volume1` {`usedPct`, `freeBytes`, `totalBytes`, `degraded`, `smartErrors`}
- `rootfs` {`usedPct`, `freeBytes`, `totalBytes`}
- `disks[]` {`device`, `health`, `reallocated`, `pending`,
  `offlineUncorrectable`, `temperatureC` | `standby`}
- `smartAvailable`, `load15`, `cores`, `memAvailPct`, `swapUsedBytes`
- `couchdbDump` {`ageHours`, `sizeBytes`}
- `vaultMirror` {`lagMin`, `refusal`}
- `vaultPublish` {`pending`, `pushedAgeMin`, `manifestAgeMin`, `blocked`}
- `hermesDbBytes`
- `errors[]`

It reads these paths on `rgo-nas`:

| Path | Signal |
| --- | --- |
| `/volume1`, `/` | volume and DSM rootfs usage |
| `/dev/sata[0-9]` (falls back to `/dev/sd[a-z]`) | `smartctl -n standby -H -A`, retried with `-d sat`. A disk in standby is never woken |
| `/volume1/docker/vault-mirror/backups/secondbrain-*.json.gz` | CouchDB dump (`backup_couchdb.py`, daily 03:40) |
| `/volume1/docker/vault-agent/vault` vs `/volume1/docker/vault-mirror/vault` | mirror lag. `rsync -a` keeps mtimes, so the newest visible file should match |
| `/volume1/docker/vault-mirror/publisher/mirror.log` | mirror refusals. `mirror_from_agent.sh` writes only on refusal, so the log's age is not a freshness signal |
| `/volume1/docker/vault-mirror/publisher/{manifest.json,pushed-manifest.json,publisher.log}` | publish built but not pushed; blocked runs (`incomplete mirror`, `failed:`) |
| `/volume1/docker/hermes/data/state.db` | Hermes database size |

## Environment (`secrets/radar.env`)

Leave out any service you don't want. Its probe is then disabled.

| Variable | Purpose |
| --- | --- |
| `NAS_URL`, `PORTAINER_URL` | links on NAS alerts |
| `EXPECTED_NAS_CONTAINERS` | comma-separated container names that must be running |
| `VPS_GLANCES_URL`, `VPS_FACTS_URL` | `http://100.69.139.47:61208`, `http://100.69.139.47:9109` |
| `PROWLARR_URL`/`_API_KEY`, `SONARR_…`, `RADARR_…`, `LIDARR_…`, `BAZARR_URL`/`_API_KEY` | media health. An optional `*_PUBLIC_URL` sets the link |
| `QBIT_URL`, `QBIT_USER`, `QBIT_PASS` | qBittorrent Web API (the login is optional when the NAS subnet is whitelisted) |
| `IMMICH_URL`, `IMMICH_API_KEY` | Immich ping and storage (the key needs `server.storage`) |
| `PINEPODS_URL`, `PINEPODS_API_KEY`, `PINEPODS_USER_ID`, `PINEPODS_MIN_HOURS` | podcast queue info |
| `PUBLIC_URLS` | uptime and TLS targets. Defaults to rgo.pt, app.openpo.st, unprompted.to, openfloat.rocks, mind.rgo.pt and vault.rgo.pt |
| `GITHUB_TOKEN`, `GITHUB_ORG` (`getopenpost`), `GITHUB_USER` (`rodrgds`) | issues and PRs. A fine-grained read-only token with Issues, Pull requests and Actions read |
| `GITHUB_WORKFLOW_REPOS` | e.g. `getopenpost/openpost,rodrgds/personal-website,rodrgds/montra,rodrgds/unprompted`. `repo@branch` pins a branch; otherwise the repo's default branch is used |
| `VIKUNJA_URL`, `VIKUNJA_TOKEN` | overdue priority ≥ 3 tasks |
| `PAYLOAD_URL`, `PAYLOAD_API_KEY` | `https://cms.rgo.pt` and a Payload `users` API key (`Authorization: users API-Key …`). Any signed-in user can read `data_sources`, but both roles can also write synced data, so use a dedicated user and keep the key secret |
| `PAYLOAD_PUBLIC_URL`, `PAYLOAD_STALE_HOURS`, `PAYLOAD_HEALTH_STALE_HOURS` | admin link, per-source windows, Health Connect window (0 turns it off) |
| `TAILSCALE_API_KEY`, `TAILSCALE_TAILNET` (`-`), `TAILSCALE_IGNORE_DEVICES` | device key expiry |

`cms.rgo.pt` answers tailnet peers only. `compose.yaml` therefore pins it to
rgo-vps's Tailscale address (`extra_hosts`), so requests go over Tailscale
and TLS still verifies against the real name.

## Install on `rgo-vps`

The facts exporter is enabled in `hosts/rgo-vps/default.nix`
(`vps.radarFacts`). Deploy with `rebuild vps`, then verify from `rgo-nas`:

```bash
curl -fsS http://100.69.139.47:9109/facts.json | head
```

## Install on `rgo-nas`

1. Copy the NAS files to `/volume1/docker/radar` and compare their SHA-256
   sums with the reviewed commit:

   ```bash
   ssh rgo-nas 'mkdir -p /volume1/docker/radar/secrets /volume1/docker/radar/state'
   scp modules/shared/radar/{compose.yaml,server.py,host_facts.sh} rgo-nas:/volume1/docker/radar/
   ssh rgo-nas 'chmod 0755 /volume1/docker/radar/host_facts.sh; sha256sum /volume1/docker/radar/*.{py,sh,yaml}'
   ```

2. Create `.env` (non-root UID/GID), `secrets/token` and `secrets/radar.env`.
   Give the secrets mode `0600`, owned by `RADAR_UID:RADAR_GID`:

   ```bash
   # /volume1/docker/radar/.env
   RADAR_UID=1026
   RADAR_GID=100

   # /volume1/docker/radar/secrets/token (random 32-byte hex token)
   openssl rand -hex 32 > /volume1/docker/radar/secrets/token
   ```

   Then fill `secrets/radar.env` from the table above.

3. Add the cron job to `/etc/crontab`, keeping every existing entry, then
   restart cron (`systemctl restart crond`):

   ```cron
   */5 * * * * root /volume1/docker/radar/host_facts.sh >/dev/null 2>&1
   ```

   Seed the facts and check them before starting the stack:

   ```bash
   sudo /volume1/docker/radar/host_facts.sh
   python3 -m json.tool /volume1/docker/radar/state/host-facts.json
   ```

   `errors` should be empty. `disks` should list `sata1` with a `health`
   value. If `smartAvailable` is false, find DSM's smartctl (`which
   smartctl`) and check `smartctl -H -A /dev/sata1` by hand.

4. Start the stack:

   ```bash
   cd /volume1/docker/radar && sudo docker compose up -d
   ```

5. In the `home-nas` Cloudflare tunnel, route `radar.rgo.pt` to
   `http://127.0.0.1:3008`. Then paste `https://radar.rgo.pt/radar.json` and
   the bearer token into Obsidian **Settings → Paper Planner → Radar**.

## Verify

```bash
# On rgo-nas
sudo docker compose -f /volume1/docker/radar/compose.yaml ps        # radar: healthy
curl -fsS http://127.0.0.1:3008/healthz                              # {"ok": true, "ready": true, ...}
curl -fsS -H "Authorization: Bearer $(sudo cat /volume1/docker/radar/secrets/token)" \
  http://127.0.0.1:3008/radar.json
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3008/radar.json   # 401
sudo docker compose -f /volume1/docker/radar/compose.yaml logs --tail 50 radar  # probe failures and timeouts
```

On a healthy system, `items` should be empty or contain only `info` items.
Anything else is either a real problem or a probe to fix. Do not widen
thresholds to silence a real signal.

## Testing

```bash
python3 -m unittest modules/shared/radar/test_server.py
sh -n modules/shared/radar/host_facts.sh
```

The tests cover:

- every evaluator
- probe wiring against a local fake upstream (Payload slugs and API-key
  header, Bazarr, VPS facts)
- concurrency, failure and timeout isolation
- the non-blocking server with `/healthz` and Bearer auth
- a fixture run of `host_facts.sh` with fake `/proc`, smartctl and vault trees
