#!/usr/bin/env bash
set -e
platform_dir="$(cd -- "$(dirname -- "$0")" && pwd)"
cd "$platform_dir"
if command -v python3.11 >/dev/null 2>&1; then
  exec python3.11 run.py "$@"
fi
if command -v python3 >/dev/null 2>&1; then
  exec python3 run.py "$@"
fi
exec python run.py "$@"
