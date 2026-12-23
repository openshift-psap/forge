#!/usr/bin/env bash
set -euo pipefail

FORGE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

if ! command -v uv >/dev/null 2>&1; then
  if ! command -v python3 >/dev/null 2>&1; then
    echo "Python 3 is required to bootstrap uv." >&2
    exit 2
  fi
  python3 -m pip install --user --disable-pip-version-check "uv==0.9.26"
  USER_BIN="$(python3 -m site --user-base)/bin"
  export PATH="${USER_BIN}:${PATH}"
fi

if ! uv sync --project "${FORGE_ROOT}" --python 3.11 --extra dev --frozen; then
  echo "Isolated environment setup failed; inspect uv's error above." >&2
  exit 2
fi

exec "${FORGE_ROOT}/.venv/bin/python" \
  "${FORGE_ROOT}/projects/agentic_performance_lab/orchestration/ci.py" \
  "$@"
