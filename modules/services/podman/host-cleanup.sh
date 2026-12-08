# Daily disk hygiene for the VPS. Builds and deployments hold
# /run/podman-maintenance.lock for their whole transaction, so a busy lock
# means skip this run. Every step is best effort: a failure is logged and the
# script still reports disk usage and exits 0.
lock=/run/podman-maintenance.lock
now="$(date +%s)"

# Podman reports creation as RFC 3339 text or unix seconds depending on the
# command; print unix seconds, or nothing when the value is unusable.
epoch() {
  case "$1" in
    '' | null) ;;
    *[!0-9]*) date -d "$1" +%s 2> /dev/null || true ;;
    *) echo "$1" ;;
  esac
}

# older_than <timestamp> <seconds>: false when the age is unknown.
older_than() {
  local ts
  ts="$(epoch "$1")"
  [ -n "$ts" ] && [ $((now - ts)) -gt "$2" ]
}

step() {
  "$@" || echo "<4>podman-host-cleanup: step failed: $1" >&2
}

# Killed or failed builds leave Buildah working containers that pin multi-GB
# dangling images. They are not libpod containers, so only `rm --storage`
# removes them; `container exists` guards against touching a real container.
remove_build_working_containers() {
  podman ps --all --external --format json \
    | jq -r '.[] | select(any(.Names[]?; test("-working-container(-[0-9]+)?$"))) | [.Id, .Created] | @tsv' \
    | while IFS=$'\t' read -r id created; do
      ! podman container exists "$id" || continue
      older_than "$created" 86400 || continue
      echo "podman-host-cleanup: removing build working container $id"
      podman rm --storage --force "$id" || echo "podman-host-cleanup: $id already gone"
    done
}

# Deployment candidates that never started keep superseded images referenced.
# No --force: a container that started in the meantime is left alone.
remove_stale_candidates() {
  podman ps --all --filter status=created --format json \
    | jq -r '.[] | select(any(.Names[]?; test("^montra-candidate-"))) | [.Id, .Created] | @tsv' \
    | while IFS=$'\t' read -r id created; do
      older_than "$created" 172800 || continue
      echo "podman-host-cleanup: removing stale candidate container $id"
      podman rm "$id" || echo "podman-host-cleanup: $id already gone or in use"
    done
}

# Rootless storage of the login user holds no containers; drop images unused
# for a week. Runs as that user with `setpriv` (no PAM session needed).
prune_rootless_images() {
  local uid gid home runtime_dir=()
  uid="$(id -u "$ROOTLESS_USER")" || return 0
  # The primary group is not always named after the user.
  gid="$(id -g "$ROOTLESS_USER")" || return 0
  home="$(getent passwd "$ROOTLESS_USER" | cut -d: -f6)"
  [ -d "$home/.local/share/containers" ] || return 0
  [ ! -d "/run/user/$uid" ] || runtime_dir=("XDG_RUNTIME_DIR=/run/user/$uid")
  setpriv --reuid="$uid" --regid="$gid" --init-groups \
    env HOME="$home" PATH="/run/wrappers/bin:$PATH" "${runtime_dir[@]}" \
    podman image prune --all --force --filter until=168h
}

# Trivy re-downloads its databases whenever a scan needs them.
remove_stale_trivy_caches() {
  local dir
  for dir in /root/.cache/trivy/db /root/.cache/trivy/java-db; do
    [ -d "$dir" ] || continue
    if [ -z "$(find "$dir" -type f -mmin -20160 -print -quit)" ]; then
      echo "podman-host-cleanup: removing stale $dir"
      rm -rf -- "$dir"
    fi
  done
}

# Release leftovers: tarballs, extracted trees and build, scan and deploy logs.
remove_release_leftovers() {
  find /tmp -mindepth 1 -maxdepth 1 -name 'montra-*' -mmin +2880 \
    -exec rm -rf -- {} +
}

exec 9>> "$lock"
if flock --nonblock --exclusive 9; then
  step remove_build_working_containers
  step podman image prune --force
  step remove_stale_candidates
  step podman-image-cleanup --older-than-24h --lock-held
  step prune_rootless_images
  step remove_release_leftovers
  step remove_stale_trivy_caches
else
  echo "podman-host-cleanup: $lock is busy, skipping this run"
fi

used="$(df --output=pcent / | tail -n 1 | tr -dc '0-9')"
if [ "$used" -gt 85 ]; then
  echo "<4>podman-host-cleanup: WARNING root filesystem is ${used}% used after cleanup"
else
  echo "podman-host-cleanup: root filesystem is ${used}% used"
fi
