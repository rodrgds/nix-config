#!/usr/bin/env bash
set -euo pipefail

destination=${1:-}
source_url=${2:-https://launcher-public-service-prod06.ol.epicgames.com/launcher/api/installer/download/EpicGamesLauncher-x86_64.AppImage}

if [[ $destination != /* || $# -gt 2 ]]; then
  echo "Usage: epic-games-bootstrap /absolute/image/path [source-url]" >&2
  exit 2
fi

check_destination() {
  if [[ -L $destination || ( -e $destination && ! -f $destination ) ]]; then
    echo "Cannot install to AppImage destination: $destination" >&2
    exit 1
  fi
  if [[ -f $destination && -x $destination ]]; then
    exit 0
  fi
}

check_destination
mkdir -p -- "$(dirname -- "$destination")"
exec 9>>"$destination.lock"
flock -x 9
check_destination

temporary=$(mktemp -- "$destination.download.XXXXXX")
trap 'rm -f -- "$temporary"' EXIT

curl --disable --fail --location --connect-timeout 10 --max-time 300 --retry 2 \
  --output "$temporary" --url "$source_url"

# Type 2 AppImages have an ELF signature and an AppImage marker at byte 8.
header_bytes=$(od -An -v -tx1 -N11 -- "$temporary")
read -r -a header <<< "$header_bytes"
if [[ ${header[*]:0:4} != "7f 45 4c 46" || ${header[*]:8} != "41 49 02" ]]; then
  echo "Epic Games Launcher download is an invalid AppImage" >&2
  exit 1
fi

chmod u+x -- "$temporary"
check_destination
mv -fT -- "$temporary" "$destination"
