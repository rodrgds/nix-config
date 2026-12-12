#!/usr/bin/env bash
# Anti-AFK mouse jiggler, toggled by a Hyprland bind.
# While on, every 3-8 s it turns the view a random amount with a smooth,
# eased motion, sometimes glancing back. Movement goes through one dotool
# process (relative uinput motion), so it works in games with pointer lock.

set -u

state_file="${XDG_RUNTIME_DIR:-/tmp}/rgo-jiggle.pid"

running_pid() {
  local pid
  pid=$(head -n 1 "$state_file" 2>/dev/null) || return 1
  [[ ${pid:-} =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null || return 1
  printf '%s' "$pid"
}

rand() { # rand MIN MAX
  printf '%s' $(($1 + RANDOM % ($2 - $1 + 1)))
}

# Ease-in-out sweep of DX,DY split over a random number of steps.
sweep() {
  local dx=$1 dy=$2 steps i prev_x=0 prev_y=0 x y t
  steps=$(rand 18 40)
  for ((i = 1; i <= steps; i++)); do
    # smoothstep in fixed point: t = i/steps, s = 3t^2 - 2t^3 (scaled by 1000)
    t=$((i * 1000 / steps))
    s=$(((3 * t * t * 1000 - 2 * t * t * t) / 1000000))
    x=$((dx * s / 1000 + $(rand -1 1)))
    y=$((dy * s / 1000 + $(rand -1 1)))
    ((i == steps)) && x=$dx y=$dy
    printf 'mousemove %d %d\n' $((x - prev_x)) $((y - prev_y))
    prev_x=$x prev_y=$y
    sleep "0.$(printf %03d "$(rand 8 18)")"
  done
}

jiggle_loop() {
  sleep 1 # let dotool register its virtual device
  while :; do
    sleep "$(rand 3 7).$(rand 0 9)"
    local dx dy sign
    sign=$((RANDOM % 2 ? 1 : -1))
    dx=$((sign * $(rand 40 400)))
    dy=$(rand -40 40)
    sweep "$dx" "$dy"
    if ((RANDOM % 3 == 0)); then # glance back part of the way
      sleep "0.$(rand 2 9)"
      sweep $((-dx * $(rand 40 100) / 100)) $((-dy / 2))
    fi
  done
}

notify() {
  command -v notify-send >/dev/null 2>&1 && notify-send -a "Jiggle" "$@"
}

if pid=$(running_pid); then
  kill -- "-$pid" 2>/dev/null || kill "$pid" 2>/dev/null
  rm -f "$state_file"
  notify "Jiggle off"
else
  setsid bash -c "$(declare -f rand sweep jiggle_loop); jiggle_loop | dotool" \
    </dev/null >/dev/null 2>&1 &
  printf '%s\n' "$!" >"$state_file"
  notify "Jiggle on" "Ctrl+Super+K to stop"
fi
