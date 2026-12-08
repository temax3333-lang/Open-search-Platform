# Acme Bank — OpenSearch Platform — Final Documentation

**Version:** Final · **Date:** 2026-11-30
**Cluster:** `acme-prod-logs` @ `192.0.2.10` — OpenSearch **3.6.0** + Dashboards 3.6.0 + Data Prepper 2.16.0
**Status:** Production. All services systemd-managed on a single VM. Verified against live state.

This document is the single source of truth for the platform. Historical proposals and the change-by-change record live in the companion files listed in §12.

---

## 1. What This Platform Is

Centralized observability for Acme Bank production: **logs, distributed traces, and service maps** from the Kubernetes workload fleet, stored in one OpenSearch cluster and viewed via Dashboards, a custom developer UI, and Telegram alerts.

| Signal | Source | Index pattern | Retention |
|---|---|---|---|
| Application + platform logs | Fluent Bit (k8s) → Data Prepper `log-pipeline` :2021 | `prod-app-logs-YYYY.MM.DD` (daily) | 30 days hot → **archived to MinIO**, then deleted |
| Distributed traces (spans) | Apps (OTel SDK) → Data Prepper `trace-entry-pipeline` OTLP :21890 | `otel-v1-apm-span-*` (ISM rollover) | **14 days** → ISM delete |
| Service maps | Data Prepper `service-map-pipeline` (60s window) | `otel-v2-apm-service-map-*` | **30 days** → ISM delete |
| Top queries | OpenSearch Query Insights | `top_queries-*` (daily) | plugin-managed |
| Dashboards/saved objects | OpenSearch Dashboards | `.kibana_3` | system |
| Security audit events | Security plugin → log4j sink | `/var/log/opensearch/*_security_audit.log` | 30 daily files |

**Key point:** metrics stay in **Prometheus + Grafana** (same VM, ports 8183/2111) — a separate stack. Do not look for Prometheus metrics inside OpenSearch.

---

## 2. System Architecture

```
                        ACME PRODUCTION ENVIRONMENT
 ┌──────────────────────────────────────────────────────────────────────┐
 │  Clients ──► NGINX (10.0.0.1) ──► Kubernetes workloads             │
 │                                          │                            │
 │   8 service groups (OTel-instrumented):  │  container stdout/stderr    │
 │   ussd-* mobile-* ib-* wallet-* taf-*    │                            │
 │   inquiry-* thub-* backoffice-*          │                            │
 └──────────────────────────────────────────┼────────────────────────────┘
                                            │
              ┌─────────────────────────────┼─────────────────────────────┐
              │ TRACES (OTLP)               │ LOGS (HTTP)                 │
              ▼                             ▼                             │
 ┌─────────────────────────────────────────────────────────────┐         │
 │              OpenSearch Data Prepper 2.16.0                  │         │
 │  trace-entry-pipeline :21890   │   log-pipeline :2021        │         │
 │  → trace-raw-pipeline          │   → grok ×15 + klog map     │         │
 │  → service-map-pipeline        │                             │         │
 └──────────────┬──────────────────┴──────────────┬──────────────┘         │
                │ HTTPS :8113 (TLS, FGAC)         │                          │
                ▼                                 ▼                          │
 ┌─────────────────────────────────────────────────────────────────────┐   │
 │              OpenSearch 3.6.0  acme-prod-logs (SINGLE NODE)          │   │
 │  obs-server-01 — roles: data, ingest, master, remote                    │   │
 │  113 shards · cluster.default_number_of_replicas = 0                 │   │
 └───────┬──────────────────┬───────────────────┬───────────────────────┘   │
         │                  │                   │                            │
         ▼                  ▼                   ▼                            │
  ┌─────────────┐   ┌──────────────┐   ┌──────────────────┐                   │
  │ Dashboards  │   │ observability│   │ Data Prepper     │                   │
  │  :4510      │   │ -search :8088│   │ (ingest writer)  │                   │
  │ 17 boards   │   │ dev UI       │   │                  │                   │
  └─────────────┘   └──────────────┘   └──────────────────┘                   │
                                                                          │
  ALERTING: k8s CronJob opensearch-alert-check (ns: monitoring, every 5min, │
  pinned to worker k8s-node-01 — only node with Telegram egress)             │
  → Telegram @acmeobservabilitybot                                           │
                                                                          │
  BACKUP: MinIO 192.0.2.11:8121 → bucket acme-os-snapshots          │
  Automation: systemd timer opensearch-archive.timer (Sun 02:00) on .38      │
                                                                          │
  SEPARATE METRICS STACK (same VM):                                         │
  node_exporter :8004 ──► Prometheus :8183 ──► Grafana :2111               │
 └─────────────────────────────────────────────────────────────────────┘
```

