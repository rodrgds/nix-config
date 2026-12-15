#!/bin/sh
# Copy the vault-agent's live LiveSync copy into the publishing mirror, one way.
# Runs from cron as vault-sync every minute; see README.md ("Mirror").
#
# The mirror's own read-only LiveSync daemon cannot stay live: replication
# always has something to push, CouchDB refuses it, and the CLI stops. The
# vault-agent daemon (modules/shared/vault-agent) already keeps a complete
# copy, so the mirror takes its files instead and holds no CouchDB access.
#
# Refuses to copy from a source that looks incomplete, so a broken or
# re-initialising agent copy cannot empty the published site.
set -eu
SRC=/volume1/docker/vault-agent/vault
DST=/volume1/docker/vault-mirror/vault
MIN_NOTES=100

[ -d "$SRC/site" ] || { echo "mirror: $SRC/site missing; not copying" >&2; exit 1; }
notes=$(find "$SRC" -name '*.md' -not -path '*/.*' | wc -l)
[ "$notes" -ge "$MIN_NOTES" ] || { echo "mirror: only $notes notes in $SRC; not copying" >&2; exit 1; }
# Hidden entries (.obsidian, the agent server's temporary files) stay out.
exec /usr/bin/rsync -a --delete --exclude '.*' "$SRC/" "$DST/"
