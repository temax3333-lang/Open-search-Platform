#!/bin/bash
# redis-acl-enforce.sh — phased Redis auth enforcement for Acme Bank
#
# TOPOLOGY (verified 2026-12-04):
#   .30 — standalone :5268 MASTER + cluster :6110/:6111
#   .31 — standalone :5268 REPLICA + cluster :6110/:6111
#   .32 — cluster :6110/:6111 ONLY (no standalone)
#
# CURRENT STATE: 'redis_app' user already exists + persisted in configs
# (someone ran Phase 1). 'default' still open = anonymous still allowed.
#
# Phases:
#   verify   — show connected users per instance (safe, run anytime)
#   enforce  — disable anonymous 'default' user (BREAKS unauthed apps — window only)
#   rollback — re-enable anonymous instantly (30s fix)
#   persist  — rewrite config files on LOCAL host (run on .30/.31/.32 with sudo)
#
# NOTE: 'add' phase removed — redis_app already exists everywhere.
# If you ever need to recreate it: see 'persist' output / ACL SETUSER redis_app ...
#
# Usage:
#   ./redis-acl-enforce.sh verify [--cluster]
#   ./redis-acl-enforce.sh enforce [--cluster]     (asks YES confirm)
#   ./redis-acl-enforce.sh rollback [--cluster]
#   sudo ./redis-acl-enforce.sh persist            (on each redis host)

set -euo pipefail

APPUSER="redis_app"
# standalone exists ONLY on .30 (master) + .31 (replica) — .32 has none
STANDALONE=("192.0.2.30:5268" "10.0.0.1:5268")
CLUSTER=("192.0.2.30:6110" "192.0.2.30:6111" \
         "10.0.0.1:6110" "10.0.0.1:6111" \
         "10.0.0.1:6110" "10.0.0.1:6111")

PHASE=""
INCLUDE_CLUSTER=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    verify|enforce|rollback|persist) PHASE="$1"; shift;;
    --cluster) INCLUDE_CLUSTER=1; shift;;
    *) echo "unknown arg: $1"; exit 1;;
  esac
done

[[ -z "$PHASE" ]] && { echo "phase required: verify|enforce|rollback|persist [--cluster]"; exit 1; }

rcli() { redis-cli -h "$1" -p "$2" "${@:3}"; }

targets() {
  if [[ $INCLUDE_CLUSTER -eq 1 ]]; then
    printf '%s\n' "${STANDALONE[@]}" "${CLUSTER[@]}"
  else
    printf '%s\n' "${STANDALONE[@]}"
  fi
}

echo "=== Phase: $PHASE ==="
echo "Targets: $(targets | tr '\n' ' ')"
[[ $INCLUDE_CLUSTER -eq 1 ]] && echo "(including cluster nodes on .30/.31/.32)"
echo

case "$PHASE" in

verify)
  # Show user= breakdown per instance — watch redis_app grow, default shrink
  for t in $(targets); do
    h=${t%:*}; p=${t#*:}
    echo "--- $t"
    rcli "$h" "$p" client list | grep -o 'user=[^ ]*' | sort | uniq -c || echo "  (no clients)"
  done
  echo
  echo "Migrated = user=$APPUSER | Still anonymous = user=default"
  ;;

enforce)
  # Kill anonymous — BREAKS apps without creds. Maintenance window only.
  echo ">>> ENFORCEMENT — anonymous 'default' user will be disabled <<<"
  read -p "Type YES to continue: " confirm
  [[ "$confirm" != "YES" ]] && { echo "aborted"; exit 1; }
  for t in $(targets); do
    h=${t%:*}; p=${t#*:}
    echo "--- $t"
    rcli "$h" "$p" ACL SETUSER default off || true
    rcli "$h" "$p" ping 2>&1 | head -1 || true
  done
  echo
  echo "DONE — anonymous blocked on: $(targets | tr '\n' ' ')"
  echo "Apps must authenticate as user=$APPUSER."
  echo "Rollback: ./redis-acl-enforce.sh rollback [--cluster]"
  ;;

rollback)
  # Instant undo: re-enable anonymous
  for t in $(targets); do
    h=${t%:*}; p=${t#*:}
    echo "--- $t"
    rcli "$h" "$p" ACL SETUSER default on nopass '~*' '&*' +@all || true
    rcli "$h" "$p" ping
  done
  echo "DONE — anonymous access restored."
  ;;

persist)
  # Rewrite config on LOCAL host — run on .30, .31, .32 as root
  # Ensures 'default off' survives restart (runtime ACL changes don't persist)
  echo "Host: $(hostname)"
  FOUND=0
  for c in /etc/redis/standalone-5268.conf /etc/redis/cluster/6110/redis.conf /etc/redis/cluster/6111/redis.conf; do
    [ -f "$c" ] || continue
    FOUND=1
    echo "--- $c"
    # ensure 'default off' line exists (keep redis_app line untouched)
    if grep -q "^user default on nopass" "$c"; then
      sed -i 's/^user default on nopass/user default off/' "$c"
      echo "  default -> off"
    elif grep -q "^user default off" "$c"; then
      echo "  already off"
    else
      echo "user default off" >> "$c"
      echo "  added 'user default off'"
    fi
  done
  [[ $FOUND -eq 0 ]] && { echo "ERROR: no redis config found — not a redis host?"; exit 1; }
  echo
  echo "DONE. Restart services in maintenance window to load:"
  echo "  systemctl restart redis-standalone redis-cluster@6110 redis-cluster@6111"
  ;;

esac
