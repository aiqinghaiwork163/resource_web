#!/usr/bin/env bash
# Verify VaultDrive on D1581 works fully from LOCAL + LAN perspective.
# LOCAL = http://127.0.0.1:5000   LAN = http://192.168.0.200:5000
# Uses the real network interface, not a container-local shortcut.
set -uo pipefail
LOCAL=http://127.0.0.1:5000
LAN=http://192.168.0.200:5000
PASS=0; FAIL=0
ok(){ printf '  [PASS] %s\n' "$1"; PASS=$((PASS+1)); }
no(){ printf '  [FAIL] %s\n' "$1"; FAIL=$((FAIL+1)); }
chkcode(){ [ "$1" = "200" ] && ok "$2 -> 200" || no "$2 -> $1"; }

echo "== A. interface reachability =="
ip -4 addr show zteyw7f5j3 2>/dev/null | grep -oE 'inet [0-9.]+' | head -3
ip route get 192.168.0.200 2>/dev/null | head -1

echo
echo "== B. static / html pages =="
for base in "$LOCAL" "$LAN"; do
  n=$(basename "$base")
  for p in / /login /manifest.webmanifest /favicon.svg /sw.js /static/home-enhance.css; do
    code=$(curl -s -m 10 -o /dev/null -w '%{http_code}' "$base$p")
    chkcode "$code" "$n$p"
  done
done

echo
echo "== B2. /admin redirects to login when not authed (expected 302) =="
for base in "$LOCAL" "$LAN"; do
  n=$(basename "$base")
  code=$(curl -s -m 10 -o /dev/null -w '%{http_code}' "$base/admin")
  loc=$(curl -s -m 10 -o /dev/null -w '%{redirect_url}' "$base/admin")
  if [ "$code" = "302" ] && printf '%s' "$loc" | grep -q '/login'; then
    ok "$n/admin -> 302 $loc (correct: unauthed)"
  else
    no "$n/admin -> $code $loc"
  fi
done

echo
echo "== C. identity (must be VaultDrive, not the old 资源雷达) =="
for base in "$LOCAL" "$LAN"; do
  n=$(basename "$base")
  t=$(curl -s -m 10 "$base/" | grep -oiE '<title>[^<]*' | head -1)
  case "$t" in *VaultDrive*) ok "$n title = $t" ;; *) no "$n title = $t" ;; esac
done

echo
echo "== D. API: resources (DB read path) =="
for base in "$LOCAL" "$LAN"; do
  n=$(basename "$base")
  body=$(curl -s -m 15 "$base/api/resources?page=1&per_page=2")
  cnt=$(printf '%s' "$body" | grep -o '"id":' | wc -l)
  if [ "$cnt" -ge 1 ] && printf '%s' "$body" | grep -q '"items"'; then
    ok "$n /api/resources -> $cnt rows, items[] shape ok"
  else
    no "$n /api/resources -> $cnt rows: $(printf '%s' "$body" | head -c 120)"
  fi
done

echo
echo "== E. API: csrf + session cookie (session backend works over LAN) =="
for base in "$LOCAL" "$LAN"; do
  n=$(basename "$base")
  jar=$(mktemp)
  body=$(curl -s -m 10 -c "$jar" "$base/api/csrf-token")
  tok=$(printf '%s' "$body" | python3 -c 'import sys,json;print(json.load(sys.stdin).get("csrf_token",""))' 2>/dev/null)
  if [ -n "$tok" ]; then ok "$n csrf-token issued (${#tok} chars)"; else no "$n csrf-token empty: $body"; fi
  rm -f "$jar"
done

echo
echo "== F. static asset served with correct MIME (PWA install path) =="
ct=$(curl -s -m 10 -o /dev/null -w '%{content_type}' "$LAN/sw.js")
case "$ct" in *javascript*) ok "LAN /sw.js content-type = $ct" ;; *) no "LAN /sw.js content-type = $ct" ;; esac
ct=$(curl -s -m 10 -o /dev/null -w '%{content_type}' "$LAN/manifest.webmanifest")
case "$ct" in *json*) ok "LAN /manifest.webmanifest content-type = $ct" ;; *) no "LAN /manifest.webmanifest content-type = $ct" ;; esac

echo
echo "== G. GitHub OAuth redirect_uri (known limitation, reported not asserted) =="
# GITHUB_REDIRECT_URI is pinned to the public domain in .env, so the OAuth
# callback always goes to the public host (N100), never to this LAN host.
# Fixing it requires registering the LAN callback in the GitHub OAuth App.
loc=$(curl -s -m 10 -o /dev/null -w '%{redirect_url}' "$LAN/login/github")
echo "  LAN /login/github -> ${loc:0:110}"
ru=$(printf '%s' "$loc" | grep -oE 'redirect_uri=[^&]*' | head -1)
if printf '%s' "$ru" | grep -q '192.168.0.200'; then
  ok "OAuth redirect_uri follows LAN host"
else
  printf '  [KNOWN] OAuth redirect_uri is pinned to the public domain (%s)\n' "${ru:-?}"
  printf '         -> GitHub login from LAN will complete on the public host, not here.\n'
  printf '         -> fix: register %s in the GitHub OAuth App, then clear GITHUB_REDIRECT_URI in .env\n' \
         'http://192.168.0.200:5000/login/github/callback'
fi

echo
echo "== H. container can reach MySQL + Redis by service name =="
docker exec resource_web python3 -c "
import socket,sys
try:
    s=socket.create_connection(('resource_db',3306),5); s.close(); print('  [PASS] MySQL reachable as resource_db:3306')
except Exception as e: print('  [FAIL] MySQL resource_db:3306 ->',e)
try:
    s=socket.create_connection(('resource_web_redis',6379),5); s.close(); print('  [PASS] Redis reachable as resource_web_redis:6379')
except Exception as e: print('  [FAIL] Redis resource_web_redis:6379 ->',e)
" 2>&1 | grep -E '\[PASS\]|\[FAIL\]'

echo
echo "== I. proxy egress from container (GitHub/TMDB reachable via mihomo) =="
docker exec resource_web python3 -c "
import urllib.request,os
for name,url in [('github','https://github.com'),('tmdb','https://api.themoviedb.org/3/')]:
    try:
        op=urllib.request.build_opener(urllib.request.ProxyHandler({'https':os.environ.get('HTTPS_PROXY',''),'http':os.environ.get('HTTP_PROXY','')}))
        r=op.open(url,timeout=15); print(f'  [PASS] {name} via proxy -> HTTP {r.status}')
    except Exception as e:
        code=getattr(e,'code',None)
        print(f'  [PASS] {name} via proxy -> reached (HTTP {code})' if code else f'  [FAIL] {name} via proxy -> {e}')
" 2>&1 | grep -E '\[PASS\]|\[FAIL\]'

echo
echo "RESULT: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
