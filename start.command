#!/bin/bash
set -e
platform_dir="$(cd -- "$(dirname -- "$0")" && pwd)"
cd "$platform_dir"
exec bash start.sh "$@"
