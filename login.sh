#!/usr/bin/env bash
# Run with: bash <plugin_root>/login.sh --alias main --account your@email.com
set -euo pipefail
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
exec python3 "${SCRIPT_DIR}/ohmycannjudge_cli.py" login --captcha-display file "$@"
