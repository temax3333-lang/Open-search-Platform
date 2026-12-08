# Monthly Log Archive to MinIO — Design & Runbook (DRAFT)

**Goal:** indices older than 30 days are snapshotted to MinIO (192.0.2.11:8121), named by month/year, then deleted locally — automatic, recurring.

**Status:** Design approved-in-principle; **blocked on snapshot repository credentials** (see `Snapshot_Repository_Proposal.md`).

---

## 1. How it works

```
prod-app-logs-YYYY.MM.DD indices age past 30 days
        │
        ▼  monthly archive job (cron/systemd timer on 192.0.2.10)
┌─────────────────────────────────────────────────────┐
│ 1. Find expired indices (name date < today-30d)      │
│ 2. Snapshot them → repo `acme-s3-repo`               │
│    snapshot name: acme-logs-YYYY-MM                  │
│ 3. Wait for state=SUCCESS                            │
│ 4. Delete the local indices                          │
│ 5. Log result to /var/log/opensearch-archive.log     │
└─────────────────────────────────────────────────────┘
        │
        ▼
MinIO bucket acme-os-snapshots/acme-prod-logs/
  └── acme-logs-2026-08/   ← August's expired logs
  └── acme-logs-2026-09/   ...
  └── acme-logs-2026-10/   ...
```

**Naming:** `acme-logs-2026-11` = all indices that expired during November 2026. One snapshot per month per run; if the job runs weekly it appends nothing new (snapshot names must be unique — job skips if name exists, or uses `-w1` suffix).

## 2. Prerequisites (must be done first)

1. **Snapshot repository registered** — from `Snapshot_Repository_Proposal.md`:
   - MinIO bucket `acme-os-snapshots` created
   - Service account keys issued
   - Repo `acme-s3-repo` registered + credentials in keystore
   - Manual test snapshot verified SUCCESS
2. ~~**Retention decision**~~ — **30 days CONFIRMED by bank 2026-11-28**

## 3. The archive script

`/opt/opensearch-archive/monthly-archive.sh` (runs as `user` with sudo-free curl to API, or as `opensearch` user):

```bash
#!/usr/bin/env bash
# Acme OpenSearch — monthly log archive to MinIO snapshot repo
# Runs via cron/systemd timer. Archives prod-app-logs-* indices older than RETENTION_DAYS.
set -euo pipefail

OS="https://192.0.2.10:8113"
AUTH="admin:${OS_ADMIN_PASS}"          # from /etc/opensearch-archive/env (chmod 600)
REPO="acme-s3-repo"
RETENTION_DAYS=30
LOG=/var/log/opensearch-archive.log
CUTOFF=$(date -d "-${RETENTION_DAYS} days" +%Y.%m.%d)
MONTH=$(date +%Y-%m)
SNAP="acme-logs-${MONTH}"

say() { echo "$(date -Is) $*" | tee -a "$LOG"; }

# 1. Find expired daily indices (name contains date < cutoff)
EXPIRED=$(curl -sk -u "$AUTH" "$OS/_cat/indices/prod-app-logs-*?h=index" \
  | awk -v c="$CUTOFF" '{ split($1,a,"."); d=a[3]a[2]a[1];
      gsub(/[^0-9]/,"",d); if (d+0 < c+0) print $1 }')

[ -z "$EXPIRED" ] && { say "No expired indices"; exit 0; }
say "Expired indices: $(echo "$EXPIRED" | wc -l)"

# 2. Snapshot (skip if this month's snapshot already exists)
EXISTING=$(curl -sk -u "$AUTH" "$OS/_snapshot/$REPO/$SNAP" | python3 -c \
  "import json,sys; print(json.load(sys.stdin).get('snapshots',[{}])[0].get('snapshot',''))" 2>/dev/null || true)
if [ "$EXISTING" = "$SNAP" ]; then
  say "Snapshot $SNAP already exists — will only delete"
else
  # Build indices list JSON
  IDX_JSON=$(echo "$EXPIRED" | python3 -c "import sys,json; print(json.dumps([l.strip() for l in sys.stdin if l.strip()]))")
  curl -sk -u "$AUTH" -XPUT "$OS/_snapshot/$REPO/$SNAP?wait_for_completion=true" \
    -H 'Content-Type: application/json' \
    -d "{\"indices\": $IDX_JSON, \"include_global_state\": false}" \
    | tee -a "$LOG" | grep -q '"state"[ :]*"SUCCESS"' \
    || { say "SNAPSHOT FAILED — indices NOT deleted"; exit 1; }
  say "Snapshot $SNAP SUCCESS"
fi

# 3. Delete local indices (only after snapshot success/exists)
for idx in $EXPIRED; do
  curl -sk -u "$AUTH" -XDELETE "$OS/$idx" >> "$LOG" 2>&1 \
    && say "Deleted $idx" || say "FAILED delete $idx"
done
say "Archive run complete"
```