### Host specs — 192.0.2.10 (verified 2026-12-01)

| Resource | Value |
|---|---|
| vCPU | 8 |
| RAM | **23 GB** (vendor doc incorrectly listed 8 GB) |
| JVM heap | `-Xms8g -Xmx8g` = 8 GB (~35% of RAM — healthy) |
| Data disk | `/data` 442 GB LVM — 44 GB used / 377 GB free (11%) |
| OS disk | `/` — check `df -h` (not the constraint) |

> Capacity note: heap could safely go to ~12g if ever needed (headroom exists), but 8g is fine at current load. Single node remains the SPOF — see Improvement Plan §4 for HA options.

### Services on 192.0.2.10 (all systemd)

| Service | Path | Port(s) | Role |
|---|---|---|---|
| `opensearch.service` | `/opt/opensearch/opensearch-3.6.0` | 8113 (HTTPS API), 9300 (transport) | Search engine |
| `opensearch-dashboards.service` | `/opt/opensearch-dashboards/...-3.6.0` | 4510 | Web UI |
| `data-prepper.service` | `/opt/data-prepper` (v2.16.0) | 2021, 21890, 4900, 4994 | Log + trace ingestion |
| `observability-search.service` | `/opt/observability-search/app.py` | 8088 | Custom dev trace↔log UI |
| `prometheus.service` | system | 8183 | Metrics |
| `grafana-server.service` | system | 2111 | Metrics dashboards |
| `node_exporter.service` | system | 8004 | Host metrics |

### Key paths on host

| What | Path |
|---|---|
| OpenSearch config | `/opt/opensearch/opensearch-3.6.0/config/opensearch.yml` |
| log4j2 config (audit appender) | `.../config/log4j2.properties` |
| Security plugin config | `.../config/opensearch-security/` |
| Admin client cert | `/opt/opensearch-security-staging/pki/admin.pem` + `admin-key.pem` (DN `CN=opensearch-admin`) |
| Data | `/data/opensearch` |
| Logs | `/var/log/opensearch` (incl. `*_security_audit.log`) |
| Data Prepper pipelines | `/opt/data-prepper/pipelines/pipelines.yaml` |
| Archive script + env | `/opt/opensearch-archive/monthly-archive.sh`, `~/.opensearch-archive.env` |
| Archive timer | systemd `opensearch-archive.timer` |
| Identity model | `/etc/opensearch-deployment/deployment.env` |
| Custom app | `/opt/observability-search/app.py`, env `/etc/observability-search/observability-search.env` |

---

## 3. Data Flow

### 3a. Logs

```
K8s container stdout/stderr
   → Fluent Bit DaemonSet (adds kubernetes.* fields: namespace, pod, container, image, host)
   → HTTP POST → Data Prepper log-pipeline :2021
        ├─ add_entries: serviceName = kubernetes.labels.observability-service
        │                → kubernetes.labels.app → kubernetes.container_name
        ├─ grok: 15+ patterns, first match wins (break_on_match)
        │    extracts traceId, spanId, level, appTimestamp, logger, thread, message
        └─ klogLevel I/W/E/F → level INFO/WARN/ERROR/FATAL
   → HTTPS :8113 as dp_writer
   → prod-app-logs-%{yyyy.MM.dd}  (aliases: logs-application, logs-platform)
```

