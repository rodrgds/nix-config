#!/usr/bin/env bash
set -euo pipefail
script="$(dirname "$0")/stop-container.sh"
fixture="$(mktemp -d)"
trap 'rm -rf "$fixture"' EXIT

podman() {
  case "$1" in
    container) return 0 ;;
    update) return 1 ;; # A probe may still be running.
    stop) echo "$*" ;;
    *) return 125 ;;
  esac
}
systemctl() {
  if [[ "$1" == list-units && "$4" == --no-legend ]]; then
    echo "${5/\*/probe} loaded"
  else
    echo "$*"
  fi
}
export -f podman systemctl

id=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
# Podman writes exactly 64 bytes, without a line terminator.
printf '%s' "$id" > "$fixture/ctr-id"
bash "$script" openpost-worker "$fixture/ctr-id" > "$fixture/actions"
diff -u - "$fixture/actions" <<ACTIONS
stop $id-probe.timer
stop $id-probe.service
reset-failed $id-probe.service
stop --ignore --time=30 --cidfile=$fixture/ctr-id
ACTIONS
printf 'bad-id' > "$fixture/ctr-id"
if bash "$script" openpost-worker "$fixture/ctr-id" > "$fixture/actions" 2>/dev/null; then
  exit 1
fi
test ! -s "$fixture/actions"
