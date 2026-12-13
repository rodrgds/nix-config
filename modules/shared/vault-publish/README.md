# Vault publishing

The `2ndbrain` vault syncs through Self-hosted LiveSync to CouchDB on rgo-nas
(`https://rgo-nas.long-barometric.ts.net:8443`, database `secondbrain`, no
end-to-end encryption). The personal site publishes a small, explicit part of
it. The private vault and every credential that can read it stay on the NAS.

```text
CouchDB ──LiveSync CLI daemon (nas-mirror, read access)──▶ /volume1/docker/obsidian-livesync/vault
                                                             │  (Hermes reads it, read-only)
publisher.py (cron, every 2 min) ── allowlisted export ──────┘
   │ rsync over SSH, dedicated key, only when the export changed
   ▼
rgo-vps: site-content@ (rrsync -wo) → /var/lib/personal-site-content/incoming
   │ personal-site-content.path → receiver.py validates, copies, swaps
   ▼
/var/lib/personal-site-content/current → snapshots/<time>-<digest>/{manifest.json,site/}
   └─ the site reads CONTENT_DIR; receiver.py POSTs /api/refresh
```

## What is published

Only these leave the NAS:

- Markdown notes under `site/` whose frontmatter has `publish: true` (YAML
  `true`; `"true"`, `yes` or a missing key do not publish).
- Files directly in `site/assets/` that the media index
  `site/assets/media.json` lists (`{"version": 1, "files": [{"id": 12,
  "file": "x.png", ...}]}`, specified in `docs/vault-content.md` in the website
  repository). Listing a file is what makes it public: it covers logos, dark
  variants and covers that no note embeds directly. Unlisted files stay on the
  NAS. Allowed types: png, jpg, jpeg, gif, webp, avif, svg, pdf, mp3, m4a, ogg,
  mp4, webm, woff, woff2. SVGs are site logos authored by the vault owner; the
  site serves media, so it is the place to sandbox them.
- `site/assets/media.json` itself, limited to the entries whose files were
  exported. Any other shape exports no assets.

The publisher never follows symlinks, skips hidden files, ignores index entries
that name a folder or a path outside `site/assets/`, and skips (and logs) a note whose
frontmatter it cannot parse or that sets `publish` twice. It refuses to push
an export with no published note, so a half-synced mirror cannot blank the
site; pass `--allow-empty` to unpublish everything deliberately.

The receiver applies the same policy again on the VPS, since anything in
`incoming/` is untrusted: only `site/**.md`, allowed asset types under
`site/assets/` and the media index; per-file limits (1 MiB notes and index,
50 MiB assets), 5000 files, 1 GiB total; no symlinks, special files or hidden
names; and the tree must match the manifest exactly, digest for digest. A
rejected snapshot leaves `current` untouched and fails the unit, which alerts
through `nas-backup-alert@`. The five newest snapshots are kept.

## Why rrsync

The NAS key's forced command is `rrsync -wo /var/lib/personal-site-content/incoming`
with `restrict`. It can only write below that directory: no reads (a stolen key
reveals nothing on the VPS), no shell, no forwarding. A purpose-built framed
receiver like `nas-backup/receiver.py` exists for single verified archives;
here the payload is a small file tree that changes a little at a time, which
rsync transfers incrementally, and the security boundary is the receiver's
validation and copy into root-owned snapshots, not the transport. The key has
no `from=` restriction because SSH from the NAS reaches the VPS from the home
WAN address, which can change.

## Files

| File | Where it runs |
| --- | --- |
| `compose.yaml` | NAS, Container Manager project `/volume1/docker/obsidian-livesync` |
| `livesync-settings.json` | NAS, settings template without secrets |
| `render_settings.py` | NAS, once, to write `secrets/settings.json` |
| `publisher.py` | NAS, `/usr/local/lib/vault-publish/publisher.py`, from cron |
| `known_hosts` | NAS, pins rgo-vps's host key for the publisher |
| `receiver.py`, `default.nix` | rgo-vps, through `rebuild vps` |

## NAS installation

Run on rgo-nas as an administrator (`ssh rgo-nas`, then `sudo -i`) unless a
step says otherwise. Paths assume the project lives at
`/volume1/docker/obsidian-livesync`.

1. **CouchDB user.** From a tailnet workstation, create the non-admin
   `nas-mirror` user and make it a member of `secondbrain`. curl prompts for
   the CouchDB admin password; the new password is written straight to a file.

   ```bash
   COUCH=https://rgo-nas.long-barometric.ts.net:8443
   umask 077
   openssl rand -base64 33 | tr -d '/+=\n' > ~/nas-mirror-password
   python3 -c 'import json,sys; print(json.dumps({"name":"nas-mirror","password":open(sys.argv[1]).read(),"roles":[],"type":"user"}))' ~/nas-mirror-password \
     | curl -fsS -u ADMIN_USER -X PUT "$COUCH/_users/org.couchdb.user:nas-mirror" -H 'Content-Type: application/json' --data-binary @-
   curl -fsS -u ADMIN_USER "$COUCH/secondbrain/_security"
   ```

   Add `"nas-mirror"` to `members.names` in that document, keeping every other
   entry, and `PUT` it back to the same URL. If `members` is empty the database
   is open to every CouchDB user; fix that first.

2. **DSM user.** In DSM, create a local user `vault-sync`: no administrator
   group, no application permissions, no shared-folder access beyond step 3.
   Note its IDs with `id vault-sync`.

