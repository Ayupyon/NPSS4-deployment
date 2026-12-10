#!/usr/bin/env bash
set -euo pipefail
umask 022
export LC_ALL=C

exec python3 "$(dirname -- "$0")/assets-watcher.py"
