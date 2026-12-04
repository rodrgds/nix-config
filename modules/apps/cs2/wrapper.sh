#!/usr/bin/env bash

# Run CS2 directly through Xwayland, without a nested compositor.
export SDL_VIDEO_DRIVER=x11
unset SDL_WINDOW_FULLSCREEN
exec "$@"
