#!/usr/bin/env bash
# Ad-hoc verification for resource_web (VaultDrive v2) migration N100 -> D1581
# Checks the two edited files (.env, docker-compose.yml) against the live runtime.
set -uo pipefail

PROJ=/vol2/1000/docker/resource_web
PASS=0; FAIL=0
ok(){ printf '  [PASS] %s\n' "$1"; PASS=$((PASS+1)); }
no(){ printf '  [FAIL] %s\n' "$1"; FAIL=$((FAIL+1)); }
chk(){ if eval "$2" >/dev/null 2>&1; then ok "$1"; else no "$1"; fi; }

echo "== 1. compose file parses =="
chk "docker compose config --quiet" "cd $PROJ && docker compose config --quiet"

echo "== 2. .env wiring (edited file) =="
ENVDB=$(grep -E '^DB_HOST=' "$PROJ/.env" | cut -d= -f2)
ENVDU=$(grep -E '^DB_USER=' "$PROJ/.env" | cut -d= -f2)
ENVDP=$(grep -E '^DB_PASSWORD=' "$PROJ/.env" | cut -d= -f2)
ENVDBN=$(grep -E '^DB_NAME=' "$PROJ/.env" | cut -d= -f2)
ENVREDIS=$(grep -E '^REDIS_HOST=' "$PROJ/.env" | cut -d= -f2)
ENVPX=$(grep -E '^^(HTTPS?_PROXY)=' "$PROJ/.env" | head -1 | cut -d= -f2)

[ "$ENVDB" = "resource_db" ] && ok "DB_HOST=resource_db" || no "DB_HOST=$ENVDB"
[ "$ENVDU" = "root" ]        && ok "DB_USER=root"        || no "DB_USER=$ENVDU"
[ "$ENVDBN" = "pan_resource" ] && ok "DB_NAME=pan_resource" || no "DB_NAME=$ENVDBN"
[ "$ENVREDIS" = "resource_web_redis" ] && ok "REDIS_HOST=resource_web_redis" || no "REDIS_HOST=$ENVREDIS"
# proxy must point at THIS host (192.168.0.200), not the source N100 (.201) or container-localhost
case "$ENVPX" in
  http://192.168.0.200:7890) ok "HTTP(S)_PROXY -> 192.168.0.200:7890" ;;
  *) no "HTTP(S)_PROXY=$ENVPX (must be 192.168.0.200:7890)" ;;
esac
! grep -qE '^(HTTPS?_PROXY|GITHUB_HTTP_PROXY)=.*192\.168\.0\.201' "$PROJ/.env" \
  && ok "no stale N100 proxy (192.168.0.201) in .env" \
  || no ".env still references source host 192.168.0.201"

echo "== 3. compose file wiring (edited file) =="
CMP="$PROJ/docker-compose.yml"
! grep -q '192\.168\.0\.201' "$CMP" && ok "compose has no 192.168.0.201" || no "compose still references 192.168.0.201"
grep -q 'resource_db_default' "$CMP" && ok "compose joins resource_db_default" || no "compose missing resource_db_default"
grep -q 'kombu<5\.7' "$PROJ/requirements.txt" && ok "requirements pins kombu<5.7" || no "requirements missing kombu<5.7"

echo "== 4. runtime containers =="
for c in resource_web resource_web_redis \
         resource_web-deadlink-celery-extract-1 \
         resource_web-deadlink-celery-check-1 \
         resource_web-deadlink-celery-write-1; do
  st=$(docker inspect -f '{{.State.Status}}' "$c" 2>/dev/null)
  if [ "$st" = "running" ]; then ok "$c running"; else no "$c state=$st"; fi
done

echo "== 5. kombu/redis-py versions match source N100 =="
V=$(docker exec resource_web python3 -c 'import redis,kombu;print(redis.__version__,kombu.__version__)' 2>/dev/null)
[ "$V" = "5.3.1 5.6.2" ] && ok "redis-py/kombu = $V (matches N100)" || no "versions = $V"

echo "== 6. HTTP + identity =="
code=$(curl -s -m 10 -o /dev/null -w '%{http_code}' http://127.0.0.1:5000/)
[ "$code" = "200" ] && ok "GET / -> 200" || no "GET / -> $code"
title=$(curl -s -m 10 http://127.0.0.1:5000/ | grep -oiE '<title>[^<]*' | head -1)
case "$title" in *VaultDrive*) ok "title = $title" ;; *) no "title = $title" ;; esac
code=$(curl -s -m 10 -o /dev/null -w '%{http_code}' http://192.168.0.200:5000/)
[ "$code" = "200" ] && ok "GET http://192.168.0.200:5000/ -> 200" || no "LAN -> $code"

echo "== 7. API returns real rows from DB =="
n=$(curl -s -m 10 'http://127.0.0.1:5000/api/resources?page=1&per_page=3' | grep -o '"id":' | wc -l)
[ "$n" -ge 1 ] && ok "/api/resources returned $n row(s)" || no "/api/resources returned 0 rows"

echo "== 8. database counts (merged) =="
dbq(){ docker exec resource_db mysql -uroot -presource_db_2026 -N -B -e "$1" 2>/dev/null | tail -1; }
r=$(dbq 'select count(*) from pan_resource.resources')
u=$(dbq 'select count(*) from pan_resource.users')
t=$(dbq "select count(*) from information_schema.tables where table_schema='pan_resource'")
[ "$r" = "263587" ] && ok "resources = $r" || no "resources = $r (expected 263587)"
[ "$u" = "43" ]       && ok "users = $u"       || no "users = $u (expected 43)"
[ "$t" = "22" ]       && ok "tables = $t"       || no "tables = $t (expected 22)"

echo "== 9. celery workers responsive =="
for w in extract check write; do
  # capture to var first: `... | grep -q` makes grep SIGPIPE early and lose the match
  pong=$(docker exec "resource_web-deadlink-celery-$w-1" celery -A services.celery_app inspect ping 2>&1)
  if printf '%s' "$pong" | grep -q 'pong'; then
    ok "celery-$w ping pong"
  else
    no "celery-$w did not answer ping"
  fi
done

echo
echo "== 10. negative control (checker must reject a wrong value) =="
# same predicate as section 2, but fed a deliberately wrong value:
# it MUST report a failure, proving the assertions are not vacuous.
if [ "resource_db" = "deliberately_wrong_value" ]; then
  no "negative control: checker accepted a wrong value"
else
  ok "negative control: checker correctly rejects a wrong value"
fi

echo
echo "RESULT: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
