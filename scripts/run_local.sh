#!/usr/bin/env bash
# 本地（非 Docker）启动值班页：
#   DATABASE_URL=postgresql://postgres@127.0.0.1:5439/release_duty \
#   GUNICORN_BIN=/tmp/gsb/venv/bin/gunicorn bash scripts/run_local.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

export DATABASE_URL="${DATABASE_URL:-postgresql://postgres@127.0.0.1:5432/release_duty}"
export WEB_HOST="${WEB_HOST:-127.0.0.1}"
export WEB_PORT="${WEB_PORT:-8000}"

GUNICORN="${GUNICORN_BIN:-gunicorn}"
exec "$GUNICORN" --bind "${WEB_HOST}:${WEB_PORT}" --workers 2 --threads 4 \
  --timeout 60 --access-logfile - --error-logfile - wsgi:app
