# Vault agent (mind.rgo.pt)

Lets agents read the whole `2ndbrain` vault and make small edits, through the
hosted Executor (`executor.sh`). Executor's cloud only reaches public URLs, so
the NAS serves an MCP endpoint through the `home-nas` Cloudflare tunnel.

```text
CouchDB secondbrain ◀──LiveSync CLI daemon (vault-agent user, no deletes)──▶ ./vault
                                                                               │
server.py (mind, 127.0.0.1:3007) ── reads and writes ./vault ──────────────────┘
   ▲ home-nas tunnel: https://mind.rgo.pt/<token>/mcp
Executor app "mind" ◀── agents (Claude, Codex, Hermes, ...)
```

This Compose project runs separately from `vault-mirror` and CouchDB's
`obsidian-livesync`. Keep its `livesync` service running. Every minute,
`vault-publish/mirror_from_agent.sh` copies `vault/` to `vault-mirror` for
publishing. The copy is one-way.

## What agents can do

`server.py` enforces these rules itself; Executor's confirmations are a second
layer. Executor's approval mode belongs to each client connection, chosen when
the client signs in: `browser` pauses the call and returns a link for you to
approve (it expires after 15 minutes), `native` asks inside clients that
support form elicitation, and `model` and Automatic let the agent go ahead.
Hermes reaches this app through its own Executor connection (`mcp_servers.executor`
in its `config.yaml`), so it should use `browser`.

- Read: `search_notes`, `read_note` (.md, .canvas, .base), `list_notes`,
  `read_quarters` (`quarters/YYYY-Q#.md` with progress counts),
  `read_daily_notes`. Hidden folders such as `.obsidian` are never served.
- `add_to_inbox`: create a note in `inbox/`, or append to one there (for
  example `inbox/Ideas.md`). No confirmation.
- `add_quarter_goal` (adds a `- [ ]` goal to `quarters/YYYY-Q#.md`, creating it
  if missing), `add_daily_entry` (adds a task, `#focus` task, or line to
  `daily/YYYY-MM-DD.md`, creating it if missing), `append_to_note`,
  `replace_in_note` (one exact passage, never most of a note), `create_note`
  (never over an existing note): marked destructive, so Executor asks first.
- Nothing deletes, renames or rewrites a note whole, and only `.md` files are
  written. The `vault-agent` CouchDB user is also refused any delete by
  `couchdb-agent-rules.json`, so even a misbehaving daemon cannot remove notes.

The token is 48 URL-safe characters, accepted in the path (`/<token>/mcp`,
which Executor's "Add app from an MCP server" form needs, as it has no header
field) or as `Authorization: Bearer <token>` on `/mcp`. The server never logs
paths.

## Hermes on the NAS

Use the personal Executor connection for Markdown. Only edit what Rodrigo
asks for, including inbox captures. The read-only `/workspace/vault` mount
follows the publishing mirror and can lag behind.

For an explicitly requested edit to an existing Base or Canvas, Hermes can
run `mind-files read PATH` and pipe a JSON object with `old` and `new` strings
to `mind-files replace PATH`. This runs locally through Hermes's existing
Docker socket in the `mind` container as the sync user. It edits one short,
unique passage and verifies the NAS file. Executor approvals do not apply
to this command. Validate the proposed YAML or JSON first and check the
result on a synced device before claiming it reached that device.

Install `mind-files` as `kraktoos` with mode 0700 under
`/volume1/docker/hermes/data/bin/`. In the Hermes Compose service, mount
`./data/bin/mind-files:/usr/local/bin/mind-files:ro`. Keep the publishing
mirror read-only. Recreate only Hermes when changing its mounts.

The pinned LiveSync CLI skips hidden directories even when a write appears
to succeed. Stage requested plugin releases outside the vault under
`/opt/data/staging/obsidian-plugins/<id>/`. Review the source and hashes,
then install on an Obsidian device. The workstation module in
`modules/apps/obsidian` controls which plugins sync. Keep device settings
and credentials out of staging.

## Files