3. **Project folder.**

   ```bash
   P=/volume1/docker/obsidian-livesync
   mkdir -p $P/db $P/vault $P/secrets $P/publisher /usr/local/lib/vault-publish
   chown -R vault-sync:users $P
   chmod 0750 $P $P/db $P/vault $P/publisher
   chmod 0700 $P/secrets
   printf 'VAULT_SYNC_UID=%s\nVAULT_SYNC_GID=%s\n' "$(id -u vault-sync)" "$(id -g vault-sync)" > $P/.env
   ```

   Copy `compose.yaml`, `livesync-settings.json` and `render_settings.py` from
   this directory into `$P`, `known_hosts` into `$P/publisher/known_hosts`, and
   `publisher.py` to `/usr/local/lib/vault-publish/publisher.py` (owner root,
   mode 0755). Compare SHA-256 sums with the reviewed commit.

4. **Settings secret.** Copy the password from step 1 and the vault's shared
   document ID key (the `obsidian_livesync_id_key` sops secret every device
   uses) to the NAS without leaving them elsewhere:

   ```bash
   # on a workstation, from ~/.config/home
   ssh rgo-nas 'umask 077; cat > /volume1/docker/obsidian-livesync/secrets/password' < ~/nas-mirror-password
   sops -d --extract '["obsidian_livesync_id_key"]' secrets/secrets.yaml \
     | ssh rgo-nas 'umask 077; cat > /volume1/docker/obsidian-livesync/secrets/id-key'
   rm ~/nas-mirror-password
   ```

   Then on the NAS:

   ```bash
   cd /volume1/docker/obsidian-livesync
   python3 -I render_settings.py --password-file secrets/password \
     --id-key-file secrets/id-key --out secrets/settings.json
   rm secrets/password secrets/id-key
   chown vault-sync:users secrets/settings.json   # stays 0600
   ```

   The container uses host networking and the tailnet URL. If that name does
   not resolve or connect from the NAS itself, re-render with
   `--couchdb-uri http://127.0.0.1:5984` (or whatever local address `tailscale
   serve status` shows for port 8443).

5. **First sync, then the daemon.**

   ```bash
   cd /volume1/docker/obsidian-livesync
   docker compose run --rm livesync --settings /config/settings.json sync
   docker compose up -d
   docker compose logs --tail 50 livesync
   ls vault/site
   ```

   Register the folder as a project in Container Manager if you want it shown
   there. If the image refuses to start with a read-only root filesystem,
   remove `read_only: true` and say so in this README.

6. **Hermes.** Give Hermes read-only access to `vault/` (a `:ro` bind mount or
   a read-only DSM ACL for its user). Never give anything write access: the
   daemon pushes every local create, edit and delete to CouchDB and from there
   to every device. Deleting files in `vault/` deletes notes everywhere.

7. **Publisher key.**

   ```bash
   sudo -u vault-sync ssh-keygen -t ed25519 -N '' -C vault-publish@rgo-nas \
     -f /volume1/docker/obsidian-livesync/publisher/id_ed25519
   cat /volume1/docker/obsidian-livesync/publisher/id_ed25519.pub
   ```

   Put the public key in `sshPublicKeys.vault-publish-nas` in
   `modules/constants.nix`, commit, and `rebuild vps`. Until then the VPS
   authorizes no key for `site-content`.

8. **Dry run, then a real push.**

   ```bash
   sudo -u vault-sync /usr/bin/python3 -I /usr/local/lib/vault-publish/publisher.py --dry-run
   find /volume1/docker/obsidian-livesync/publisher/export -type f
   sudo -u vault-sync /usr/bin/python3 -I /usr/local/lib/vault-publish/publisher.py
   ```

   Check that the export holds only what you mean to publish before the real
   push.

9. **Schedule.** Add one line to `/etc/crontab`, keeping every existing entry,
   then restart cron (`systemctl restart crond` on DSM 7):

   ```cron
   */2 * * * * vault-sync /usr/bin/python3 -I /usr/local/lib/vault-publish/publisher.py >> /volume1/docker/obsidian-livesync/publisher/publisher.log 2>&1
   ```

   An unchanged export costs one walk of `site/` and no network traffic.

## VPS side

`default.nix` is imported by `hosts/rgo-vps` and active with the personal
site. It creates the `site-content` user and `/var/lib/personal-site-content`,
and runs `personal-site-content.service` when `incoming/manifest.json`
changes, plus every 30 minutes as a fallback. The site gets
`CONTENT_DIR=/var/lib/personal-site-content/current`; it reads it only after
cutover:

```nix
vps.hosting.sites.personal.contentSource = "vault";
```

Payload keeps running either way. If the NAS is down nothing arrives and
`current` keeps serving the last accepted snapshot. To check the receiver:

```bash
ssh rgo-vps 'sudo systemctl start personal-site-content.service; sudo journalctl -u personal-site-content -n 20 --no-pager; readlink /var/lib/personal-site-content/current'
```

To roll back to an older snapshot, point `current` at another directory in
`snapshots/` with `ln -sfn snapshots/NAME current.tmp && mv -T current.tmp current`
in `/var/lib/personal-site-content`; the next accepted push replaces it.

## Validation

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests/test_vault_publish.py -v
```

The `vault-publish-contracts` flake check runs the same tests. The publisher
targets DSM's Python 3.8 and uses only the standard library.