App namespace prefixes: `ussd- mobile- ib- wallet- taf- inquiry- thub- backoffice-`

### 3b. Traces

```
Instrumented service (OTel SDK) ──OTLP/gRPC──► Data Prepper :21890
   → trace-entry-pipeline fans out:
      ├─ trace-raw-pipeline → otel-v1-apm-span-*  (index_type: trace-analytics-raw)
      └─ service-map-pipeline (60s window, sqlite state)
         → otel-v2-apm-service-map-*
```

### 3c. End-to-end correlation

```
User dials *127#
  → ussd-gateway emits OTel span (traceId=abc123) → DP :21890 → span + service-map indices
  → app writes log line containing traceId → Fluent Bit → DP :2021 → prod-app-logs-*
  → developer opens http://192.0.2.10:8088, searches traceId
     → span tree + per-span timings + correlated log lines
     → links to Dashboards workspace J3xLz6
```

---

## 4. Index Inventory & Lifecycle (final state)

| Index pattern | Contents | ISM policy | Lifecycle |
|---|---|---|---|
| `prod-app-logs-YYYY.MM.DD` | parsed app/platform logs (~550 MB/day) | none — handled by archive script | >30d → snapshot to MinIO `acme-logs-YYYY-MM` → delete local |
| `otel-v1-apm-span-NNNNNN` | raw spans (~430 MB each) | `raw-span-policy` | rollover 50gb/24h → **delete at 14 days** |
| `otel-v2-apm-service-map-NNNNNN` | service topology edges | `otel-v2-apm-service-map-policy` | rollover 10gb/24h → **delete at 30 days** |
| `top_queries-*` | top-N expensive queries | plugin-managed | daily, self-managed |
| `.kibana_3` | 17 dashboards, 6 index patterns | system | — |
| `.opendistro-ism-managed-index-history-*` | ISM audit trail | system | daily; default replicas=0 cluster-wide |

- All indices: `number_of_replicas: 0` (single node — `cluster.default_number_of_replicas: 0` set as persistent cluster setting).
- Dead policy `acme-log-retention` (matched nothing) — **deleted**.
- ISM history-index replica bug (plugin hardcodes replicas=1) is neutralized by the cluster default + the alert self-heal (see §7).

---

## 5. Backup & Archive (live)

### Snapshot repository

- **Repo:** `acme-s3-repo` (type `s3`) → `http://192.0.2.11:8121`, bucket `acme-os-snapshots`, region configured
- **Auth:** dedicated MinIO user `os-snapshot` (policy scoped to that bucket only); credentials stored in the **OpenSearch keystore** as `s3.client.default.access_key` / `s3.client.default.secret_key` — referenced from `opensearch.yml` via `${...}` placeholders. Never put the placeholder keys *and* literal values together (causes circular-reference crash loop — see Changes_Log).
- `repository-s3` plugin 3.6.0 installed manually (host has no internet).
- Verified end-to-end: repo `_verify` SUCCESS, test snapshot SUCCESS, objects confirmed in MinIO.

### Automated monthly archive

- **Script:** `/opt/opensearch-archive/monthly-archive.sh`
- **Schedule:** systemd `opensearch-archive.timer` — weekly **Sunday 02:00**
- **Env:** `~/.opensearch-archive.env` (chmod 600) on 192.0.2.10
- **Log:** `~/opensearch-archive.log`
- **Behavior:** finds `prod-app-logs-*` indices older than 30 days → snapshot to `acme-logs-YYYY-MM` → **only deletes local indices after snapshot reports SUCCESS**
- Manual run: `sudo systemctl start opensearch-archive.service` or run the script directly

### Manual snapshot / restore

