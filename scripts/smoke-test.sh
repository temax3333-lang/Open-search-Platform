#!/usr/bin/env bash
# smoke-test.sh — end-to-end health check for the observability search app.
# Run on the VM or any host that can reach 192.0.2.10.
# Exit 0 = all checks passed, 1 = at least one failure.

set -u
PASS=0; FAIL=0

check() { # name, url, expect_http, expect_grep(optional)
  local name="$1" url="$2" want="$3" pat="${4:-}"
  local out code body
  body=$(curl -sk -m 30 -o /tmp/smoke_body -w "%{http_code}" "$url")
  code="$body"; body=$(cat /tmp/smoke_body 2>/dev/null)
  if [ "$code" != "$want" ]; then
    echo "FAIL  $name  ($url)  HTTP $code, want $want"; FAIL=$((FAIL+1)); return
  fi
  if [ -n "$pat" ] && ! grep -q "$pat" <<<"$body"; then
    echo "FAIL  $name  ($url)  missing '$pat'"; FAIL=$((FAIL+1)); return
  fi
  echo "PASS  $name"; PASS=$((PASS+1))
}

BASE443="https://192.0.2.10"
BASE8088="http://192.0.2.10:8088"
TID="3b14a23f292193fae24b4457f1e01521"   # known MB internal-transfer trace
PHONE="09XXXXXXX"                        # known test phone (6 txns, all OK)
ACCT="0011XXXXXXXXXX"                   # known failed-transfer account

# --- core app on :443 (unified entry point) ---
check "443 health"            "$BASE443/health"                                   200 "OK"
check "443 search UI"         "$BASE443/"                                         200 "Observability Search"
check "443 help"              "$BASE443/help"                                     200 "Keywords explained"
check "443 journey form"      "$BASE443/journey"                                 200 "journey"
check "443 journey phone"     "$BASE443/journey?phone=$PHONE&time=now-48h"        200 "Customer journey"
check "443 journey account"   "$BASE443/journey?account=$ACCT&time=now-4d"        200 "Customer journey"
check "443 trace waterfall"   "$BASE443/trace/$TID"                               200 "Trace view"
check "443 trace verdict"     "$BASE443/trace/$TID"                               200 "TRANSACTION"
check "443 spans csv export"  "$BASE443/trace/$TID?export=spans.csv"              200 "traceId,spanId"
check "443 logs csv export"   "$BASE443/trace/$TID?export=logs.csv"               200 "time,level,service"
check "443 all json export"   "$BASE443/trace/$TID?export=all.json"               200 '"traceId"'
check "443 endpoint->txns"    "$BASE443/search?mode=endpoint&endpoint=wallet-balance&exact=1&time=now-24h" 200 "Matching transactions"
check "443 multi-route picker" "$BASE443/search?mode=endpoint&endpoint=balance&time=now-24h"               200 "matching endpoints"
check "443 suggest"           "$BASE443/suggest?q=balance&time=now-24h"           200 "route"

# --- Dashboards proxy on :443 ---
check "443 dashboards login"  "$BASE443/app/login"                                200 "login"

# --- direct instances still up (fallbacks) ---
check "8088 health"           "$BASE8088/health"                                  200 "OK"
check "8088 journey"          "$BASE8088/journey?phone=$PHONE&time=now-48h"       200 "Customer journey"
check "8088 export csv"       "$BASE8088/trace/$TID?export=spans.csv"             200 "traceId,spanId"

echo "----------------------------------------"
echo "PASS: $PASS   FAIL: $FAIL"
[ "$FAIL" -eq 0 ]
