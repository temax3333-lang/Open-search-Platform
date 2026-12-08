#!/usr/bin/env bash
# Acme OpenSearch - weekly log archive to MinIO snapshot repo
# Archives prod-app-logs-* indices older than RETENTION_DAYS
# Snapshot name is unique per run (acme-logs-YYYY-MM-DD-HHMM) so every
# expired index is always captured before deletion.
set -euo pipefail

ENV_FILE="${OS_ARCHIVE_ENV:-$HOME/.opensearch-archive.env}"
# shellcheck disable=SC1090
[ -f "$ENV_FILE" ] && . "$ENV_FILE"

OS="${OS_URL:-https://192.0.2.10:8113}"
AUTH="${OS_ADMIN_USER:-admin}:${OS_ADMIN_PASS:?OS_ADMIN_PASS not set}"
REPO="${OS_REPO:-acme-s3-repo}"
RETENTION_DAYS="${RETENTION_DAYS:-30}"
INDEX_PATTERN="${INDEX_PATTERN:-prod-app-logs-*}"
LOG="${LOG:-$HOME/opensearch-archive.log}"
CUTOFF=$(date -d "-${RETENTION_DAYS} days" +%Y.%m.%d)
SNAP="acme-logs-$(date +%Y-%m-%d-%H%M)"

say() { echo "$(date -Is) $*" >> "$LOG"; }

command -v curl >/dev/null || { echo "curl missing"; exit 1; }
command -v python3 >/dev/null || { echo "python3 missing"; exit 1; }

# 1. Find expired daily indices (date in name < cutoff)
EXPIRED=$(curl -sk -u "$AUTH" "$OS/_cat/indices/$INDEX_PATTERN?h=index" \
  | awk -v c="$CUTOFF" '{ n=$1; sub(/.*-/,"",n); gsub(/\./,"",n);
      if (n+0 < c+0) print $1 }')

if [ -z "$EXPIRED" ]; then
  say "No expired indices (cutoff $CUTOFF)"
  exit 0
fi
COUNT=$(echo "$EXPIRED" | wc -l)
say "Expired indices: $COUNT (cutoff $CUTOFF)"

# 2. Snapshot expired indices - unique name per run, always created fresh
IDX_JSON=$(echo "$EXPIRED" | python3 -c "import sys,json; print(json.dumps([l.strip() for l in sys.stdin if l.strip()]))")
RESULT=$(curl -sk -u "$AUTH" -XPUT "$OS/_snapshot/$REPO/$SNAP?wait_for_completion=true" \
  -H 'Content-Type: application/json' \
  -d "{\"indices\": $IDX_JSON, \"include_global_state\": false, \"ignore_unavailable\": true}")
STATE=$(echo "$RESULT" | python3 -c "import json,sys
try: print(json.load(sys.stdin).get('snapshot',{}).get('state',''))
except Exception: print('PARSE_ERROR')" 2>/dev/null || echo "PARSE_ERROR")
if [ "$STATE" != "SUCCESS" ]; then
  say "SNAPSHOT $SNAP FAILED (state=$STATE) - indices NOT deleted"
  echo "$RESULT" | tail -c 2000 >> "$LOG"
  exit 1
fi

# 2b. Safety: verify every expired index is actually inside the successful snapshot
SNAPIDX=$(echo "$RESULT" | python3 -c "import json,sys
try: print('\n'.join(json.load(sys.stdin).get('snapshot',{}).get('indices',[])))
except Exception: print('')" 2>/dev/null)
MISSING=$(comm -23 <(echo "$EXPIRED" | sort) <(echo "$SNAPIDX" | sort))
if [ -n "$MISSING" ]; then
  say "SNAPSHOT $SNAP SUCCESS but MISSING indices - NOT deleting: $MISSING"
  exit 1
fi
say "Snapshot $SNAP SUCCESS ($COUNT indices verified in snapshot)"

# 3. Delete local indices only after snapshot success
FAILED=0
for idx in $EXPIRED; do
  CODE=$(curl -sk -o /dev/null -w "%{http_code}" -u "$AUTH" -XDELETE "$OS/$idx")
  if [ "$CODE" = "200" ]; then say "Deleted $idx"; else say "FAILED delete $idx (HTTP $CODE)"; FAILED=1; fi
done
say "Archive run complete (failed=$FAILED)"
[ "$FAILED" = "0" ]
