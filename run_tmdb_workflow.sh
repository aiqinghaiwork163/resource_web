#!/usr/bin/env bash
# TMDB Workflow v5 - 增加超时和重试
set -euo pipefail

PROJECT_DIR="/vol2/1000/docker/resource_web"
cd "$PROJECT_DIR"

# Load .env
if [[ -f .env ]]; then
  set -a
  source .env
  set +a
fi

# Host-side fix: docker-compose service name -> host port mapping
if [[ "${DB_HOST:-}" == "resource_db" ]]; then
  echo "[$(date '+%H:%M:%S')] Host-side DB fix: resource_db -> 127.0.0.1:3307" >> /tmp/tmdb_workflow.log
  export DB_HOST="127.0.0.1"
  export DB_PORT="3307"
fi

export TMDB_API_KEY DB_PASSWORD DB_HOST DB_PORT DB_USER DB_NAME SEARCH_API SEARCH_API_2 SEARCH_API_3

LOG=/tmp/tmdb_workflow.log
LOCK=/tmp/tmdb_workflow.lock

# Single-instance lock: concurrent runs fight over the same progress file,
# DB rows and log file, which orphans processes and corrupts progress.
exec 9>"$LOCK"
if ! flock -n 9; then
  echo "[$(date '+%H:%M:%S')] ABORT: another TMDB workflow instance is already running (lock: $LOCK)" >> "$LOG"
  echo "已有工作流在运行，本次跳过。" >&2
  exit 3
fi

echo "[$(date '+%H:%M:%S')] Starting TMDB workflow v5" > "$LOG"

# Phase 1: Collect titles (使用v5版本，带重试)
echo "[$(date '+%H:%M:%S')] Phase 1: Collecting titles (v5 with retry)..." >> "$LOG"
python3 -u "$PROJECT_DIR/tmdb_collect_v5.py" 2>&1 | tee -a "$LOG" | tail -10

# Find latest titles file
TITLES_FILE=$(ls -t /tmp/tmdb_titles_*.json 2>/dev/null | head -1)
if [[ -z "$TITLES_FILE" ]]; then
  echo "[$(date '+%H:%M:%S')] ERROR: No titles file found" >> "$LOG"
  exit 1
fi
echo "[$(date '+%H:%M:%S')] Phase 2: Importing from $TITLES_FILE" >> "$LOG"

# Phase 2: Import (后台跑，最多等 90 分钟，避免 cron 3600s 硬超时误杀)
python3 -u "$PROJECT_DIR/tmdb_import_v4.py" "$TITLES_FILE" > "$LOG.import" 2>&1 &
IMPORT_PID=$!
for _ in $(seq 1 1080); do
  kill -0 "$IMPORT_PID" 2>/dev/null || break
  sleep 5
done
if kill -0 "$IMPORT_PID" 2>/dev/null; then
  echo "[$(date '+%H:%M:%S')] WARN: import still running after 90m, leaving PID $IMPORT_PID to finish" >> "$LOG"
else
  wait "$IMPORT_PID" 2>/dev/null || echo "[$(date '+%H:%M:%S')] import exited non-zero" >> "$LOG"
fi
tail -15 "$LOG.import" >> "$LOG"

echo "[$(date '+%H:%M:%S')] Workflow complete" >> "$LOG"