```bash
OS="https://192.0.2.10:8113"; AUTH="admin:<password>"

# Snapshot
curl -sk -u $AUTH -XPUT "$OS/_snapshot/acme-s3-repo/<name>?wait_for_completion=true" \
  -H 'Content-Type: application/json' \
  -d '{"indices":"prod-app-logs-*","include_global_state":false}'

# List snapshots / check status
curl -sk -u $AUTH "$OS/_snapshot/acme-s3-repo/_all?pretty"

# Restore under archive-* names (never overwrites live indices)
curl -sk -u $AUTH -XPOST \
  "$OS/_snapshot/acme-s3-repo/<snapshot>/_restore?wait_for_completion=true" \
  -d '{"indices":"prod-app-logs-*",
       "rename_pattern":"prod-app-logs-(.+)",
       "rename_replacement":"archive-prod-app-logs-$1",
       "include_global_state":false}'
```

---

## 6. Alerting (live)

**k8s CronJob `opensearch-alert-check`** — namespace `monitoring` on the RKE2 cluster (masters 192.0.2.21–23, kubeconfig `/etc/rancher/rke2/rke2.yaml`).

- **Schedule:** every 5 minutes · **Pinned to worker `k8s-node-01` (192.0.2.25)** — the only node with `api.telegram.org` egress
- **Image:** `registry.example.com/mirror/redis:7-alpine` (internal mirror)
- **Script:** ConfigMap `opensearch-alert-check-script` → `/check/check.sh`
- **Secrets:** Secret `opensearch-alerts` (env-injected, never in script/logs)

### Checks (each run)

| Check | Threshold | Severity |
|---|---|---|
| Cluster health ≠ green / unreachable | any | CRIT |
| Host disk usage | ≥80% WARN · ≥90% CRIT | WARN/CRIT |
| Newest span age (ingest pipeline alive) | >20 min | CRIT |
| VM/node scrape targets down (Prometheus `up`, all ~19 bank VMs) | any `up=0` | CRIT |
| Prometheus unreachable (VM monitoring blind) | query fails | WARN |
| Per-VM memory % | ≥85% WARN · ≥95% CRIT | WARN/CRIT |
| Per-VM disk % (worst real filesystem) | ≥80% WARN · ≥90% CRIT | WARN/CRIT |
| Per-VM load15 ÷ CPU count | ≥1.5× WARN · ≥3× CRIT | WARN/CRIT |
| ISM transition failures on `otel-*` indices (`_ism/explain`, `"failed":true`) | any | WARN |

- **Delivery:** Telegram bot `@acmeobservabilitybot` → supergroup **AcmeObservability** (`chat_id -XXXXXXXXXX` in Secret `opensearch-alerts`; if the group is ever recreated/migrated, update `tg-chat` — see Changes_Log)
- **Throttle:** same alert max **1×/4h**; state persisted via hostPath `/var/lib/opensearch-alert-state` on wo2
- **Self-heal:** if ISM history indices get `replicas=1` (plugin bug), script auto-sets `replicas=0` + sends one INFO notice
- TLS: `--no-check-certificate` used inside pod (internal CA not in pod trust store — acceptable for internal monitoring)

### Ops commands (on master .21)

```bash
sudo KUBECONFIG=/etc/rancher/rke2/rke2.yaml /var/lib/rancher/rke2/bin/kubectl \
  get cronjob,configmap,secret -n monitoring | grep opensearch
sudo ... kubectl get jobs -n monitoring | grep opensearch-alert   # run history
sudo ... kubectl create job --from=cronjob/opensearch-alert-check test-x -n monitoring  # force run
sudo ... kubectl logs job/<name> -n monitoring                  # see check output
```

---

## 7. Security (FGAC)

### Users & roles

