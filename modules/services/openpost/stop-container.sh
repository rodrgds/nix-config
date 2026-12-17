set -euo pipefail
name="$1"
cidfile="$2"

if podman container exists "$name"; then
  # Podman 5.8 can leave its transient systemd timer loaded after this
  # update, and can return 1 when disabling a timer with an in-flight
  # probe. Continue to the explicit unit cleanup and container stop; those
  # operations determine whether the managed service actually stopped.
  podman update --health-interval=disable "$name" >/dev/null || true
  # Podman does not terminate the ID with a newline. A line read would
  # exit nonzero under errexit before the graceful stop below.
  container_id="$(cat "$cidfile")"
  [[ "$container_id" =~ ^[0-9a-f]{64}$ ]] || {
    echo "invalid ${name} container ID" >&2
    exit 1
  }
  for unit_type in timer service; do
    while read -r unit _; do
      [ -n "$unit" ] || continue
      systemctl stop "$unit" || true
      if [ "$unit_type" = service ]; then
        systemctl reset-failed "$unit" || true
      fi
    done < <(
      systemctl list-units \
        --all --plain --no-legend "$container_id-*.$unit_type"
    )
  done
fi
# Allow OpenPost's 10-second drain deadline to finish before Podman kills it.
podman stop --ignore --time=30 --cidfile="$cidfile"
