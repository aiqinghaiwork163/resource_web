#!/usr/bin/env bash
# TMDB import watchdog: 等 PID $1 退出后, 把验收凭据写入 /tmp/tmdb_final_report.txt
IMPORT_PID="$1"
REPORT=/tmp/tmdb_final_report.txt
LOG=/tmp/tmdb_workflow.log

while kill -0 "$IMPORT_PID" 2>/dev/null; do
  sleep 60
done

{
  echo "=== TMDB 工作流最终验收凭据 $(date '+%F %T') ==="
  echo "--- 进度文件 ---"
  cat /tmp/tmdb_import_progress.json 2>/dev/null; echo
  echo "--- 导入进程退出码: $(wait "$IMPORT_PID" 2>/dev/null; echo $?) ---"
  echo "--- workflow.log 尾部 ---"
  tail -30 "$LOG"
  echo "--- 导入日志尾部 ---"
  tail -30 "$LOG.import" 2>/dev/null
} > "$REPORT" 2>&1