| User | Type | Role | Access |
|---|---|---|---|
| `admin` | human | `all_access` | Full cluster admin |
| `user` | human | `logs_viewer` | Read-only: search/mappings on `prod-app-logs-*`, `otel-v1-apm-*`, `otel-v2-apm-*`, `.kibana*` |
| `kibanaserver` | service | `kibana_server` | Dashboards backend |
| `dp_writer` | service | `ingest_writer` | Write indices + ISM/template perms (see note) |

- TLS on 8113/9300 with proper CA (`certs/node.pem`, `root-ca.pem`); node DN `CN=obs-server-01,OU=Observability,O=AcmeBank,C=ET`
- Admin client cert: `CN=opensearch-admin` — works for `/_plugins/_security/api/*` REST calls and `securityadmin.sh`
- `allow_default_init_securityindex: false` — security config built from staged files, not demo defaults

### Audit logging — WORKING (fixed 2026-11-30)

- `audit.yml`: enabled, REST+transport, ignores `kibanaserver` + AUTHENTICATED/GRANTED_PRIVILEGES
- **Sink:** `plugins.security.audit.type: log4j` in `opensearch.yml` → logger `security_audit` → RollingFile appender in `log4j2.properties`
- **Output:** `/var/log/opensearch/acme-prod-logs_security_audit.log` — JSON records (user, action, indices, remote address, timestamp), daily rotation, 30 files kept
- Captures: API auth success/failure, searches, writes/deletes, config changes, privilege denials. Does NOT capture: banking app logins (Keycloak/app logs), OS SSH logins.

### Known security notes

- `dp_writer` password is plaintext in `/opt/data-prepper/pipelines/pipelines.yaml`
- `ingest_writer` role can write ISM policies + index templates (broader than pure ingest needs)
- SeaweedFS S3 on 192.0.2.11:7222 is unauthenticated — owned by security/network team, outside observability scope
- `observability-search` (:8088) has no own auth — relies on network segmentation; uses least-privilege `user` creds server-side

---

## 8. Access & Credentials

| Service | Endpoint | Auth |
|---|---|---|
| OpenSearch API | `https://192.0.2.10:8113` | basic auth (`admin`/`user`) or admin client cert |
| Dashboards | `https://192.0.2.10:4510` | same users |
| Dev search UI | `http://192.0.2.10:8088` | none (internal network) |
| Prometheus | `http://192.0.2.10:8183` | — |
| Grafana | `https://192.0.2.10:2111` | — |
| Host SSH | `user@192.0.2.10` | password = sudo password |
| MinIO API/console | `192.0.2.11:8121` / `:8122` | `os-snapshot` (bucket-scoped) or `minio_admin` |
| Telegram alerts | `@acmeobservabilitybot` | token in k8s Secret `monitoring/opensearch-alerts` |

**All credentials are collected in `credentials.md` in this folder — move to the bank password vault and delete the file.**

---

## 9. Operations

### Daily health check (5 min)

```bash
OS="https://192.0.2.10:8113"; AUTH="admin:<password>"

curl -sk -u $AUTH "$OS/_cluster/health?pretty" | grep -E 'status|active_shards|unassigned'
curl -sk -u $AUTH "$OS/_cat/nodes?v&h=name,heap.percent,ram.percent,disk.used_percent"
ssh user@192.0.2.10 'df -h /data; systemctl is-active opensearch opensearch-dashboards data-prepper observability-search'
# Ingestion alive? newest doc should be <5 min old:
curl -sk -u $AUTH -XPOST "$OS/prod-app-logs-*/_search?size=1" \
  -H 'Content-Type: application/json' \
  -d '{"sort":[{"timestamp":"desc"}],"_source":["timestamp","serviceName"]}'
```

Expected: green cluster, heap <80%, disk <80%, all services `active`, fresh logs flowing.

### Common tasks