**Env file** `/etc/opensearch-archive/env` (root:root, 600):
```
OS_ADMIN_PASS=<admin-password>
```

## 4. Scheduling — pick one

**Option A — systemd timer on 192.0.2.10 (recommended):**

```ini
# /etc/systemd/system/opensearch-archive.service
[Unit]
Description=OpenSearch monthly log archive to MinIO
After=network-online.target opensearch.service

[Service]
Type=oneshot
ExecStart=/opt/opensearch-archive/monthly-archive.sh
User=user
```

```ini
# /etc/systemd/system/opensearch-archive.timer
[Unit]
Description=Run archive monthly on the 1st at 02:00

[Timer]
OnCalendar=monthly
Persistent=true

[Install]
WantedBy=timers.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now opensearch-archive.timer
systemctl list-timers opensearch-archive.timer   # verify
```

**Option B — cron:** `0 2 1 * * /opt/opensearch-archive/monthly-archive.sh` in `user`'s crontab.

**Option C — k8s CronJob** (if you want it in the cluster instead): image with curl+jq, env secrets, schedule `0 2 1 * *`. More moving parts; only if VM-level scheduling is undesirable.

## 5. Restore procedure (when bank asks for old logs)

```bash
# List available archives
curl -sk -u $AUTH "$OS/_snapshot/acme-s3-repo/_all?pretty"

# Restore a month's logs under a temp name (does NOT overwrite live indices)
curl -sk -u $AUTH -XPOST \
  "$OS/_snapshot/acme-s3-repo/acme-logs-2026-08/_restore?wait_for_completion=true" \
  -H 'Content-Type: application/json' \
  -d '{
    "indices": "prod-app-logs-*",
    "rename_pattern": "prod-app-logs-(.+)",
    "rename_replacement": "archive-prod-app-logs-$1",
    "include_global_state": false
  }'
# Then query archive-prod-app-logs-* like normal indices
```

## 6. Interaction with ISM retention proposal

Two options — pick one, don't run both:

| Approach | Mechanism | Pros | Cons |
|---|---|---|---|
| **This doc (cron archive)** | Script snapshots→deletes at 30d | Month/year naming, explicit control, works today | Custom script to maintain |
| `ISM_Retention_Proposal.md` | ISM auto-delete at `<D>`d | Native, no script | No month/year naming, no archive copy |

**Recommended hybrid:** use this archive script for `prod-app-logs-*` (the 550MB/day bulk), and use ISM delete transitions for span/service-map indices (smaller, debug data — archive not needed, or archive quarterly).

## 7. Open questions for bank/vendor

- ~~Confirm 30-day hot retention~~ — **CONFIRMED 30 days 2026-11-28**
- MinIO S3 credentials (from storage team — blocks everything)
- MinIO bucket lifecycle: should archived snapshots themselves expire (e.g., 1 year)? Add bucket expiration rule if yes
- Restore SLA: how fast must old logs be retrievable?
