# Set NASA's Astronomy Picture of the Day as the desktop wallpaper.
#
# The APOD API now returns the NASA logo, so this reads the image link from
# the science.nasa.gov page. Video days have no image: the current wallpaper
# stays and the run succeeds. Images live in a cache with a stable `current`
# link; each keeps its dated name so macOS does not reuse a cached picture.

cache_dir="${XDG_CACHE_HOME:-$HOME/.cache}/apod-wallpaper"
images_dir="$cache_dir/images"
keep=7
page_url="https://science.nasa.gov/apod/"
image_pattern='(?:src|href)="\Khttps://assets\.science\.nasa\.gov/\S+?/apod/apod/\d{4}/\w+/\S+?\.(?:jpe?g|png)'

log() {
  printf '[%s] apod-wallpaper: %s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$*"
}

set_wallpaper() {
  local image=$1
  case "$(uname -s)" in
    Darwin)
      # NSWorkspace runs in-process, so no Automation permission is needed.
      # The lock screen follows the desktop picture.
      /usr/bin/osascript -l JavaScript - "$image" <<'JXA'
ObjC.import('AppKit');
function run(argv) {
  const url = $.NSURL.fileURLWithPath(argv[0]);
  const workspace = $.NSWorkspace.sharedWorkspace;
  const screens = $.NSScreen.screens;
  for (let i = 0; i < screens.count; i++) {
    if (!workspace.setDesktopImageURLForScreenOptionsError(url, screens.objectAtIndex(i), $({}), null)) {
      throw new Error('could not set the picture on screen ' + i);
    }
  }
}
JXA
      ;;
    *)
      # Outside a graphical session the next session start shows `current`.
      if ! awww query >/dev/null 2>&1; then
        log "awww-daemon is not running; the next session will show $image"
        return 0
      fi
      awww img --transition-type fade "$image"
      ;;
  esac
}

mkdir -p "$images_dir"

page=$(curl --fail --silent --show-error --location --max-time 60 \
  --retry 5 --retry-delay 10 --retry-all-errors "$page_url")

image_url=$(grep -m 1 -oP "$image_pattern" <<<"$page" | head -n 1 || true)
if [[ -z $image_url ]]; then
  log "no image on today's page (probably a video); keeping the current wallpaper"
  exit 0
fi

# Name the file after the APOD year, month and image name, for example
# 2026-december-BeaverMoon_Keolin_3200.jpg.
if [[ ! $image_url =~ /apod/apod/([0-9]{4})/([a-z]+)/([A-Za-z0-9._-]+)$ ]]; then
  log "unexpected image URL: $image_url"
  exit 1
fi
name="${BASH_REMATCH[1]}-${BASH_REMATCH[2]}-${BASH_REMATCH[3]}"
target="$images_dir/$name"

if [[ ! -s $target ]]; then
  download=$(mktemp "$images_dir/.download.XXXXXX")
  trap 'rm -f "$download"' EXIT
  curl --fail --silent --show-error --location --max-time 300 \
    --retry 3 --retry-delay 10 --retry-all-errors --output "$download" "$image_url"

  # A 200 response can still be an HTML error page.
  mime=$(file --brief --mime-type "$download")
  case "$mime" in
    image/jpeg | image/png) ;;
    *)
      log "download from $image_url is $mime, not an image; keeping the current wallpaper"
      exit 1
      ;;
  esac
  chmod 644 "$download"
  mv "$download" "$target"
  log "downloaded $image_url"
fi

touch "$target"
ln -sfn "images/$name" "$cache_dir/current"
set_wallpaper "$target"
log "wallpaper set to $name"

# Keep the newest images; `current` is always the newest after the touch.
find "$images_dir" -maxdepth 1 -type f ! -name '.*' -printf '%T@ %p\n' |
  sort -rn | tail -n +$((keep + 1)) | cut -d ' ' -f 2- |
  while IFS= read -r old; do
    rm -f -- "$old"
  done
