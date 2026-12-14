#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
export GOVEASE_STORAGE_MODE=local
export GOVEASE_AUTH_MODE=local
if [ -f .venv/Scripts/python.exe ]; then
  PY="$(pwd)/.venv/Scripts/python.exe"
elif [ -f .venv/bin/python ]; then
  PY="$(pwd)/.venv/bin/python"
else
  echo "Create the project virtual environment and install web-ui/requirements.txt first." >&2
  exit 1
fi
cd web-ui
exec "$PY" -m streamlit run admin_app.py --server.address 127.0.0.1 --server.port 8502
