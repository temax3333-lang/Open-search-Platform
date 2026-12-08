# OpenSearch Changes Log — Acme Bank

Record of all changes made to the `acme-prod-logs` cluster. Every entry lists what was changed, the exact commands, verification output, and rollback steps.

---

## 2026-11-27 — Replica shards set to 0 (cluster YELLOW → GREEN)

**Reason:** Single-node cluster cannot allocate replica shards (`number_of_replicas: 1` everywhere → 86 unassigned shards → permanent yellow status). Decision: accept single-node for pilot; replicas set to 0.

**Performed by:** team (approved by observability lead)
**Cluster:** `acme-prod-logs` @ 192.0.2.10:8113 — OpenSearch 3.6.0

### What changed

**A. Existing indices — `number_of_replicas: 1 → 0`**

```bash
OS="https://192.0.2.10:8113"; AUTH="admin:<password>"

for pat in "prod-app-logs-*" "otel-v1-apm-span-*" "otel-v2-apm-service-map-*" \
           "top_queries-*" "otel-v1-apm-service-map*" ".opendistro-ism-*"; do
  curl -sk -u $AUTH -XPUT "$OS/$pat/_settings" \
    -H 'Content-Type: application/json' \
    -d '{"index.number_of_replicas": 0}'
done
```

Note: `PUT /_all/_settings` is blocked by FGAC for `admin` (403) — per-pattern updates were used instead.

**B. Index templates updated** (so new indices inherit `replicas: 0`):

| Template | Type | Covers |
|---|---|---|
| `standard-application-platform-logs` | composable (`_index_template`) | `prod-app-logs-*` |
| `otel-v1-apm-span-index-template` | legacy (`_template`) | `otel-v1-apm-span-*` |
| `otel-v2-apm-service-map-index-template` | legacy | `otel-v2-apm-service-map-*` |
| `otel-v1-apm-service-map-index-template` | legacy | `otel-v1-apm-service-map` |
| `single-node-replicas-0` | legacy — **NEW** | `.opendistro-ism-managed-index-history-*`, `top_queries-*` |

New template created:

```bash
curl -sk -u $AUTH -XPUT "$OS/_template/single-node-replicas-0" \
  -H 'Content-Type: application/json' -d '{
    "index_patterns": [".opendistro-ism-managed-index-history-*", "top_queries-*"],
    "order": 1000,
    "settings": {"index": {"number_of_replicas": 0}}
  }'
```

Template updates preserved existing settings (ISM rollover aliases, aliases, mappings) — only `index.number_of_replicas: 0` was injected.

### Verification

Before: `"status": "yellow"`, 104 active / 86 unassigned shards
After:

```json
{
  "status": "green",
  "number_of_nodes": 1,
  "active_shards": 104,
  "unassigned_shards": 0,
  "active_shards_percent_as_number": 100.0
}
```

### Caveats / follow-ups

- **No redundancy gained** — green now means "no unassigned shards," not "data is safe." Single node = single point of failure; no snapshots configured yet (see `Snapshot_Repository_Proposal.md`).
- **`top_queries-*` uses `auto_expand_replicas: 0-2`** — plugin-managed; resolves to 0 on one node and will auto-expand if a second node is added.
- **When node 2 is added:** revisit and set `number_of_replicas: 1` on data indices for real HA, then remove/adjust `single-node-replicas-0` template priority as needed.
- **ISM history indices** (`.opendistro-ism-managed-index-history-*`) are plugin-created daily; the new template covers them, but verify after the next rollover that no new yellow appears.

### Rollback

```bash
# Restore replicas (will return cluster to yellow on single node)
for pat in "prod-app-logs-*" "otel-v1-apm-span-*" "otel-v2-apm-service-map-*" \
           "top_queries-*" ".opendistro-ism-*"; do
  curl -sk -u $AUTH -XPUT "$OS/$pat/_settings" \
    -H 'Content-Type: application/json' \
    -d '{"index.number_of_replicas": 1}'
done
# Delete the added template
curl -sk -u $AUTH -XDELETE "$OS/_template/single-node-replicas-0"
# Restore original template bodies (remove number_of_replicas from settings)
```

---

## Change log (template)

| Date | Change | Approved by | Verified |
|---|---|---|---|
| 2026-11-27 | Replicas → 0 on all indices + 5 templates updated | Observability lead | ✅ green, 0 unassigned |
| 2026-11-28 | Read-only audits + documentation (NO cluster changes) | — | ✅ |
| 2026-11-28 | MinIO bucket+user; repository-s3 plugin; repo registered; archive timer deployed | Observability lead | ✅ verified end-to-end |

---

## 2026-11-28 — Security audit & app documentation (read-only, no cluster changes)

**Type:** Investigation + documentation only. Zero mutations to cluster, host configs, or indices.

### What was done

1. **FGAC security audit** — read `/opt/opensearch-security-staging/prepared/security/*.yml` on 192.0.2.10 (security REST API requires client-cert auth; staged YAML is the source used to build `.opendistro_security`).
   - **Result:** `Acme_OpenSearch_Security_FGAC.md`
   - Users confirmed: `admin`, `user`→`logs_viewer`, `kibanaserver`, `dp_writer`→`ingest_writer`
   - **Findings:** `ingest_writer` over-privileged (can write ISM policies + index templates); audit.yml enabled but no `security-auditlog-*` indices found

2. **Custom app documentation** — analyzed `/opt/observability-search/app.py` (105KB) + systemd unit + env file.
   - **Result:** `Observability_Search_App.md`
   - App = developer trace↔log correlation UI on :8088, GET-only, uses `user` (viewer) creds via systemd credential
   - Author footer: "Developed by nhxttx"; iteration backups Nov 7–13

3. **Improvement plan updated** — `OpenSearch_Improvement_Plan.md` §5 checkboxes ticked; 2 new sub-tasks added (narrow `ingest_writer`, verify audit indices)

### Files created

- `Acme_OpenSearch_Security_FGAC.md`
- `Observability_Search_App.md`
- `OpenSearch_Runbook.md` (ops runbook — current state)
- `OpenSearch_Improvement_Plan.md` (forward plan — separated per user request)

### Cluster state at end of day

Unchanged from 2026-11-27: `green`, 1 node, 104 active shards, 0 unassigned, ~20 GB indices.

---

## 2026-11-28 (PM) — Snapshot repository setup (IN PROGRESS — pending restart approval)

**Type:** Infrastructure change — MinIO + OpenSearch plugin install. **OpenSearch service NOT yet restarted; plugin installed but not loaded.**

### What was done

**A. MinIO (192.0.2.11:8121) — via `mc` client**

- Created bucket `acme-os-snapshots` (dedicated to OS snapshots; existing buckets `bank`, `db-backup`, `log-archive`, `longhorn-backup`, `bulk-payment-files` untouched)
- Created service account `os-snapshot` with custom policy `os-snapshot-rw` = `s3:*` on `arn:aws:s3:::acme-os-snapshots*` only — cannot touch other buckets
- Credentials stored in password vault / this log intentionally omits secret values

**B. OpenSearch host (192.0.2.10) — repository-s3 plugin**

- Discovery: `repository type [s3] does not exist` — plugin was never installed by the vendor
- Host has **no internet access** → plugin could not be fetched on-box
- Downloaded `repository-s3-3.6.0.zip` (35 MB) from `artifacts.opensearch.org/releases/plugins/repository-s3/3.6.0/` on admin workstation, SCP'd to `/opt/opensearch/opensearch-3.6.0/repository-s3.zip`
- Installed: `sudo -u opensearch bin/opensearch-plugin install --batch file:///opt/opensearch/opensearch-3.6.0/repository-s3.zip` → `Installed repository-s3 with folder name repository-s3`
- Verified plugin dir now contains `repository-s3`

**C. Repo registration — attempted, deferred**

- `PUT /_snapshot/acme-s3-repo` (type s3, endpoint `192.0.2.11`, protocol http, bucket `acme-os-snapshots`, dedicated access/secret key) → `repository type [s3] does not exist` (expected — plugin not loaded until restart)

