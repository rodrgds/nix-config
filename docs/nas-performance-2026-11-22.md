# NAS performance pass, 2026-11-22

`rgo-nas` is a DS420+ (Celeron J4025, 2 cores, 10 GB RAM) with one HDD and no
SSD. DSM 7.3. These changes were made live over SSH; DSM is outside the Nix
configuration, so this file is the record.

## Findings

- Memory pressure: 3.4 GB in zram swap, `kswapd0` near 26% CPU.
- All host traffic went through a hand-built Surfshark OpenVPN unit
  (`surfshark-rocco.service`, TCP 1443 to Frankfurt, AES-256-CBC). To the
  OpenAI Codex endpoint: TLS 210 ms vs 80 ms direct, first byte 340 ms vs
  160 ms, 950 KB upload 0.84 to 1.1 s vs 0.23 s. IPv6 bypassed the tunnel.
- SQLite files on btrfs fragment badly under in-place writes. The 37 MB
  9Router DB took 133 s to defragment. Hermes `state.db` (1.7 GB) took 11
  minutes to copy, and a trigram search took 6.1 s.
- Tailscale 1.58.2 ran in userspace networking mode.
- Jellyfin's Gelato plugin could not reach `cotonet-bridge` (about 600 failed
  fetches a day) because the container was not on the `gelato` network.

## Changes

| Change | Where | Undo |
| --- | --- | --- |
| Stopped Virtual Machine Manager (VM disk kept), Active Insight, Web Station, Apache 2.4, MariaDB 10 | Package Center | Start the package |
| VPN only for qBittorrent: `gluetun` (Surfshark OpenVPN UDP, Portugal) with qBittorrent in its network namespace; web UI still on `:8080` | `/volume1/docker/media-apps/compose.yaml`, credentials in root-only `gluetun.env` | Restore `compose.yaml.pre-gluetun-20261122`, `systemctl enable --now surfshark-rocco` |
| Host-wide tunnel stopped and disabled; host egress is direct | `surfshark-rocco.service` (files kept in `/usr/local/etc/surfshark-rocco`) | as above |
| Tailscale 1.104.7 in kernel TUN mode | `tailscale-tun.service` runs `tailscale configure-host` at boot | Disable the unit and restart the package |
| Weekly idle-priority defrag of app databases (Sun 05:30) | `/usr/local/bin/nas-db-defrag`, `nas-db-defrag.{service,timer}` | Disable the timer |
| Jellyfin attached to the `gelato` network | live container (the compose file in `jellyfin-gelato` is stale) | `docker network disconnect gelato jellyfin` |
| Hermes `state.db`: tool outputs over 8 KB and older than 60 days trimmed to 4 KB with a pointer, old encrypted Codex reasoning cleared, FTS optimized, file rewritten contiguously | `/volume1/docker/hermes/data` | Full pre-trim copy: `data/archive/state-full-20261122.db` |

Calendar depends on Contacts and PHP 8.2, so those stay running. Synology
Drive and Photos stay running for family use.

## Results

- Load average fell from 10 to 15 to about 3. `kswapd0` went from about 26% CPU to idle.
- 9Router egress to OpenAI: TLS 210 to 80 ms, first byte 340 to 160 ms, a
  950 KB request body 1 s to 0.23 s.
- Hermes `state.db` (1.74 to 1.45 GB, measured with a cold cache): trigram search 6.1 to 2.3 s,
  FTS search 0.72 to 0.07 s, loading a session 1.15 to 0.20 s.
- `data/state.db.pre-compact-20261122` duplicates the archive copy and can be
  deleted once Hermes has run cleanly for a while.

## Not done

- Hardware gives the largest remaining gain: a 16 GB SODIMM (18 GB total is a
  known-good DS420+ configuration) and an NVMe pool for Docker and app data.
  The data volume is a single disk with no redundancy.
- Jellyfin hardware transcoding (Quick Sync on `/dev/dri/renderD128`) needs
  the container recreated with the device. It had no playback in three days,
  so it was left alone.
- Jellyfin logs about 74 HDHomeRun tuner errors a day from Live TV.
- Surfshark WireGuard in gluetun would be faster than OpenVPN; it needs a
  WireGuard private key generated in the Surfshark dashboard.
