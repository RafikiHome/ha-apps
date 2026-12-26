#!/usr/bin/env sh
# Core Journal Log Counter v26.12.26a - container entry command (init: false, Docker --init off).
set -eu
exec python3 -u /app/counter.py