### Pending (awaiting user approval)

1. ~~**Restart `opensearch.service`**~~ ✅ DONE — see completion entry below
2. Re-run repo registration → verify `GET /_snapshot/acme-s3-repo` returns settings — ✅ DONE
3. Test snapshot (small index) → verify SUCCESS + object visible in MinIO bucket — ✅ DONE (`test-2026-11-28` on `top_queries-*`, SUCCESS, then deleted)
4. Deploy archive script `/opt/opensearch-archive/monthly-archive.sh` + timer — ✅ DONE (weekly timer, monthly snapshot naming)
5. Move S3 keys from repo settings into opensearch keystore — ✅ DONE (keys in keystore as `s3.client.default.*`; repo settings carry NO credentials)

---

## 2026-11-28 (PM) — Snapshot pipeline COMPLETED ✅

**Approved by:** observability lead ("now do it the next steps")

### Steps executed

1. **Restart #1** — loaded repository-s3 plugin. Cluster green in ~50s.
2. **Repo registration attempt** — failed: `access_key`/`secret_key` rejected as insecure settings (correctly — plaintext creds not allowed in repo settings).
3. **Keystore migration** — added `s3.client.default.access_key` + `s3.client.default.secret_key` to `opensearch.keystore` via `opensearch-keystore add --stdin`.
   - ⚠️ **Incident:** first attempt added `${s3.client.default.*}` placeholder lines to `opensearch.yml` → `Circular placeholder reference` → crash loop (~5 min). Fixed by removing the yml lines — keystore secure settings are auto-loaded, no yml reference needed.
4. **Restart #2** — after yml fix. Cluster green in ~40s.
5. **Repo registered clean** — `acme-s3-repo`, type s3, endpoint `192.0.2.11:8121`, bucket `acme-os-snapshots`, region `us-east-1`, **no credentials in repo settings** (keystore-backed).
   - Iterated through 3 config fixes: insecure-creds rejection → missing `region` → port 80 vs 8121.
6. **`_verify` SUCCESS** + test snapshot `test-2026-11-28` (indices `top_queries-*`) → `"state": "SUCCESS"`; MinIO bucket confirmed receiving data (`index-1`, `index.latest` objects). Test snapshot deleted after verification.
7. **Archive automation deployed:**
   - `/opt/opensearch-archive/monthly-archive.sh` (user-owned, 755)
   - `~/.opensearch-archive.env` (chmod 600 — admin password for API)
   - `/etc/systemd/system/opensearch-archive.service` + `.timer` — **weekly** `OnCalendar=Sun *-*-* 02:00` (weekly chosen over monthly so the 30-day boundary is caught promptly; snapshot still named `acme-logs-YYYY-MM`)
   - Manual dry run: `exit=0`, logged "No expired indices (cutoff 2026.10.29)" — correct, oldest index is 2026-11-07, first expiry ~Dec 7
   - Log: `~/opensearch-archive.log`

### Final state

- Snapshot repo `acme-s3-repo` → MinIO `acme-os-snapshots` on 192.0.2.11:8121 — **WORKING, verified end-to-end**
- Credentials in OpenSearch keystore (not in repo settings, not in yml)
- Archive job armed — first real archive expected ~Dec 7+ (when indices pass 30 days)
- Cluster: green, 1 node, rep=0, healthy after 2 restarts

### Rollback

- Timer: `sudo systemctl disable --now opensearch-archive.timer`
- Script: `sudo rm -rf /opt/opensearch-archive`
- Repo: `DELETE /_snapshot/acme-s3-repo` + `opensearch-keystore remove s3.client.default.access_key s3.client.default.secret_key` + restart
- Plugin: `opensearch-plugin remove repository-s3` + restart
- MinIO: remove user/policy/bucket (empty of real data)

### Files created/updated today

- `Monthly_Archive_Proposal.md` — monthly snapshot→delete archive design (month/year naming, systemd timer, restore procedure)
- `ISM_Retention_Proposal.md` — ISM retention payloads (approval-ready, placeholders `<D>`/`<S>` pending bank)
- `alerting-documentation.md`, `backup-restore-procedures.md` — vendor docs reconciled with verified-state banners
- `acme-production-architecture.md` — verified-values addendum
- `OpenSearch_Improvement_Plan.md` — items 5/6 status updated

### Rollback

- Plugin: `sudo -u opensearch bin/opensearch-plugin remove repository-s3` + restart
- MinIO: `mc admin user remove local os-snapshot`; `mc rb --force local/acme-os-snapshots` (bucket empty — nothing snapshotted yet)
- Repo: not yet registered — nothing to undo on cluster

### Cluster state

Unchanged: `green`, 1 node, 104 shards, rep=0, ~20 GB. Plugin install does not affect running service until restart.

---

## 2026-11-28 (evening) — Temporary Telegram alerting deployed (k8s CronJob)

**Approved by:** observability lead. **Type:** new workload in `monitoring` ns — no existing resources modified.

### What was deployed

| Resource | Detail |
|---|---|
| `Secret/opensearch-alerts` (ns `monitoring`) | `os-pass`, `tg-token`, `tg-chat` — Opaque, not in manifest |
| `ConfigMap/opensearch-alert-check-script` | `check.sh` — health/disk/span checks + Telegram notify |
| `CronJob/opensearch-alert-check` | `*/5 * * * *`, Forbid, image `registry.example.com/mirror/redis:7-alpine` (internal mirror — docker.io pulls flaky), **nodeSelector pinned to `k8s-node-01`** |

### Checks (every 5 min)

1. **M1** `GET /_cluster/health` → alert if unreachable or status ≠ green
2. **M2** `GET /_nodes/stats/fs` → alert ≥80% disk, CRIT ≥90%
3. **M3** latest `otel-v1-apm-span-*` `startTime` → alert if newest span >20 min old (pipeline dead)

Alerts → `api.telegram.org/bot<token>/sendMessage` → chat `XXXXXXXXXX` (@acmeobservabilitybot, temporary until bank provides real channel).

### Key findings during deployment

- **Egress is per-node filtered:** only worker `k8s-node-01` (192.0.2.25) reaches api.telegram.org; .24/.26/masters/.38/.39 all fail (000). CronJob pinned via nodeSelector — **if wo2 drains, alerts pause** (documented limitation).
- Pod network ≠ host network — pod egress works where host egress fails.
- `curlimages/curl` image pull from docker.io flaky → switched to internal mirror `registry.example.com/mirror/redis:7-alpine` (already cached).
- Telegram POST verified end-to-end (test message delivered, message_id 15).

### Verified

- Scheduled run `opensearch-alert-check-29931305` → Complete in 4s
- Manual test jobs `os-alert-test-2/3` → Complete on wo2
- Telegram delivery confirmed (bot replied ok:true)

### Ops commands

```bash
# on master 192.0.2.21
sudo KUBECONFIG=/etc/rancher/rke2/rke2.yaml /var/lib/rancher/rke2/bin/kubectl \
  -n monitoring get cronjob,pods,jobs | grep opensearch-alert
# trigger manual run:
sudo ... kubectl create job --from=cronjob/opensearch-alert-check <name> -n monitoring
# disable:
sudo ... kubectl delete cronjob opensearch-alert-check -n monitoring
```

### Rollback

`kubectl delete cronjob opensearch-alert-check configmap opensearch-alert-check-script secret opensearch-alerts -n monitoring` — fully self-contained, nothing else touched.

### Fix applied same evening — TLS false-positive

First scheduled runs fired `[CRIT] UNREACHABLE` — root cause: pod `wget` rejected OpenSearch's internal-CA TLS cert → empty response → false unreachable. OpenSearch was healthy the whole time.

**Fix:** added `--no-check-certificate` to all wget calls + fixed literal `\n` in messages (now real newlines). ConfigMap `opensearch-alert-check-script` updated; manual test `os-alert-test-4` → Complete 4s, no alert (correct).

**Follow-up (low priority):** mount Acme CA cert into pod instead of `--no-check-certificate` when bank channel arrives.

### Fix applied 2026-11-30 — yellow recurrence + alert spam

