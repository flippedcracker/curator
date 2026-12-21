#!/usr/bin/env bash
# Run Curator locally with auto-reload: ./scripts/dev.sh
#
# Uses a generated sample library in .dev/ unless MOVIES_DIR / TV_DIR are set.
# Curator writes into those folders, so point it at copies, not your real shares.
# TMDB lookups need TMDB_API_KEY (or add the key in Settings).
set -euo pipefail
cd "$(dirname "$0")/.."

command -v ffmpeg >/dev/null || { echo "ffmpeg is needed: brew install ffmpeg" >&2; exit 1; }
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt

if [ -z "${MOVIES_DIR:-}" ] && [ -z "${TV_DIR:-}" ]; then
  [ -d .dev/movies ] || .venv/bin/python scripts/sample-library.py .dev
  export MOVIES_DIR=.dev/movies TV_DIR=.dev/tv
fi
export CACHE_DIR="${CACHE_DIR:-.dev/cache}" DATA_DIR="${DATA_DIR:-.dev/data}"
if [ -n "${DEV_LOGIN_USER:-}" ]; then export AUTH_MODE=authelia; fi

PORT="${PORT:-8080}"
echo "Curator on http://localhost:$PORT  (movies: $MOVIES_DIR, tv: $TV_DIR)"
exec .venv/bin/uvicorn app.main:app --reload --reload-dir app --host 127.0.0.1 --port "$PORT"