| File | Installed as |
| --- | --- |
| `compose.yaml`, `livesync-settings.json`, `server.py` | `/volume1/docker/vault-agent/`, root 0644 |
| `../vault-publish/render_settings.py` | same folder, root 0644 (reads the template beside it) |
| `couchdb-agent-rules.json` | CouchDB `secondbrain/_design/vault-agent-no-deletes` |

Tests: `python3 -m unittest test_server` in this folder.

## Installation

1. **CouchDB user** (done December 2026, from a workstation with the
   `nas_couchdb_admin_password` sops secret; the admin user is `livesync`):
   create the non-admin user `vault-agent` with a random password, `PUT`
   `couchdb-agent-rules.json` to `/secondbrain/_design/vault-agent-no-deletes`,
   and add `vault-agent` to `members.names` in `/secondbrain/_security`. Check
   that it may create a document but gets 403 for both `deleted: true` and a
   `DELETE`.

2. **Stage** in `/volume1/homes/kraktoos/vault-agent-stage` (scp is disabled
   on the NAS; send a tar stream over ssh): the three files above,
   `render_settings.py`, the CouchDB password (`agent-pw`), the encrypted
   document ID key (`agent-idkey`, the `obsidian_livesync_id_key_encrypted`
   sops secret) and a new token (`mind-token`,
   `python3 -c 'import secrets; print(secrets.token_urlsafe(36))'`).

3. **Project folder**, as root on the NAS, reusing the `vault-sync` user and
   group from vault-publish (same trust: it already holds a vault copy):

   ```bash
   H=/volume1/homes/kraktoos/vault-agent-stage
   P=/volume1/docker/vault-agent
   mkdir $P $P/db $P/vault $P/secrets
   for d in $P $P/db $P/vault $P/secrets; do
     synoacltool -del $d; synoacltool -del-archive $d is_support_ACL
   done
   chown root:vault-sync $P && chmod 0750 $P
   chown vault-sync:vault-sync $P/db $P/vault $P/secrets
   chmod 2700 $P/db $P/secrets && chmod 2750 $P/vault
   printf 'VAULT_SYNC_UID=%s\nVAULT_SYNC_GID=%s\n' "$(id -u vault-sync)" \
     "$(python3 -c 'import grp; print(grp.getgrnam("vault-sync").gr_gid)')" > $P/.env
   for f in compose.yaml livesync-settings.json render_settings.py server.py; do
     install -o root -g root -m 0644 $H/$f $P/$f
   done
   cd $P
   python3 -I render_settings.py --password-file $H/agent-pw \
     --id-key-file $H/agent-idkey --couchdb-uri http://127.0.0.1:5984 \
     --out secrets/settings.json
   install -o vault-sync -g vault-sync -m 0400 $H/mind-token secrets/token
   chown vault-sync:vault-sync secrets/settings.json
   rm -rf $H
   ```

   `ls -la $P` must show no `+` after the modes (see vault-publish's README).
   The tailnet name does not connect from inside the NAS, hence the local
   CouchDB address. Under `sudo sh`, call `/usr/syno/bin/synoacltool` by its
   full path.

4. **First sync, then start**, as in vault-publish step 5:

   ```bash
   cd /volume1/docker/vault-agent
   docker compose run --rm livesync --settings /config/settings.json --vault /vault sync
   docker compose run --rm livesync --settings /config/settings.json --vault /vault mirror
   docker compose up -d
   curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3007/mcp   # 401
   ```

5. **Tunnel**: in the `home-nas` tunnel, route `mind.rgo.pt` to
   `http://127.0.0.1:3007` (its DNS record already points at the tunnel).

6. **Executor**: Add app, From an MCP server, name `mind`, URL
   `https://mind.rgo.pt/<token>/mcp`. Dashboard-added MCP apps ask for
   approval on tools marked destructive. Connect each client in `browser` or
   `native` mode (not `model` or Automatic) for edits to pause for you.

To update the server, install the new `server.py` (root 0644) and
`docker compose restart mind`. To rotate the token, write a new
`secrets/token` (vault-sync 0400), restart `mind`, and update the Executor
app's URL.
