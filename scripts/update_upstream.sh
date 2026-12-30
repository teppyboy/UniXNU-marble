#!/usr/bin/env bash
set -euo pipefail
device=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
workspace=$(python3 -B "$device/scripts/marble_workspace.py")
exec "$workspace/tools/marble-build/venv/bin/python" "$device/scripts/update_upstream.py" "$@"
