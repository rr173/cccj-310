#!/usr/bin/env bash
# Local launcher: dependencies live in .vendor (pip install --target).
set -euo pipefail
cd "$(dirname "$0")"
export PYTHONPATH="$PWD/.vendor${PYTHONPATH:+:$PYTHONPATH}"
export ROUTER_DB="${ROUTER_DB:-$PWD/router.db}"
exec python3 -m uvicorn app.main:app --host 127.0.0.1 --port "${PORT:-8080}" "$@"
