# Vault publishing

The `2ndbrain` vault syncs through Self-hosted LiveSync to CouchDB on rgo-nas
(`https://rgo-nas.long-barometric.ts.net:8443`, database `secondbrain`, no
end-to-end encryption). The personal site publishes a small, explicit part of
it. The private vault and every credential that can read it stay on the NAS.

```text
CouchDB ◀──LiveSync CLI daemon (vault-agent project)──▶ /volume1/docker/vault-agent/vault
                                    mirror_from_agent.sh (cron, every minute, one way)
                                                           ▼
                                                     /volume1/docker/vault-mirror/vault
                                                           │  (Hermes mounts it :ro)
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

- Markdown notes under `site/`, as published. Publishing a note in Obsidian
  writes a snapshot beside it: `site/<dir>/<name>.published.json`, a JSON
  object `{"version": 1, "publishedAt": "<ISO 8601>", "text": "<the note as
  published>"}`. The export holds `text` at the note's path, so editing the
  note afterwards changes nothing until it is published again. A note with a
  snapshot exports from the snapshot alone, whatever its own frontmatter says
  and even if that is unparsable mid-edit. The snapshot's frontmatter must
  parse but needs no `publish: true`. A snapshot whose note no longer exists
  is ignored and logged: deleting a note unpublishes it. Snapshot files are
  never exported.
- Legacy, during migration: a note without a snapshot whose frontmatter has
  `publish: true` (YAML `true`; `"true"`, `yes` or a missing key do not
  publish) exports from its own text. A note without a snapshot and without
  that value is a draft and is not exported.
- JSON Canvas files (`*.canvas`) under `site/`, not under `site/assets/`, at
  their own path. There is no snapshot: placing a canvas under `site/`
  publishes it. A canvas must be UTF-8 JSON of at most 1 MiB and valid JSON
  Canvas: an object whose `nodes` and `edges`, when present, are lists; nodes
  with unique string `id`, string `type` and numeric `x`, `y`, `width`,
  `height`, and a string `text` for text nodes; edges with string `id`,
  `fromNode` and `toNode` naming existing nodes. Comments are stripped from
  text nodes like from notes, and the file is re-serialized (tab indented). A
  canvas that cannot be read or fails validation makes the run push nothing.
  The site's `/edu` page reads `site/pages/edu.canvas`.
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

Obsidian comments (`%% … %%`) and HTML comments (`<!-- … -->`), inline or
across lines, are removed from published note bodies (snapshot text too) and canvas text nodes before export, except
inside fenced code blocks and inline code. An unclosed comment hides the rest
of the note, as in Obsidian. The frontmatter is published as written.

The publisher never follows symlinks, skips hidden files and ignores index
entries that name a folder or a path outside `site/assets/`.

It publishes nothing rather than a partial site. A run pushes nothing, logs
why, and the next cron run retries, when:

- anything under `site/` changed in the last 30 seconds (mtime or ctime), or
  changed while the run was reading it: the daemon may be mid-write;
- a snapshot cannot be read (1 MiB limit), is not UTF-8 JSON, has a `version`
  other than 1, a `text` or `publishedAt` that is not a string, or has
  frontmatter that cannot be parsed with certainty;
- a canvas under `site/` cannot be read, is over 1 MiB, is not UTF-8 JSON or
  fails the validation above;
- any note under `site/` without a snapshot cannot be read, or its
  frontmatter cannot be parsed with certainty. This includes drafts: fix the
  note or move it out of `site/`. The parser accepts a small YAML subset (top-level `key: value`
  with plain, single-line quoted, `|`/`>` block or one-line `[a, "b"]`
  values, and one level of list items or `key: value` under an empty key).
  It refuses what a YAML parser could read differently or reject: `: ` or a
  trailing `:` in an unquoted value, unclosed quotes, flow mappings or nested
  flow values, anchors, tags, tabs, multi-line plain or quoted scalars,
  duplicate keys and a `...` terminator;
- `media.json` is missing, unreadable or unparsable while the last pushed
  snapshot had it;
- the export has no published note (pass `--allow-empty` to unpublish
  everything deliberately).

The receiver applies the same policy again on the VPS, since anything in
`incoming/` is untrusted: only `site/**.md`, `site/**.canvas` (valid JSON Canvas), allowed asset types under
`site/assets/` and the media index; per-file limits (1 MiB notes, canvases and index,
50 MiB assets), 5000 files, 1 GiB total; no symlinks, special files or hidden
names; and the tree must match the manifest exactly, digest for digest. A
rejected snapshot leaves `current` untouched and fails the unit, which alerts
through `nas-backup-alert@`. The five newest snapshots are kept.

## Why rrsync

The NAS key's forced command is
`rrsync -wo -munge /var/lib/personal-site-content/incoming` with `restrict`.
It can only write below that directory: no reads (a stolen key reveals
nothing on the VPS), no shell, no forwarding, and symlinks it sends are
munged rather than followed. The `site-content` user's home is `/var/empty`,
so nothing it writes can become an `authorized_keys` or a `.bashrc` that the
forced command's shell would source. A purpose-built framed receiver like
`nas-backup/receiver.py` exists for single verified archives; here the payload
is a small file tree that changes a little at a time, which rsync transfers
incrementally, and the security boundary is the receiver's validation and
copy into root-owned snapshots, not the transport. The key has no `from=`
restriction because SSH from the NAS reaches the VPS from the home WAN
address, which can change.

`incoming/` is a 1.5 GiB ext4 image loop-mounted from
`/var/lib/personal-site-content-incoming.img` (created on first boot of the
unit), so a stolen key can fill that filesystem but not the VPS root disk. If
it is not mounted, the mount point is root-owned and uploads fail.

Accepted trust: whoever holds the NAS key, or can write `site/` in the vault
(any synced device, the CouchDB admin), decides what rgo.pt publishes,
including `html-embed` blocks whose raw HTML and scripts run on rgo.pt. The
receiver checks shape and size, not intent.

## Mirror

Since December 2026 the mirror is a one-way file copy of the vault-agent's
LiveSync folder (`modules/shared/vault-agent`), made every minute by
`mirror_from_agent.sh` as `vault-sync` from `/etc/crontab`, and the mirror's
own LiveSync container is stopped (`restart: no`). The read-only daemon could
not stay live: replication always found something to push, CouchDB refused
it ("Replication denied"), and the CLI stopped replicating for good, so the
published site went stale. The copy holds no CouchDB access at all, and it
gives agents nothing new, since whatever they write reaches CouchDB and would
reach a mirror anyway. It skips hidden entries and refuses a source without
`site/` or with fewer than 100 notes, so a broken agent copy cannot empty the
site. Its log is `vault-mirror/publisher/mirror.log`. The rest of this
section describes the stopped daemon, kept for its CouchDB user, which
`backup_couchdb.py` still uses.


CouchDB `members` may read **and write** every non-design document of a
database; membership alone is not read-only. `couchdb-read-only.json` is a
`validate_doc_update` design document that rejects every write by
`nas-mirror`, so the daemon (and anything writing to its folder) cannot
change, delete or add notes on CouchDB and through it on every device.
LiveSync's `_local` checkpoint and milestone documents bypass validation, so
the daemon can still record its progress. Its own folder is still two-way
locally: never write to `vault/`. Install and verify it in step 1.

## Backups

`backup_couchdb.py` runs daily as `vault-sync` with the read-only
`nas-mirror` credentials and writes
`/volume1/docker/vault-mirror/backups/secondbrain-<time>.json.gz`
(`_all_docs` with documents, attachments and conflicts), keeping the newest
14. A failed or empty dump keeps the older ones. No other NAS copy covers
CouchDB: as of December 2026 Hyper Backup is not installed and only the
`jdsystem` share has snapshots, so neither the `docker` nor the `homes` share
is snapshotted. These dumps protect against deletions and bad edits
propagating through LiveSync, not against losing the volume; every
workstation also holds a full vault copy. A snapshot schedule or off-NAS
copy of the `docker` share would cover the dumps too.

## Files

| File | Where it runs |
| --- | --- |
| `compose.yaml` | NAS, Container Manager project `vault-mirror` in `/volume1/docker/vault-mirror` |
| `livesync-settings.json` | NAS, settings template without secrets |
| `render_settings.py` | NAS, once, to write `secrets/settings.json` |
| `couchdb-read-only.json` | CouchDB, design document of `secondbrain` |
| `publisher.py` | NAS, `/usr/local/lib/vault-publish/publisher.py`, from cron |
| `mirror_from_agent.sh` | NAS, `/usr/local/lib/vault-publish/mirror_from_agent.sh` (root 0755), from cron every minute as `vault-sync` |
| `backup_couchdb.py` | NAS, `/usr/local/lib/vault-publish/backup_couchdb.py`, from cron |
| `known_hosts` | NAS, pins rgo-vps's host key for the publisher |
| `receiver.py`, `default.nix` | rgo-vps, through `rebuild vps` |

## NAS installation

CouchDB already runs on the NAS as the Container Manager project
`obsidian-livesync` in `/volume1/docker/obsidian-livesync`. This mirror is a
separate project in a separate folder. Never put these files in, change the
ownership of, or run Compose commands for that folder or project name.

Run on rgo-nas as an administrator (`ssh rgo-nas`, then `sudo -i`) unless a
step says otherwise.

1. **CouchDB user and read-only rule.** From a tailnet workstation in
   `~/.config/home`, create the non-admin `nas-mirror` user, make it a member
   of `secondbrain`, and forbid its writes. curl prompts for the CouchDB admin
   password; the new password is written straight to a file.

   ```bash
   COUCH=https://rgo-nas.long-barometric.ts.net:8443
   umask 077
   openssl rand -base64 33 | tr -d '/+=\n' > ~/nas-mirror-password
   python3 -c 'import json,sys; print(json.dumps({"name":"nas-mirror","password":open(sys.argv[1]).read(),"roles":[],"type":"user"}))' ~/nas-mirror-password \
     | curl -fsS -u ADMIN_USER -X PUT "$COUCH/_users/org.couchdb.user:nas-mirror" -H 'Content-Type: application/json' --data-binary @-
   curl -fsS -u ADMIN_USER -X PUT "$COUCH/secondbrain/_design/nas-mirror-read-only" \
     -H 'Content-Type: application/json' --data-binary @modules/shared/vault-publish/couchdb-read-only.json
   curl -fsS -u ADMIN_USER "$COUCH/secondbrain/_security"
   ```

   Add `"nas-mirror"` to `members.names` in that document, keeping every other
   entry, and `PUT` it back to the same URL. If `members` is empty the database
   is open to every CouchDB user; fix that first. To change the design
   document later, include its current `_rev` in the `PUT`.

   Add the design document only after the first device has initialised the
   database. LiveSync writes its version document only into a database whose
   `doc_count` is 0, and a design document counts, so on an empty database
   the plugin fails with "Remote database is newer or corrupted". The same
   applies after any rebuild that recreates `secondbrain`.

   Check that the rule holds; curl prompts for the `nas-mirror` password
   (in `~/nas-mirror-password`). Expect HTTP 403 with
   `"error":"forbidden"`, and no document created:

   ```bash
   curl -sS -u nas-mirror -X PUT "$COUCH/secondbrain/nas-mirror-write-test" \
     -H 'Content-Type: application/json' -d '{}'
   ```

2. **DSM user and group.** In DSM, create a local user `vault-sync` (no
   administrator group, no application permissions, no shared-folder access)
   and a group `vault-sync` whose only member is that user. DSM puts every
   account in `users`, so the mirror is owned by this group instead.

   ```bash
   synogroup --add vault-sync vault-sync
   id vault-sync
   python3 -c 'import grp; g = grp.getgrnam("vault-sync"); print(g.gr_gid, g.gr_mem)'
   ```

3. **Project folder.** Create only these directories, owned by `vault-sync`,
   without DSM ACLs: `/volume1/docker` passes inheritable ACLs (including
   read for everyone) to new folders, which would override the modes.

   ```bash
   P=/volume1/docker/vault-mirror
   if [ -e $P ]; then echo "$P exists: stop and check it"; else
     mkdir $P $P/db $P/vault $P/secrets $P/publisher $P/backups
     for d in $P $P/db $P/vault $P/secrets $P/publisher $P/backups; do
       synoacltool -del $d; synoacltool -del-archive $d is_support_ACL
     done
     chown root:vault-sync $P && chmod 0750 $P
     chown vault-sync:vault-sync $P/db $P/vault $P/secrets $P/publisher $P/backups
     chmod 2700 $P/db $P/secrets $P/backups
     chmod 2750 $P/vault $P/publisher
     printf 'VAULT_SYNC_UID=%s\nVAULT_SYNC_GID=%s\n' "$(id -u vault-sync)" \
       "$(python3 -c 'import grp; print(grp.getgrnam("vault-sync").gr_gid)')" > $P/.env
   fi
   mkdir -p -m 0755 /usr/local/lib/vault-publish
   ls -la $P; synoacltool -get $P/vault
   ```

   `ls` must show no `+` after the modes, and `synoacltool -get` must report
   "It's Linux mode". `synoacltool -del` alone fails with "Index out of range"
   on the inherited (empty) ACL and leaves the `is_support_ACL` bit, which
   keeps every mode at `---------`.

   Copy `compose.yaml`, `livesync-settings.json` and `render_settings.py` into
   `$P` (owner root, mode 0644), `known_hosts` into `$P/publisher/known_hosts`
   (owner root, mode 0644), and `publisher.py` and `backup_couchdb.py` into
   `/usr/local/lib/vault-publish/` (owner root, mode 0755), for example with
   `scp` to your home and `install -o root -g root -m MODE SOURCE TARGET`.
   Compare SHA-256 sums with the reviewed commit.

4. **Settings secret.** Copy the password from step 1 and the vault's shared
   document ID key in the encrypted form LiveSync requires (the
   `obsidian_livesync_id_key_encrypted` sops secret every device uses) to the NAS without leaving them elsewhere. The target folder is
   writable only by `vault-sync`, so stage them in your NAS home first:

   ```bash
   # on a workstation, from ~/.config/home
   ssh rgo-nas 'umask 077; cat > ~/nas-mirror-password' < ~/nas-mirror-password
   sops -d --extract '["obsidian_livesync_id_key_encrypted"]' secrets/secrets.yaml \
     | ssh rgo-nas 'umask 077; cat > ~/nas-mirror-id-key'
   rm ~/nas-mirror-password
   ```

   Then on the NAS, as root:

   ```bash
   cd /volume1/docker/vault-mirror
   H=/volume1/homes/kraktoos
   python3 -I render_settings.py --password-file $H/nas-mirror-password \
     --id-key-file $H/nas-mirror-id-key --out secrets/settings.json
   rm $H/nas-mirror-password $H/nas-mirror-id-key
   chown vault-sync:vault-sync secrets/settings.json   # stays 0600
   ```

   The container uses host networking and the tailnet URL. If that name does
   not resolve or connect from the NAS itself, re-render with
   `--couchdb-uri http://127.0.0.1:5984`.

5. **First sync, then the daemon.**

   ```bash
   cd /volume1/docker/vault-mirror
   docker compose run --rm livesync --settings /config/settings.json --vault /vault sync
   docker compose run --rm livesync --settings /config/settings.json --vault /vault mirror
   docker compose up -d
   docker compose logs --tail 50 livesync
   ls vault/site
   ```

   `sync` only fills the daemon's database; `mirror` writes the files. If
   `sync` stops on "Configuration Mismatch Detected", a value in
   `livesync-settings.json` differs from the workstations' settings in
   `modules/apps/obsidian`; align the template and re-render.

   Verify the read-only rule did not break the mirror: `sync` must finish
   without errors, the daemon must stay up (`docker compose ps`), and an edit
   made on a workstation must appear in `vault/` within a minute
   (`ls -l --time-style=full-iso vault/<note>`). If either fails with a 403
   from CouchDB, the CLI needs a non-`_local` write: stop the daemon and
   report it rather than removing the rule. Register the folder as a project
   in Container Manager if you want it shown there. If the image refuses to
   start with a read-only root filesystem, remove `read_only: true` and say
   so in this README.

6. **Hermes.** Hermes runs as uid 1026 in `/volume1/docker/hermes`. In its
   `compose.yml`, add the mount read-only and the group, then recreate it:

   ```yaml
       group_add:
         - "65536"
         - "<vault-sync gid from step 2>"
       volumes:
         - /volume1/docker/vault-mirror/vault:/workspace/vault:ro
   ```

   Never mount it writable. Hermes also holds the Docker socket, so the `:ro`
   mount prevents accidents, not a determined process; the CouchDB rule is
   what keeps a write in `vault/` from reaching other devices.

7. **Publisher key.**

   ```bash
   sudo -u vault-sync ssh-keygen -t ed25519 -N '' -C vault-publish@rgo-nas \
     -f /volume1/docker/vault-mirror/publisher/id_ed25519
   cat /volume1/docker/vault-mirror/publisher/id_ed25519.pub
   ```

   Put the public key in `sshPublicKeys.vault-publish-nas` in
   `modules/constants.nix`, commit, and `rebuild vps`. Until then the VPS
   authorizes no key for `site-content`.

8. **Dry run, then a real push.**

   ```bash
   sudo -u vault-sync /usr/bin/python3 -I /usr/local/lib/vault-publish/publisher.py --dry-run
   find /volume1/docker/vault-mirror/publisher/export -type f
   sudo -u vault-sync /usr/bin/python3 -I /usr/local/lib/vault-publish/publisher.py
   ```

   Check that the export holds only what you mean to publish before the real
   push.

9. **Backup, once by hand.**

   ```bash
   sudo -u vault-sync /usr/bin/python3 -I /usr/local/lib/vault-publish/backup_couchdb.py
   ls -l /volume1/docker/vault-mirror/backups
   ```

10. **Schedule.** Add these lines to `/etc/crontab`, keeping every existing
    entry, then restart cron (`systemctl restart crond` on DSM 7):

    ```cron
    */2 * * * * vault-sync /usr/bin/python3 -I /usr/local/lib/vault-publish/publisher.py >> /volume1/docker/vault-mirror/publisher/publisher.log 2>&1
    40 3 * * * vault-sync /usr/bin/python3 -I /usr/local/lib/vault-publish/backup_couchdb.py >> /volume1/docker/vault-mirror/backups/backup.log 2>&1
    ```

    An unchanged export costs one walk of `site/` and no network traffic.

## Recovery

All commands run on the NAS as root in `/volume1/docker/vault-mirror`.

**The daemon's database (`db/`) is lost or corrupt.** A fresh database next
to a full `vault/` would treat every file as a local change. Start it empty:

```bash
docker compose stop livesync
mv vault vault.old-$(date +%Y%m%d)            # keep until the new mirror checks out
mv db db.old-$(date +%Y%m%d)
for d in db vault; do mkdir $d; chown vault-sync:vault-sync $d; done
chmod 2700 db; chmod 2750 vault
docker compose run --rm livesync --settings /config/settings.json --vault /vault sync
docker compose up -d
```

Then delete the `.old-` folders; they hold the private vault.

**Never restore `vault/` from a copy** (a snapshot, `cp`, an archive) unless
the copy keeps the original mtimes (`cp -a`, `rsync -a`), and then only with
the daemon stopped and its database rebuilt as above. Files that look newer
than CouchDB are edits to LiveSync.

**A note was deleted or damaged everywhere.** Restore it from a dump into a
scratch database and folder, never into `secondbrain` or `vault/`, then copy
the note back into Obsidian on a workstation, which syncs it normally:

```bash
COUCH=https://rgo-nas.long-barometric.ts.net:8443
DUMP=backups/secondbrain-YYYYMMDDTHHMMSSZ.json.gz   # from before the loss
curl -fsS -u ADMIN_USER -X PUT "$COUCH/secondbrain-restore"
# _security: the same members as secondbrain, then:
python3 -I -c 'import gzip,json,sys; d=json.load(gzip.open(sys.argv[1],"rt")); json.dump({"new_edits":False,"docs":[r["doc"] for r in d["rows"]]},sys.stdout)' "$DUMP" \
  | curl -fsS -u ADMIN_USER -X POST "$COUCH/secondbrain-restore/_bulk_docs" -H 'Content-Type: application/json' --data-binary @- > /dev/null
umask 077; mkdir restore-db restore-vault; chown vault-sync:vault-sync restore-db restore-vault
python3 -I -c 'import json,sys; s=json.load(open(sys.argv[1])); o,n=s["couchDB_DBNAME"],"secondbrain-restore"; s["couchDB_DBNAME"]=n; r=s["remoteConfigurations"][s["activeConfigurationId"]]; r["uri"]=r["uri"].replace("db="+o,"db="+n); json.dump(s,open(sys.argv[2],"w"))' secrets/settings.json secrets/restore.json
chown vault-sync:vault-sync secrets/restore.json
. ./.env
docker run --rm --user "$VAULT_SYNC_UID:$VAULT_SYNC_GID" --network host --read-only --tmpfs /tmp \
  --cap-drop ALL --security-opt no-new-privileges:true -e HOME=/data -e LIVESYNC_DB_PATH=/data \
  -v "$PWD/restore-db:/data" -v "$PWD/restore-vault:/vault" \
  -v "$PWD/secrets/restore.json:/config/settings.json:ro" \
  "$(docker compose config --images)" --settings /config/settings.json --vault /vault sync
```

The dump includes the read-only design document, so `nas-mirror` cannot write
to the scratch database either. Afterwards delete `restore-db`,
`restore-vault`, `secrets/restore.json` and the `secondbrain-restore`
database.

Changes newer than the last dump: CouchDB keeps the previous revision of a
changed or LiveSync-deleted document until the database is compacted, which
CouchDB 3 does automatically, so act quickly. As admin, list recent changes
with `GET /secondbrain/_changes?descending=true&limit=100`, inspect a
candidate with `GET /secondbrain/<id>?revs_info=true`, fetch an `available`
older revision with `GET /secondbrain/<id>?rev=<rev>`, and load it into the
scratch database above with `_bulk_docs` and `"new_edits": false` (LiveSync
keeps note content in separate chunk documents, which deletion does not
remove). Obsidian's core File recovery plugin on each workstation also keeps
recent local snapshots of every note.

## VPS side

`default.nix` is imported by `hosts/rgo-vps` and active with the personal
site. It creates the `site-content` user and `/var/lib/personal-site-content`,
and runs `personal-site-content.service` when `incoming/manifest.json`
changes, plus every 30 minutes as a fallback. A tree that does not match its
manifest is treated as a transfer still in progress (exit 0, no alert) while
`incoming/` changed in the last 5 minutes; an older mismatch alerts. The site gets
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