**Root cause of yellow:** ISM plugin creates `.opendistro-ism-managed-index-history-YYYY.MM.DD-NNNNNN` indices **daily with `number_of_replicas: 1` hardcoded** — overrides index templates (verified: only `single-node-replicas-0` template matches, yet indices still got rep=1). Two indices from 11.28/11.29 → 2 unassigned replica shards → yellow → CronJob alerted every 5 min = 300+ Telegram messages.

**Fixes applied:**

1. **Immediate:** `PUT .opendistro-ism-managed-index-history-*/_settings {"index.number_of_replicas":0}` → cluster **green** (113/113 shards)
2. **Self-heal in alert script:** on non-green, auto-sets `replicas=0` on unassigned replicas of `.opendistro-ism-managed-index-history-*` indices only, re-checks, sends `[INFO] Auto-healed` message. Other unassigned shards still alert normally.
3. **Alert throttling:** state file on wo2 hostPath `/var/lib/opensearch-alert-state` (dir created, 777) — same alert content re-sends at most every **4h**; state resets when healthy. New/different alerts still fire immediately.
4. CronJob now mounts hostPath `/state`; ConfigMap script updated.

**Verified:** `os-alert-test-5` → Complete 3s, no alert.

**Remaining (needs restart approval):** durable fix = `index.number_of_replicas: 0` in `opensearch.yml` — cluster-level default rejected via API (`not recognized` in 3.6). Until then, self-heal covers the daily ISM history index.

### Durable fix applied 2026-11-30 — NO restart needed

