#!/usr/bin/env bash
# End-to-end celery deadlink pipeline test on D1581 VaultDrive.
# Bypasses HTTP admin auth (no known password) by calling start_job() in-process,
# exactly like scripts/auto_deadlink_cron.py does.
#
# NOTE: this WRITES to pan_resource.resources (last_checked / link_status).
#       That is the intended production behaviour of the pipeline.
set -uo pipefail
PASS=0; FAIL=0
ok(){ printf '  [PASS] %s\n' "$1"; PASS=$((PASS+1)); }
no(){ printf '  [FAIL] %s\n' "$1"; FAIL=$((FAIL+1)); }

state(){ docker exec resource_web python3 -c "
import os,sys,json
sys.path.insert(0,'/app')
os.environ.setdefault('REDIS_HOST','resource_web_redis')
from services.deadlink_queue import get_state
s=get_state()
print(json.dumps({k:s.get(k) for k in ['running','extracting','extract_done','scanned','extracted','queued','jobs','results','pending','alive','dead','unknown','error','written','celery_extract','celery_check','celery_write','workers']}, default=str))
" 2>/dev/null | tail -1; }
field(){ printf '%s' "$1" | python3 -c "
import sys,json
try: v=json.load(sys.stdin).get('$2',0)
except Exception: v=0
if v is True: v=1
elif v is False: v=0
print(v if not isinstance(v,(dict,list)) else 0)
" 2>/dev/null; }
qllen(){ docker exec resource_web_redis redis-cli LLEN "$1" 2>/dev/null | tr -d '\r'; }

echo "== 1. baseline =="
B=$(state); echo "  $B"
# JSON booleans are lowercase true/false
if [ "$(field "$B" running)" = "0" ]; then ok "pipeline idle before start"; else no "pipeline already running before start"; fi

echo
echo "== 2. trigger start_job (same call path as auto_deadlink_cron.py) =="
OUT=$(docker exec resource_web python3 -c "
import os,sys,json
sys.path.insert(0,'/app')
os.environ.setdefault('REDIS_HOST','resource_web_redis')
from services.deadlink_tasks import start_job
r = start_job(source_filter='', rescan_alive=False, stale_days=30)
print(json.dumps({k:r.get(k) for k in ['running','engine','source_filter','rescan_alive']}, default=str))
" 2>&1 | tail -1)
echo "  $OUT"
printf '%s' "$OUT" | grep -q '"engine": "celery"' && ok "engine=celery (not local fallback)" || no "engine not celery: $OUT"
printf '%s' "$OUT" | grep -q '"running": true'     && ok "start_job set running=true"      || no "start_job did not set running"

echo
echo "== 3. poll until extract produces work (60s) =="
SEEN_EXTRACT=0; SEEN_CHECK=0; SEEN_WRITE=0
for i in $(seq 1 12); do
  sleep 5
  S=$(state); echo "[t=$((i*5))s] $S"
  e=$(field "$S" extracted); j=$(field "$S" jobs)
  [ "${e:-0}" -gt 0 ] && [ "$SEEN_EXTRACT" = "0" ] && { SEEN_EXTRACT=1; ok "extract stage produced $e links"; }
  [ "${j:-0}" -gt 0 ] && [ "$SEEN_CHECK" = "0" ] && { SEEN_CHECK=1; ok "check queue received $j jobs"; }
  # write stage = resources rows updated in DB recently
  W=$(docker exec resource_db mysql -uroot -presource_db_2026 -N -B -e \
      "select count(*) from pan_resource.resources where last_checked > DATE_SUB(NOW(), INTERVAL 20 MINUTE);" 2>/dev/null | tail -1)
  if [ "${W:-0}" -gt 0 ] && [ "$SEEN_WRITE" = "0" ]; then
    SEEN_WRITE=1; ok "write stage persisted $W rows to MySQL"
  fi
  [ "$SEEN_EXTRACT" = "1" ] && [ "$SEEN_CHECK" = "1" ] && [ "$SEEN_WRITE" = "1" ] && { echo "  -> all 3 stages observed"; break; }
done
[ "$SEEN_EXTRACT" = "1" ] || no "extract stage produced nothing in 60s"
[ "$SEEN_CHECK"   = "1" ] || no "check stage received nothing in 60s"
[ "$SEEN_WRITE"   = "1" ] || no "write stage persisted nothing in 60s"

echo
echo "== 3b. stop the job (bounded test: must not leave an 8-hour scan running) =="
docker exec resource_web python3 -c "
import os,sys,json
sys.path.insert(0,'/app'); os.environ.setdefault('REDIS_HOST','resource_web_redis')
from services.deadlink_tasks import stop_job
r=stop_job(); print('stop_job -> running=%s written=%s' % (r.get('running'), r.get('written')))
" 2>&1 | tail -2
sleep 10
for q in extract check write; do
  l=$(qllen "deadlink.$q")
  [ "${l:-1}" -eq 0 ] && ok "queue deadlink.$q drained after stop" || no "queue deadlink.$q still has $l items"
done

echo
echo "== 4. celery worker logs (all 3 task types executed) =="
for t in "extract:deadlink.extract" "check:deadlink.check_batch" "write:deadlink.write_batch"; do
  w=${t%%:*}; task=${t##*:}
  n=$(docker logs "resource_web-deadlink-celery-$w-1" --tail 200 2>&1 | grep -c "$task")
  [ "${n:-0}" -gt 0 ] && ok "worker $w executed $task ($n log lines)" || no "worker $w never ran $task"
done

echo
echo "== 5. DB write-through evidence =="
docker exec resource_db mysql -uroot -presource_db_2026 -e "
select link_status, count(*) c from pan_resource.resources where last_checked > DATE_SUB(NOW(), INTERVAL 20 MINUTE) group by link_status;" 2>&1 | grep -v Warning

echo
echo "== 6. all 3 celery workers alive =="
for w in extract check write; do
  st=$(docker inspect -f '{{.State.Status}}' "resource_web-deadlink-celery-$w-1" 2>/dev/null)
  [ "$st" = "running" ] && ok "celery-$w running" || no "celery-$w state=$st"
done

echo
echo "RESULT: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
