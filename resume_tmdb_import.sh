#!/usr/bin/env bash
# Resume TMDB import only (phase 2), reusing an existing titles file.
# Usage: resume_tmdb_import.sh /tmp/tmdb_titles_YYYYMMDD_HHMMSS.json
set -euo pipefail

PROJECT_DIR="/vol2/1000/docker/resource_web"
cd "$PROJECT_DIR"

if [[ -f .env ]]; then
  set -a
  source .env
  set +a
fi

if [[ "${DB_HOST:-}" == "resource_db" ]]; then
  export DB_HOST="127.0.0.1"
  export DB_PORT="3307"
fi

export TMDB_API_KEY DB_PASSWORD DB_HOST DB_PORT DB_USER DB_NAME SEARCH_API

TITLES_FILE="${1:?usage: $0 /tmp/tmdb_titles_*.json}"
exec python3 -u "$PROJECT_DIR/tmdb_import_v4.py" "$TITLES_FILE" 2>&1 | tee -a /tmp/tmdb_workflow.log