User approved adding default-replicas=0; investigation found `cluster.default_number_of_replicas` is a **dynamic cluster setting** — setting it in `opensearch.yml` is silently ignored (upstream bug opensearch-project/OpenSearch#20389). Applied via API instead:

```bash
PUT /_cluster/settings
{"persistent":{"cluster.default_number_of_replicas":"0"}}
```

**Verified:** test index `replicas-test-001` auto-created with `number_of_replicas: "0"` → deleted; cluster green, 0 unassigned. All future indices (incl. daily ISM history) now default to 0 replicas. Self-heal remains as safety net.

---

## 2026-11-30 — ISM retention policies applied (spans 14d / maps 30d)

**Approved by:** observability lead ("do it 14 days")

### Changes

1. `raw-span-policy` — added `delete` state, transition `min_index_age: 14d` (kept rollover 50gb/24h)
2. `otel-v2-apm-service-map-policy` — added `delete` state, transition `min_index_age: 30d` (kept rollover 10gb/24h)
3. `acme-log-retention` — **deleted** (dead policy, matched nothing)

### Issues hit & resolved

- Policy PUT requires `if_seq_no`/`if_primary_term` → version conflict 409 on first attempt → retried with seq/term from GET ✅
- Existing indices showed `policy_completed:true, enabled:false` — old rollover-only policy marked them complete → **ISM remove + re-add** on all `otel-v1-apm-span-*` (23) and `otel-v2-apm-service-map-*` (23) indices → all `enabled:true` ✅
- `prod-app-logs-*` intentionally NOT given ISM policy — covered by archive script (snapshot→delete at 30d) instead

### Verified

- `explain` shows `policy_id` + `enabled:true` on span/map indices
- Cluster: `green`, 113 active shards, 0 unassigned
- First deletions occur as indices cross 14d/30d age — nothing immediate

### Rollback

```bash
# restore old policies (rollover-only) via PUT with current seq_no/primary_term
# or detach: POST _plugins/_ism/remove/<pattern>
```

---

## 2026-11-30 — Security audit logging FIXED (was silently broken)

**Problem:** `audit.yml` had `enabled: true` but **no audit sink was configured** — plugin log showed `Default endpoint could not be created, auditlog will not work properly`. No `security-auditlog-*` indices, no audit files ever produced. the vendor enabled auditing categories but never plugged in a destination.

### Root cause (found by decompiling `opensearch-security-3.6.0.0.jar`)

`AuditMessageRouter`/`SinkProvider` read sink config from node settings: `plugins.security.audit.type` + `plugins.security.audit.config.*`. Unset → default sink creation failed → all audit events dropped. Sink types supported: `internal_opensearch`, `internal_opensearch_data_stream`, `external_opensearch`, `webhook`, `debug`, `noop`, `log4j`, `kafka`.

### Changes (all on 192.0.2.10)

1. `config/log4j2.properties` — appended `security_audit_rolling` RollingFile appender → `${opensearch.logs.base_path}/${cluster}_security_audit.log` (daily rotation, gzip, keep 30) + logger `security_audit` (INFO, additivity=false)
2. `config/opensearch.yml` — appended:
   ```yaml
   plugins.security.audit.type: log4j
   plugins.security.audit.config.log4j.logger_name: security_audit
   plugins.security.audit.config.log4j.level: INFO
   ```
3. Two OpenSearch restarts total (log4j2 reload, then logger-name fix — first attempt used wrong logger name `org.opensearch.security.audit`, actual sink logger is `security_audit`; corrected and restarted again)

### Verified

- Test events (failed login `FAILED_LOGIN`, index create/delete `INDEX_EVENT`) now write JSON audit records to `/var/log/opensearch/acme-prod-logs_security_audit.log` ✅
- Cluster green after final restart; test index deleted; temp admin-cert copies removed from /tmp

### Notes

- Audit events also still appear in main node log under `[security_audit]` logger (harmless duplication — additivity=false prevents appender duplication, node log shows logger line because... actually main log captures it too; acceptable)
- File-based audit chosen over `internal_opensearch` (index sink) for simplicity — no index space cost, standard audit-trail practice. Can switch later if Dashboards search of audit events is wanted.
- **Audit retention:** file rotates daily, keeps 30 gz files (~1 month). If bank requires longer audit retention, extend `strategy.max` or add logrotate/archive rule — flag for compliance review.
- Admin client cert (`CN=opensearch-admin`) confirmed working for `/_plugins/_security/api/*` REST calls (used to fetch audit config) — no longer a blocker for security-config reads; writes still need `securityadmin.sh` or the REST API with cert.

### Rollback

```bash
# remove 5 appended lines from opensearch.yml + 18 lines from log4j2.properties (marked "Security audit log - added 2026-11-30"), restart opensearch
```

---

## 2026-11-30 — Dashboard auto-refresh intervals reduced (query load optimization)

**Reason:** 15 dashboards auto-refreshed every 30s — unnecessary query load on OpenSearch. User approved staggered intervals (health boards keep fast refresh).

### Changes (.kibana_3 saved objects, via _update API — full `dashboard` object preserved)

| Interval | Dashboards |
|---|---|
| 30s (unchanged) | Real-Time Channel Performance (designed real-time, 15m window) |
| **60s** | Infrastructure Health, Kubernetes Platform Health, Kubernetes Infrastructure — 6 Nodes, Kubernetes Masters, Kubernetes Workers |
| **300s (5min)** | Supporting Infrastructure — 13 Servers, Database Servers, Redis & Kafka, PostgreSQL TAF, Keycloak, Keycloak IB, Nginx, MinIO & SeaweedFS, Observability |
| unchanged (no auto-refresh) | Application Performance, Deployment & Workload Health |

**Verified:** re-query shows 1×30s, 5×60s, 9×300s, 2×none. Dashboards load normally — refreshInterval is a UI-level setting, no panel/query changes.

**Effect:** ~90% fewer background queries from the 9 boards at 5min; health boards still near-real-time for incident watching.

### Rollback

Re-run same _update calls with `value: 30000` on the affected dashboard IDs.

---

## 2026-11-30 — observability-search UI fixes + Data Prepper grok traceId coverage

**Trigger:** user report — phone/account search quirks found during UI verification.

### A. Phone number format fix (`/opt/observability-search/app.py`)

**Problem:** UI only accepted 9-digit local format; entering `2519...` produced `2512519...` → misleading "no correlation".

**Changes:**
- New `normalize_msisdn()` helper — accepts `2519XXXXXXXX`, `09XXXXXXXXX`, `9XXXXXXXX`, `+251...`, spaces/dashes; normalizes to `251XXXXXXXXX`
- Applied to both trace-mode `phone` and log-mode `log_phone` code paths
- JS validation regex relaxed: `^\d{9}$` → `^\d{9}$|^0\d{9}$|^251\d{9}$`; message updated; `maxlength` 9→15; `pattern` relaxed; placeholder shows both formats

**Backup:** `app.py.before-phone-format-fix-20261130-144842`

**Verified:** `/search?mode=endpoint&phone=2519XXXXXXX` and `phone=09XXXXXXX` both → 302 to Dashboards traces explorer ✅

### B. Grok traceId coverage (`/opt/data-prepper/pipelines/pipelines.yaml`)

**Problem:** wallet-facade logs use `[traceId:xxx, spanId:yyy]` (COLON separators) — existing grok patterns only handled `=` separators → traceId never extracted → phone/account correlation failed for that service. (customer-service/ministatement/transaction-engine emit NO trace context in logs — instrumentation gap, not fixable in grok.)

**Changes:** added 3 patterns to log-pipeline grok match list:
- anchored: `^TIMESTAMP LOGLEVEL \[traceId:%{TRACE_ID},\s*spanId:%{SPAN_ID}\] ... : message$`
- anchored empty variant: `[traceId:,spanId:]`
- catch-all: `.*\[traceId:%{TRACE_ID},\s*spanId:%{SPAN_ID}\].*`

**Backup:** `pipelines.yaml.before-traceid-grok-20261130-144842`

**Verified end-to-end:** injected test doc via `POST :2021/log/ingest` with wallet-facade colon format → indexed with `traceId`, `spanId`, `level`, `serviceName` all correctly extracted ✅ → test doc deleted

**Note:** only affects NEW logs — historical wallet-facade docs keep unparsed traceIds in message text.

### Restarts

`data-prepper` + `observability-search` restarted (~15s). Fluent Bit buffered during restart; ingestion confirmed flowing (fresh docs at 15:01).

### Known limitation (documented, not fixed)

Services emitting no trace context in log messages (customer-service, ministatement, transaction-engine-service) cannot correlate phone→trace — requires app-side log enrichment (add traceId to log MDC), outside observability scope.

### Rollback

```bash
sudo cp /opt/observability-search/app.py.before-phone-format-fix-20261130-144842 /opt/observability-search/app.py
sudo cp /opt/data-prepper/pipelines/pipelines.yaml.before-traceid-grok-20261130-144842 /opt/data-prepper/pipelines/pipelines.yaml
sudo systemctl restart observability-search data-prepper
```

---

## 2026-11-30 — Snapshot restore chain TESTED end-to-end ✅

**Approved by:** observability lead ("Test a real snapshot restore")

### What was tested

Full backup→restore cycle on `acme-s3-repo` (MinIO @ 192.0.2.11:8121):

1. **Snapshot:** `restore-test-2026-11-30` on `top_queries-*` (8 indices, ~3.7MB total) → **SUCCESS**
2. **Restore:** `_restore` with `rename_pattern` → `restore-test-*` → **8 shards, 0 failed**
3. **Searchable:** 8,851 docs returned real data (timestamp, top_n_query, labels, indices fields)
4. **Cleanup:** restored indices deleted, test snapshot deleted from repo

### Verified final state

- `snapshots: []` — repo clean, no test artifacts
- Cluster: **green**, 105 shards, 0 unassigned

### Conclusion

Backup chain is **proven working**: snapshot → MinIO → restore → searchable → clean teardown. The Sunday archive timer (`acme-logs-YYYY-MM` snapshots of `prod-app-logs-*`) uses the identical code path — first real run ~Dec 7.

### Note

Restore used `rename_pattern`/`rename_replacement` so restored indices never collide with live ones — same pattern documented in runbook §5 for `archive-*` restores.

---

## 2026-11-30 — Telegram alerts retargeted to group chat

**Approved by:** observability lead ("it send in the bot not is the group")

### Change

- Secret `opensearch-alerts` in `monitoring` ns: `tg-chat` updated `XXXXXXXXXX` (private chat with bot) → `-XXXXXXXXXX` (Telegram group **AcmeObservability**)
- `tg-token` and `os-pass` unchanged

### Verified

- `getUpdates` confirmed bot is a member of the group (`chat.id=-XXXXXXXXXX`)
- Test alert sent via CronJob path (pod on k8s-node-01, same as alert CronJob) → `ok:true`, delivered to group
- No restart needed — CronJob reads the Secret fresh each run

### Rollback

```bash
kubectl patch secret opensearch-alerts -n monitoring \
  --type=merge -p '{"data":{"tg-chat":"<base64 of old chat_id>"}}'
```

### Follow-up (same day): group upgraded to supergroup

- Telegram migrated `AcmeObservability` group → supergroup; chat_id changed `-XXXXXXXXXX` → `-XXXXXXXXXX`
- Sends to old ID returned HTTP 400 (chat not found)
- Secret `tg-chat` updated to `-XXXXXXXXXX`; verified delivery (`ok:true`)
- **Lesson:** if the group is ever converted back or a new group is used, `tg-chat` in `opensearch-alerts` must be updated to the new chat_id (get it via `getUpdates` after adding the bot)

---

## 2026-11-30 — Telegram alerts extended to ALL bank VMs (via Prometheus)

**Approved by:** observability lead ("i want the alert about all the vms not only 38")

### Change

- ConfigMap `opensearch-alert-check-script` (ns `monitoring`): added a new check block to `check.sh`
- Queries Prometheus `http://192.0.2.10:8183/api/v1/query?query=up` every CronJob run (*/5min)
- Any scrape target with `up == 0` → `[CRIT] VM/node DOWN: <name>(<ip>) ...` in the Telegram alert
- IPs mapped to friendly names (k8s-master/worker, db-yugabyte, middleware, analytics, web, identity-keycloak, observability, storage-minio-seaweed)
- Prometheus unreachable → `[WARN] Prometheus unreachable - VM/node monitoring blind`
- Coverage: all ~19 VMs / 38 scrape targets (masters .21-23, workers .24-26, db .27-29, middleware .30-32, analytics .33-34, web .35, identity .36-37, observability .38, storage .39)

### Verified

- Parsing logic tested in pod on k8s-node-01: 38 targets returned, 0 down → empty DOWN list ✅
- `sh -n` syntax check passed
- Manual job `alert-test` (from cronjob) ran to Completed, no errors
- No alert fired (all targets up) — correct behavior

### Notes

- Single down scrape = alert (Prometheus `up` is instantaneous); 4h repeat-throttle still applies via `/state/last_alert`
- If Prometheus or .38 dies, the earlier OpenSearch checks + this WARN cover it

### Rollback

```bash
kubectl get cm opensearch-alert-check-script -n monitoring -o yaml  # previous revision in etcd/k8s audit
# or remove the "# VM/node monitoring via Prometheus targets" block and re-apply
```

---

## 2026-11-30 — Telegram alerts: per-VM resource thresholds (memory/disk/load)

**Approved by:** observability lead ("please do" — add VM threshold alerts via Prometheus)

### Change

- ConfigMap `opensearch-alert-check-script`: extended `check.sh` (149 lines) with per-VM threshold checks querying Prometheus instant API
- New helpers: `vmname()` (IP→friendly name map, shared by all checks), `qget()` (PromQL → "ip value" lines, deduped), `emit_hit()` (severity routing to /tmp files — needed because pipeline `while` runs in subshell)
- **Coverage:** all 19 VMs / 38 scrape targets

### Thresholds (adjustable in script)

| Metric | Source query | WARN | CRIT |
|---|---|---|---|
| Memory % | `100*(1-MemAvailable/MemTotal)` | ≥85% | ≥95% |
| Disk % (worst real fs: ext4/xfs/btrfs) | `max by(instance)(...)` | ≥80% | ≥90% |
| Load15 ÷ CPU count | `node_load15` / `count(node_cpu_seconds_total{mode="idle"})` | ≥1.5× | ≥3× |

Alert format: `[WARN] VM usage: k8s-worker-2(192.0.2.25) mem=87.3% disk=82.1%` / `[CRIT] VM usage: ...`

### Verified

- `sh -n` syntax OK; all 4 PromQL queries return 19 series each
- `sh -x` trace in pod: all 19 VMs evaluated for mem/disk/load; current values (mem max 52%, disk max 51%, load <0.2×) correctly produced ZERO alerts — no false positives
- Real CronJob run (`alert-test2`): Completed, no alert sent (healthy) ✅

### Notes

- Same 4h throttle applies; alert text hash changes when the breached-VM set changes
- Queries are pre-URL-encoded constants in the script (busybox wget can't encode)

---

## 2026-12-01 — CRITICAL FIX: monthly-archive.sh data-loss bug (second reviewer catch)

**Found by:** external reviewer · **Verified against live script:** TRUE

### The bug

Snapshot name was `acme-logs-YYYY-MM` (monthly). On a second weekly run in the same month:
1. New daily indices had crossed the 30-day expiry → included in `EXPIRED`
2. `EXISTING=SUCCESS` → script **skipped creating a snapshot**
3. Step 3 still deleted ALL expired indices → **indices expired after the first snapshot were deleted with NO backup**

### Fix (`/opt/opensearch-archive/monthly-archive.sh` on .38)

- Snapshot name → unique per run: `acme-logs-YYYY-MM-DD-HHMM`
- Removed the skip-if-exists logic entirely (every run snapshots fresh)
- **Added safety check:** after snapshot SUCCESS, verifies every expired index is actually listed in `snapshot.indices` (`comm -23` diff) — if any missing → aborts, deletes nothing
- Removed duplicated `include_global_state` key in the request body
- Kept: FAILED/PARSE_ERROR → exit 1 before any delete (pre-existing safety)

### Verified

- `bash -n` syntax OK; deployed file identical to reviewed copy
- Old script backed up: `monthly-archive.sh.before-unique-snap-20261201-*`
- Timer `opensearch-archive.timer` intact — next run **Sun 2026-12-06 02:00 EAT** will use fixed script
- Local copy updated: `acme--scripts/monthly-archive.sh`

### Impact

First archive run Dec 6 is the first real test of the fixed script — check `~/opensearch-archive.log` Monday for `Snapshot acme-logs-2026-12-06-0200 SUCCESS`.

---

## 2026-12-01 — Reviewer round 2: check.sh throttle/gating fixes + DP password rotated out of pipelines.yaml

**Context:** external reviewer saw only the 5 scripts in `acme--scripts/` without full platform context. All 4 findings verified against live files — all technically TRUE, fixed accordingly.

### 1. Alert throttle broken for value-bearing alerts — FIXED ✅

- **Bug:** `HASH=md5(ALERT)` included live values (`mem=87.3%`, `load=1.50x`, `No spans for 37min`) → hash changed every run → same VM alert could re-send every 5 min
- **Fix:** throttle key now strips volatile values only — `sed 's/=[0-9][0-9.]*/=#/g; s/[0-9][0-9]*min/#min/g; s/[0-9][0-9]*%/#%/g'` — preserves VM names, IPs, alert types, severity labels
- **Verified:** normalization tested — same alert set hashes identically; new VM/severity change still produces new hash → fires correctly
- Deployed to ConfigMap `opensearch-alert-check-script`; test job Completed ✅

### 2. Disk/span checks skipped when cluster not green — FIXED ✅

- **Bug:** `if [ "$H" = "green" ]` gated disk-usage and span-freshness checks — exactly when cluster is yellow/red you lose those alerts
- **Fix:** gate changed to `[ -n "$H" ]` (cluster reachable). `_nodes/stats/fs` works on yellow/red; span search degrades gracefully (empty result → no alert)
- Deployed + test job Completed ✅

### 3. serviceName add_entries rules are dead code on main path — VERIFIED, annotated (not removed)

- **Verified:** fluent-bit `enrich-prod.lua` sets `record.serviceName = container_name` AND strips `kubernetes.labels` before events reach Data Prepper :2021 → `/serviceName == null` never true, labels absent anyway → rules never fire
- **Action:** kept as fallback for direct/non-fluent-bit ingest; added YAML comment explaining upstream behavior (on `pipelines.yaml.tmpl`)
- Reviewer lacked context: rules are intentional fallback, not a bug

### 4. Plaintext `dp_writer` password in pipelines.yaml — FIXED ✅ (rotated + moved to env file)

Data Prepper does **not** support env substitution natively (verified — GitHub issue #947 open since 2022) → used the community `envsubst` render pattern:

- **Password rotated** via security API → new 28-char random (`credentials.md` updated)
- `/etc/data-prepper/dp-sink.env` — `root:dataprepper 640`, holds `DP_WRITER_PASS`
- `/opt/data-prepper/pipelines/pipelines.yaml.tmpl` — `${DP_WRITER_PASS}` placeholders (3 sinks)
- `/opt/data-prepper/render-pipelines.sh` — `root:dataprepper 750`, sources env file + envsubst → writes `pipelines.yaml`
- systemd drop-in `/etc/systemd/system/data-prepper.service.d/10-render-pipelines.conf` → `ExecStartPre=/opt/data-prepper/render-pipelines.sh` (runs as dataprepper user)
- Old password dead; `pipelines.yaml` no longer contains any password
- Local `acme--scripts/pipelines.yaml` **deleted** (contained the password) → replaced with `pipelines.yaml.tmpl` (no secrets)

### Verified end-to-end

- `dp_writer` auth test → HTTP 200
- DP restart → `active`, drop-in loaded, 0 errors/401s since restart
- Ingestion flowing: `prod-app-logs-2026.12.01` grew 1,275,586 → 1,278,391 docs post-restart
- Rendered `pipelines.yaml` contains zero placeholders/passwords

### Rollback

```bash
# Revert to plaintext password approach:
sudo rm /etc/systemd/system/data-prepper.service.d/10-render-pipelines.conf
sudo systemctl daemon-reload
# restore old pipelines.yaml from /opt/data-prepper/pipelines/pipelines.yaml.before-*
# and revert internal user password via security API if needed
```

---

## 2026-12-01 — Weekly all-VM status report to Telegram (new CronJob)

**Approved by:** observability lead ("i want to get this messages one in a week")

### What was added

- New script `vm-status-weekly.sh` → ConfigMap `vm-status-weekly-script` (ns `monitoring`)
- New CronJob `vm-status-weekly` — schedule `0 5 * * 1` = **every Monday 05:00 UTC (08:00 EAT)**
- Same deployment pattern as alert CronJob: redis:7-alpine image, pinned to `k8s-node-01`, Secret `opensearch-alerts` env-injected
- Queries Prometheus for `up` + memory% + disk% + load15/cpu per VM → formatted report → Telegram group

### Message format (verified live)

```
observability: Weekly VM Status <UTC>
Masters: / Workers (k8s): / Database - YugabyteDB: / Middleware: /
Analytics: / Web - NGINX: / Identity - Keycloak: /
Observability: / Storage - MinIO/SeaweedFS:
- UP 192.0.2.21  mem=34% disk=28% load=0.1x   (per VM)
Overall: ALL 19 VMs HEALTHY | Host: ... | Cluster: acme-prod-logs
```

### Verified

- `sh -n` syntax OK; manual job run `vmstat-test` → Completed, message sent to AcmeObservability group
- Prometheus unreachable → script exits silently (alert CronJob's WARN covers that case)

### Ops

```bash
kubectl get cronjob vm-status-weekly -n monitoring
kubectl create job --from=cronjob/vm-status-weekly test-x -n monitoring   # force run
```

Local copy: `acme--scripts/vm-status-weekly.sh`

---

## 2026-12-01 — Reviewer claim verified: JVM heap 8g "on 8GB host" — FALSE ALARM ✅

**Claim:** vendor doc shows `-Xms8g -Xmx8g` on an "8 GB host" → OOM risk.
**Verified against live .38:** host has **23 GB RAM** (`free -h`), heap 8g = ~35% — conservative, healthy. Current usage 11Gi/23Gi.

**No change made** — heap is appropriately sized; could be raised to ~12g as an optimization (needs restart) but not required.

**Also noted (benign):** unit contains `DISABLE_SECURITY_PLUGIN=true` — install-time demo flag only, not a runtime kill-switch. Security plugin confirmed active (FGAC + audit + security API all working).

**Lesson for reviewer context:** script/doc review without host specs produces false positives — always verify against the live VM.

---

## 2026-12-01 — Alert check: ISM failure detection added (WARN)

**Request:** reviewer suggested `_plugins/_ism/explain/prod-app-logs-*` failed-state check.
**Verified first:** `prod-app-logs-*` are **NOT ISM-managed** (`total_managed_indices: 0`) — their retention is the archive script's job. Only `otel-*` indices (spans + service maps, 38 managed) carry ISM policies. Implemented on `otel-*` instead — the reviewer's query would have been a permanent no-op.

**Change:** `check.sh` now queries `_plugins/_ism/explain/otel-*` whenever the cluster is reachable; counts `"failed":true` in action/retry state → `[WARN] ISM failures: N failed action(s)...` (throttled like all alerts, 4h).

**Verified:** real explain output = 0 failures now; synthetic failure payload detected correctly. ConfigMap `opensearch-alert-check-script` updated; next */5 run picks it up.

---

## 2026-12-03 — SeaweedFS S3 auth ENABLED (security gap closed)

**Problem:** `weed server` S3 gateway on .39:7222 had **no authentication** — anonymous SigV4-less requests could list/read/write/delete buckets (`bank`, `bulk-payment-files`, `ads` contain real data).

**Change:**
- Created `/etc/seaweedfs/s3.json` (root:seaweedfs 640) with identity `s3-admin` (Admin/Read/Write/List/Tagging)
- Added `-s3.config=/etc/seaweedfs/s3.json` to `seaweedfs.service` ExecStart, daemon-reload + restart
- New creds in `credentials.md` (SeaweedFS section)

**Verified:** anonymous `GET /` → **403**; boto3 SigV4 with new keys → `list_buckets` returns `ads`, `bank`, `bulk-payment-files` ✅

**⚠️ Caveat:** unit file is **Ansible-managed** (header comment) — an Ansible run could revert the `-s3.config` flag. The proper fix is adding the flag + config to the Ansible role; flagged for infra team.

**Note:** filer (:7777) and master/volume APIs remain unauthenticated by design (internal cluster protocols); only the S3 data plane was exposed.

---

## 2026-12-03 — SeaweedFS S3 deployed on ebuatdbssrv3 (192.0.2.93:6777)

**Context:** UAT-side host runs SeaweedFS master/volume/filer but had NO S3 gateway. Deployed new authenticated `weed s3` service rather than modifying existing — nothing broken.

**Details (from deployment session):**
- Unit: `/etc/systemd/system/seaweedfs-s3.service` → `weed s3 -filer=192.0.2.93:6677 -port=6777 -config=/etc/seaweedfs/s3.json`
- Note: this weed version uses `-config` flag (not `-s3.config` like 4.27 all-in-one)
- Auth config: `/etc/seaweedfs/s3.json`, identity `s3-admin`
- Verified independently from observability side: anonymous → 403, SigV4 list_buckets → 200 (empty)

**Credentials recorded in `credentials.md`.** No clients/buckets yet — whoever needs S3 on this host uses the new endpoint + keys.

---

## 2026-12-03 — INCIDENT+FIX: S3 auth broke prod apps → app identities added

**Timeline:**
1. Morning: enabled S3 auth on .39:7222 with only `s3-admin` identity (verified anon→403, admin→200)
2. ~discovered: prod k8s apps use `seaweedfs.common.svc.cluster.local` → endpoints `192.0.2.11:7777` (filer) + `:7222` (S3)
3. `ads-management` logs showed `InvalidAccessKeyId`/403 on upload to `ads` bucket — apps sent pre-existing creds that anonymous mode had ignored

**Root cause:** apps had MINIO_ACCESS_KEY/SECRET configured all along, but with no auth on the gateway those creds were never validated. Adding auth activated validation → unknown keys rejected.

**Fix (no app changes needed):** added existing app credentials as identities in `/etc/seaweedfs/s3.json`:
- `backoffice-apps`: `<REDACTED>` (+ legacy `prod`/`<REDACTED>`) — used by ads-management, advertise-processor-service
- `internet-banking-apps`: `<REDACTED>` — used by back-office-request-handler, request-handler, salary-service
- App identities get Read/Write/List/Tagging (no Admin)

**Verified:** boto3 SigV4 with each app's keys → list_buckets OK; ads-management logs clean since fix; anon still 403.

**Lesson:** enabling auth on a shared service requires inventorying ALL existing credentialed clients first — k8s secret scan for `MINIO_ACCESS_KEY` found all 3 unique identities.

**Still open:** filer :7777 remains unauthenticated (used by ~7 services for file paths — different protocol, needs filer-level auth decision); app secrets still contain old creds — consider rotating to new per-app keys later.

---

## 2026-12-04 — Redis authentication ENFORCED (all instances)

**What happened:** dev team added `redis_app` ACL user + pushed creds to k8s secrets; enforcement (`user default off`) applied — verified live: anonymous `ping` → `NOAUTH`, `redis_app` auth → `PONG` on all 8 instances (.30/.31/.32 × 5268/6110/6111).

**Verified:**
- `user default off` in ACL LIST on every instance
- `user=redis_app` client connections present everywhere
- 0 auth errors in app logs (backoffice, inquiry, ib, transferhub, ussd, wallet)
- ~15 stale `user=default` connections remain — harmless dead connections, expire naturally

**Config persisted:** `user redis_app` + `user default off` lines in `/etc/redis/*.conf`; `masteruser redis_app` for replication auth.

**Known leftovers:**
- `backoffice-config-secret` has empty REDIS_PASSWORD; `backoffice-user-mgt-secret` has stale `Root@1234` — flag to dev team
- `redis_app` password reuses `masterauth` value — works but ideally separate
- `10.0.0.1` non-k8s cluster client — verify it authenticated or is broken

**Script:** `acme--scripts/redis-acl-enforce.sh` (verify/enforce/rollback/persist phases).

---

## 2026-12-07 — Trace waterfall view added to search UI (:8088)

**What:** new visual trace view — `/trace/<trace_id>` renders the full transaction as a waterfall: spans ordered as a tree (parent→child via `parentSpanId`), bars positioned by start offset and sized by duration, color-coded per service, red for error spans (`status.code=2`). Click a row for span details (attributes, IDs, events). Toolbar: text filter + "errors only" toggle. Header stats: total duration, span count, services, error count. Links: back to search, "Open in Dashboards" (raw PPL view), "Related logs".

**Routing changes:**
- `mode=trace` search now redirects to `/trace/<id>` (was: Dashboards flat table)
- Phone/account search that resolves to **exactly one** trace_id now goes straight to the waterfall (was: filtered Dashboards list)

**Implementation:** `app.py` — `get_trace_spans()` (queries `otel-v1-apm-span-*`, limit 500, truncation notice if more), `trace_tree_rows()` (DFS tree, orphans→roots), `waterfall_page()` (standalone HTML, light theme matching app). Route `/trace/<32-hex>` added in `do_GET`.

**Verified:** trace `122fbc65…` → HTTP 200, 138 span rows, 262.9 ms total, 2 services, 0 errors. Backup on server: `app.py.before-waterfall-20261207-*`.

## 2026-12-07 (2) — Trace page now includes correlated application logs

**What:** `/trace/<id>` waterfall page now also renders the transaction's application log lines below the span chart — time, service, level (color-coded), full message, spanId. ERROR/FATAL rows highlighted red; "Errors only" filter covers both spans and logs. Stats header adds "log lines" count; errors stat = error spans + error logs.

**Implementation:** `get_trace_logs()` queries `prod-app-logs-*` by `traceId` (limit 500, truncation notice); `log_level_of()` reads `level` field or parses `level=X` from message; `fmt_log_time()` renders HH:MM:SS.mmm.

**Verified:** trace `1a3a387a…` → 4 log lines rendered; trace `122fbc65…` → 4 lines (both confirmed via `_count`).

**Note:** log↔trace correlation depends on apps emitting `traceId` in logs — coverage is partial (known gap: some services don't inject traceId into log patterns).

## 2026-12-07 (3) — HTTPS instance of search UI + :4510 dashboard link

**What:** app.py now supports TLS via `OBSERVABILITY_SSL_CERT`/`OBSERVABILITY_SSL_KEY` env vars. New systemd unit `observability-search-tls.service` runs a second instance on `https://192.0.2.10:8443` (User=user) reusing the Acme-OpenSearch-CA dashboards cert — trusted by bank machines, enables iframe/HTTPS embedding.

**Why:** :4510 (Dashboards) cannot host custom pages; markdown panels escape raw HTML so iframe embedding is not possible. Instead created saved objects in workspace J3xLz6:
- visualization `acme-transaction-search` (markdown panel with instructions + link)
- dashboard `acme-transaction-explorer` — "Transaction Explorer"

**URLs:**
- Dashboard: `https://192.0.2.10:4510/w/J3xLz6/app/dashboards#/view/acme-transaction-explorer`
- Search UI (HTTPS): `https://192.0.2.10:8443/` (HTTP :8088 still running unchanged)

**Files:** `/etc/observability-search-tls/` (env copy + tls.crt/tls.key, user:user 600/644). No firewall changes needed (INPUT policy ACCEPT).

## 2026-12-07 (4) — Trace page: plain-language verdict for support staff

**What:** `/trace/<id>` now opens with a verdict box — green "TRANSACTION OK" (duration, service count, slowest step) or red "PROBLEM FOUND" (lists the failing service › span › duration, top 3). Added a "How to read" hint line explaining bars/errors/click-for-details. Goal: support can read the page without tracing knowledge.

**Verified:** ok-trace `122fbc65…` → "TRANSACTION OK … 262.9 ms"; error-trace `61610fd6…` → "PROBLEM FOUND — Failed at: backoffice-gateway › GET (60.3 ms)".

## 2026-12-07 (5) — Multi-transaction search results no longer go to :4510

**What:** phone/account searches matching multiple trace_ids now render a "Matching transactions" page inside :8088/:8443 — table of time, service, span name, span count, error badge; each row links to its `/trace/<id>` waterfall. Single-trace results already went to waterfall; trace mode too. Only span-level filtered queries (endpoint/service/method/status/duration) still go to Dashboards.

**Implementation:** `find_transactions()` — terms agg on `traceId` with `last_end` max ordering, `first_span` top_hits, `error_spans` filter sub-agg (top 50); `transactions_page()` — standalone HTML list.

**Verified:** 2 traceIds → 2 rows with service/name/spans; deployed to both :8088 and :8443 instances.

## 2025-12-07 — Fix "Search failed." on successful searches
- **Symptom:** submitting a search that returns an HTML page (e.g. multi-transaction
  list, multi-endpoint picker) showed "Search failed." in the UI.
- **Root cause:** `send_html()` AJAX branch treated any response without a
  `.error` div as a failure, even HTTP 200 pages.
- **Fix:** AJAX requests that return a successful (status < 400) HTML page now get
  `{"ok": true, "url": <same URL>}`; the result tab reloads it without the AJAX
  header and renders the full page. Error pages unchanged.
- **Verified:** phone search (multi-trace), single traceId, endpoint redirect,
  and HTTPS :8443 instance all return `ok: true` via AJAX.

## 2025-12-07 — Customer journey page (/journey)
- New route `GET /journey?phone=|account=&time=&time_to=` renders an
  end-to-end customer timeline: every transaction oldest-first, each card
  expandable to show the top-level steps (service › operation, duration,
  red = failed span), plus link to the full waterfall.
- Helpers added: `get_spans_for_traces()` (bulk span fetch, one query),
  `journey_steps()` (depth<=1 tree rows), `journey_page()`.
- Transactions list page now shows a "Customer journey" button linking here.
- Verified: phone 09XXXXXXX → 6 transactions; 09XXXXXXX → 50 transactions
  incl. 1 FAILED (capped at 50); HTTPS :8443 works.

## 2025-12-07 — /journey standalone form + :4510 dashboard link
- `/journey` with no phone/account now renders a small search form
  (phone/account + time range presets) instead of an empty page —
  gives :4510 dashboard links a usable landing page.
- Updated `visualization:acme-transaction-search` markdown in
  `.kibana_3` (Transaction Explorer dashboard) to also link
  "Customer Journey" → https://192.0.2.10:8443/journey

## 2025-12-07 — Unified entry point: https://192.0.2.10:443
- New systemd unit `observability-search-443.service`: app.py instance on
  :443 with TLS (bank cert), `AmbientCapabilities=CAP_NET_BIND_SERVICE`,
  `SupplementaryGroups=obs-search-tls` (cert group), dedicated env file
  `/etc/observability-search-443/env`.
- app.py now runs a **reverse proxy**: app-owned paths (`/`, `/search`,
  `/journey`, `/health`, `/trace/`, `/suggest*`) are served locally; ALL
  other paths are forwarded to OpenSearch Dashboards `https://192.0.2.10:4510`
  (GET/POST/PUT/DELETE/PATCH/HEAD/OPTIONS, chunked bodies supported,
  Location headers rewritten to relative).
- `server.basePath` was tried and REVERTED — it broke Dashboards login
  assets (401 on /dashboards/startup.js). Dashboards config is back to
  original; backup at opensearch_dashboards.yml.bak-*.
- App header now has a "Dashboards →" link (/app/dashboards).
- :4510 Transaction Explorer markdown updated to link :443 URLs.
- Verified: app/search/journey/trace on :443; dashboards redirect, assets,
  authed /api/status, workspace URL all proxy correctly; :8088/:8443/:4510
  unchanged.
- NOTE: systemd EnvironmentFile vars override Environment= in this setup —
  the 443 unit needed its own env file without OBSERVABILITY_PORT.

## 2025-12-07 — Proxy: /dashboards/* prefix rewrite
- Users hitting `/dashboards/...` (the path style from the original
  design doc) got Dashboards' "Application Not Found" because the raw
  path was forwarded unchanged.
- `do_proxy()` now rewrites `/dashboards` -> `/app/dashboards` and
  `/dashboards/<rest>` -> `/<rest>` before forwarding to :4510.
- Verified: /dashboards and /dashboards/app/dashboards now 302 to
  /app/login correctly; /journey unaffected.

## 2025-12-07 — In-app Help page (/help)
- New `help_page()` renders the support guide inside the search UI:
  the one link, find-the-customer table, waterfall reading rules,
  journey guide, decision tree, FAQ, ticket golden rules.
- Route `GET /help` added; registered in APP_EXACT_PATHS so the :443
  proxy serves it locally (not forwarded to Dashboards).
- Header now shows "Help" and "Dashboards →" links on every page.
- Verified on :8088, :8443 and :443.

## 2025-12-07 — Help page redesigned to match app UI
- Rewrote `help_page()` as a proper app page: same CSS variables/theme
  as the main UI, topbar with eyebrow + env badge, numbered section
  cards, styled mock waterfall/journey, tables, callouts, working
  Dark mode toggle (shares `acme-dev-search-theme` localStorage key).
- Verified live on :443.

## 2025-12-07 — /journey redesigned as business timeline
- Goal: business-level end-to-end view for support (not technical spans).
- Added `BUSINESS_RULES` (~40 regex→label rules) + `humanize_business_step()`
  mapping span names to plain-English steps ("Transfer initiated",
  "Balance check", "Phone/account verified", "SMS / notification", ...).
- Added `is_noise_span()` — hides SQL/health/heartbeat/EXISTS noise.
- `trace_business_info()` extracts channel/amount/from→to/op chips from
  `span.attributes.*` (added to `_source` in `get_spans_for_traces()`).
- `journey_steps()` now emits business labels; cards show action + chips +
  OK/FAILED; inner steps show label + raw `service › span`.
- Fixed: rules matched against service name too — `inquiry-notification-service`
  mislabeled as "Account inquiry"; now span-name only.
- Dev-team instrumentation requests logged in Improvement Plan §7 (phone in
  trace attributes, consistent business attrs, naming convention).
- Docs updated: Reverse_Proxy_Setup.md §6, Support_User_Guide.md Step 4,
  help_page() mock. Synced acme--scripts/app.py. Verified on :8088/:443.
- Refinements: depth<=2 + cap 20 (was depth<=1/15 — big traces showed only
  1 step); consecutive duplicate service+name spans deduped (client/server
  span pairs); new rules: "signature" -> Signature verified (covers
  misspelled span "signature-verfication"), internal-transfer paths ->
  Internal transfer. Verified live: phone 09XXXXXXX shows "Internal
  transfer [MB] [****3001] [debit]" with business call chain.

## 2025-12-08 — Export options added (CSV/JSON)
- Trace waterfall topbar: "Spans CSV", "Logs CSV", "JSON" buttons ->
  `/trace/<id>?export=spans.csv|logs.csv|spans.json|all.json`
  (server-side `trace_export()` + `send_download()`, proper
  Content-Disposition filenames).
- Journey page: "Export CSV" button — client-side JS collects .jcard
  data attributes (time, action, details, status, traceId, spans,
  duration) -> customer-journey.csv download.
- Transactions list page: "Export CSV" button — same pattern ->
  transactions.csv (time, service, operation, spans, errors, traceId).
- Verified on :8088 and :443.

## 2025-12-08 — Account search fixed + export UI toned down
- BUG: account search returned "Logs were found ... but no trace
  context" — span attributes account@from/to are MASKED
  (************3001) so real account numbers never matched.
- FIX: find_trace_ids_for_account() now also queries prod-app-logs
  (wildcard message *account* + exists traceId, terms agg on
  traceId.keyword) and unions results with the span-attribute query.
  Raw account numbers DO appear in logs (e.g. AccountMaskingUtil
  "mask account got called...with account/phone : <raw>").
- Verified: account 0011XXXXXXXXXX -> 2 transactions (MB scheduled
  transfer + IB telebirr transfer) with channel/account chips.
- Export buttons restyled: journey/transactions "Export CSV" now a
  subtle underlined link (was big blue button); waterfall's 3 buttons
  consolidated into one "Export ▾" dropdown (click-outside closes).

## 2025-12-08 — User guide: keywords glossary + account-search fix note
- Support_User_Guide.md: new "Keywords explained" section (20 terms:
  trace/span/waterfall/journey, MSISDN, CIF, channel chips, masking,
  retention, correlation, exports); updated account-search FAQ (now
  works via log correlation).
- /help page: new section 8 "Keywords explained" (14-term table),
  account FAQ row updated. Verified on :443.

## 2025-12-08 — Endpoint search standalone + customer name + smoke test
- Endpoint search no longer requires account/phone and no longer
  redirects to :4510: single route -> "Matching transactions" list
  (new find_trace_ids_for_endpoint(): terms agg traceId on exact
  ROUTE_FIELD + service/method/status filters, intersected with
  account/phone trace IDs when present). Multi-route picker "Open"
  links now go to internal /search?...&exact=1 (bypasses wildcard
  re-match); "exact" param added to GET values.
- Journey page shows customer name: find_customer_name() reads
  "customer-state for <phone>" log records -> full_name, displayed as
  "HAILCustomer A (2519XXXXXXX)" in the subtitle. Only
  trusts customer-state records (no counterparty names).
- New acme--scripts/smoke-test.sh (also /opt/observability-search/
  smoke-test.sh): 18 checks covering :443 app pages, exports,
  endpoint search, dashboards proxy, :8088 fallback. All PASS.
- Verified: endpoint=wallet-balance -> transactions list; picker ->
  exact links -> transactions list; journey name renders.

## 2025-12-08 — Hard-test fixes: input validation
- BUG found by hard testing: short numeric junk (phone=123, account=12)
  passed normalize_msisdn and wildcard-matched hundreds of log lines
  -> bogus "21 transactions" results. Added valid_msisdn() (9/10/12
  digits) and valid_account() (>=8 digits) guards in /journey and
  endpoint-mode search; invalid input -> 400 with clear message.
- Verified: phone=123/account=12/phone=abc -> 400 errors; real
  phone/account journeys unaffected; smoke-test 18/18 PASS.
- Hard-test coverage notes: trace ID validation, export fmt
  whitelist, XSS escaping, path traversal (normalized/proxied 401),
  HTTP methods (501 on app paths), 20-way concurrent health OK,
  50-txn journey in 0.43s.

## 2025-12-08 — Fix: Log Search "Service" suggestions were empty
- BUG: Log Search tab service dropdown rendered 0 items. Root cause:
  prod-app-logs-* maps serviceName as text+keyword; find_log_services()
  ran a terms agg on the text field -> OpenSearch rejected it ->
  exception swallowed -> live_log_services=[] -> empty panel.
- FIX: agg + prefix wildcard now use serviceName.keyword subfield.
- Verified live: panel now renders 132 real services, filter works
  (e.g. "auth" -> authservice). Other suggestion panels (endpoint,
  trace service, HTTP status) were already working. Smoke 18/18 PASS.
- Deployed to /opt/observability-search/app.py; both services restarted.

## 2025-12-08 — Journey "Why it failed" auto-explanations
- Failed journey cards now show a plain-English reason automatically
  (no clicks needed): red "Why it failed" box under the card header.
- journey_failure_reasons() reads exception events on error spans
  (events.name + exception@message/@type fetched via _source
  subfield filter — stacktraces excluded to keep payload small).
- Fallback chain per error span: exception@message -> status.message
  -> HTTP status code mapping (503 "service unavailable", 404 "not
  found", 403 "forbidden", 500 "internal server error", etc.).
- Bare HTTP method spans ("POST") borrow the sibling route span's
  business label via route_labels map -> "Bank statement request —
  backend returned HTTP 503" instead of "Post — HTTP 503".
- humanize_business_step(): bare method names -> "API request".
- Verified: 09XXXXXXX -> "SMS / notification — HTTP 404",
  "Bank statement request — HTTP 503", "Transfer processing —
  I/O error to backend"; 09XXXXXXX -> "insufficient balance 3.1",
  "Connection refused 10.0.0.1:8089", "HTTP 403/500".
  0 generic fallbacks. Smoke 18/18 PASS.

## 2025-12-08 — New nav pages: Recent / Errors / Failed logs
- Three new pages linked from the search header (Recent, Errors,
  Failed logs) and from journey/simple-page topbars:
- /history — last 8 searches/journeys, stored client-side in the
  acme_recent cookie (30 days). Recorded automatically in redirect()
  and send_html (status==200 only, so failed searches aren't saved).
  Clear via /history?clear=1.
- /errors — traces containing error spans, last 24h, terms agg on
  traceId ordered by last startTime; shows failing service › span,
  error-span count, traceId link.
- /failed-logs — ERROR/WARN app logs, last 24h, newest 100, with
  service + level filters (service list live from find_log_services).
  ANSI codes stripped, messages truncated at 240 chars, traceId
  links to waterfall when valid.
- All three registered in APP_EXACT_PATHS (proxy-safe on :443).
- Verified: cookie set on /search + /journey (AJAX + normal),
  accumulation newest-first, clear works, all pages 200 on :443/:8088.
  Smoke 18/18 PASS.
- Follow-up: Recent/Errors/Failed-logs links added to every page —
  transactions list (new txnav), trace waterfall topbar (ghost
  buttons), help page top-actions, journey form footer, and the
  simple_page topbar used by the three new pages themselves.
- UI: Activity (Recent/Errors/Failed logs) entry points hidden per
  request — pages remain reachable by direct URL only.
- UI: Log Search no longer redirects to Dashboards — new in-app
  /logs results page (all filters, traceId links, Dashboards link
  kept for power users). /logs registered in APP_EXACT_PATHS.