```bash
# Search app logs (alias)
curl -sk -u $AUTH -XPOST "$OS/logs-application/_search?size=100" \
  -H 'Content-Type: application/json' \
  -d '{"query":{"bool":{"filter":[{"term":{"level.keyword":"ERROR"}}]}},"sort":[{"timestamp":"desc"}]}'

# Trace lookup
curl -sk -u $AUTH -XPOST "$OS/otel-v1-apm-span-*/_search" \
  -H 'Content-Type: application/json' \
  -d '{"size":100,"query":{"term":{"traceId":"<32-hex-id>"}}}'

# ISM status
curl -sk -u $AUTH "$OS/_plugins/_ism/policies?pretty"
curl -sk -u $AUTH "$OS/_plugins/_ism/explain/<index>?pretty"

# Audit log tail
ssh user@192.0.2.10 'sudo tail -f /var/log/opensearch/acme-prod-logs_security_audit.log'
```

### Restart order (dependencies matter)

```bash
sudo systemctl restart opensearch              # ~60-90s — wait for green FIRST
sudo systemctl restart opensearch-dashboards
sudo systemctl restart data-prepper            # only after OpenSearch healthy
sudo systemctl restart observability-search
```

⚠️ Data Prepper's buffer is memory-only — never restart it before OpenSearch is healthy. Fluent Bit disk-buffers up to 1 GB/node and replays after recovery (logs not lost; trace spans may gap).

### Incident quick reference

| Symptom | First checks |
|---|---|
| Cluster RED/yellow | `_cluster/health?level=indices`, `_cat/shards` unassigned, `journalctl -u opensearch`, `df -h /data` |
| Disk filling | `_cat/indices?v&s=store.size:desc` → confirm archive timer ran (`systemctl list-timers opensearch-archive.timer`, `~/opensearch-archive.log`) |
| No new logs/spans | Fluent Bit pods → `data-prepper` service/journal → DP :2021/:21890 → OpenSearch health |
| Dashboards/app down | `systemctl restart opensearch-dashboards` / `observability-search`; `journalctl -u <svc>` |
| OOM/startup fail | `journalctl -u opensearch -n 100`; heap fixed `-Xms8g -Xmx8g` — ~35% of host's 23 GB RAM (vendor doc wrongly said 8 GB host; verified 2026-12-01) |

Single-node reality: any primary shard failure = red. Recovery = fix the cause; archived snapshots are the data safety net.

---

## 10. Custom App — observability-search

- `http://192.0.2.10:8088` — developer UI correlating traces ↔ logs by traceId / phone / account / service / route
- `/opt/observability-search/app.py` (~105 KB single-file Python, stdlib only) + `/etc/observability-search/observability-search.env`
- Connects as `user` (viewer — least privilege ✅); password via systemd credential
- Hardened unit: DynamicUser, NoNewPrivileges, ProtectSystem=strict
- Full details: `Observability_Search_App.md`

---

## 11. Design decisions (why it is what it is)

| Decision | Rationale |
|---|---|
| Single node, no HA | Bank decision — observability is not on the transaction path; Fluent Bit buffers through outages; MinIO snapshots provide data protection |
| `replicas=0` everywhere | Single node cannot allocate replicas; `cluster.default_number_of_replicas: 0` set cluster-wide |
| Logs → MinIO archive at 30d, traces → ISM delete | Logs are business records (keep); traces are debug telemetry (delete). Spans 14d, maps 30d |
| Alerting via k8s CronJob + Telegram | Alerting plugin can't see host metrics and can't alert when .38 is fully dead; CronJob runs from the cluster and covers host health too. Temporary channel until bank provides email/Slack |
| Audit → log4j file sink | Simple, no index-space cost, standard audit-trail practice; file rotates daily ×30 |
| Credentials in keystore/env, not config | MinIO creds in OpenSearch keystore; audit/token in k8s Secret; remaining plaintext: DP password in `pipelines.yaml`, passwords in `credentials.md` pending vault migration |
| Dashboard auto-refresh staggered | 15 boards were refreshing every 30s — excessive query load. Now: Real-Time Channel Performance 30s; 5 health/infra boards 1min; 9 boards 5min; 2 boards no auto-refresh |
