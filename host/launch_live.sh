#!/usr/bin/env bash
# Launch the neurband live 8-channel EMG & IMU + Typing (CTC) app at http://127.0.0.1:8765
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [[ -x "$REPO_ROOT/.venv/bin/python3" ]]; then
  PY="$REPO_ROOT/.venv/bin/python3"
elif [[ -x "$HOME/zephyr-work/.venv/bin/python3" ]]; then
  PY="$HOME/zephyr-work/.venv/bin/python3"
else
  PY="$(command -v python3)"
fi
exec "$PY" "$REPO_ROOT/host/neurband_live.py" "$@"
