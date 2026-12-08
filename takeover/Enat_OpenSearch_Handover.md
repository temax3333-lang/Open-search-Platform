# Acme Bank — OpenSearch Platform Handover

**Date:** 2026-11-27
**Prepared by:** Devops-team
**Status:** Current-state documentation of what the vendor deployed. Verified against the live cluster on 2026-11-26.
**Scope:** OpenSearch only. Prometheus/Grafana run separately (see `documentation/` for those).

---

## 1. What This Platform Is

A centralized observability stack that collects **logs, traces, and service maps** from the Acme Bank production environment into a single OpenSearch cluster, viewable through OpenSearch Dashboards.

Three data types flow in:

| Signal | Source | Index pattern | Volume |
|---|---|---|---|
| Application + platform logs | Fluent Bit → **Data Prepper** `log-pipeline` (:2021) | `prod-app-logs-*` (daily) | ~550 MB/day, ~9.2M+ docs |
| Distributed traces (spans) | Apps (OTel SDK) → **Data Prepper** `trace-entry-pipeline` (OTLP :21890) | `otel-v1-apm-span-*` (ISM rollover) | ~2M spans, ~20 indices × ~430 MB |
| Service maps | Data Prepper `service-map-pipeline` (60s window) | `otel-v2-apm-service-map-*` (ISM rollover) | 20 rollover indices |
| Top queries | OpenSearch Query Insights | `top_queries-*` (daily) | ~1K docs/day |
| Custom dev search UI | `observability-search.service` (Python, :8088) | queries logs + traces | undocumented by the vendor |

**Key point:** Metrics stay in **Prometheus + Grafana** (192.0.2.10:8183 / :2111). OpenSearch holds logs, traces, and dashboards built on them. Do not look for Prometheus metrics inside OpenSearch.

---

## 1.1 Architecture & Data Flow

Full diagrams (system architecture, log/trace pipelines, request traceId correlation, ports) live in the companion file:

**→ [`Acme_OpenSearch_Architecture.md`](./Acme_OpenSearch_Architecture.md)**

TL;DR: everything runs on one VM (192.0.2.10). Fluent Bit and OTel-instrumented apps feed **OpenSearch Data Prepper** (logs :2021, traces :21890), which writes `prod-app-logs-*`, `otel-v1-apm-span-*`, and `otel-v2-apm-service-map-*` into the single-node OpenSearch cluster. Dashboards (:4510) and a custom dev search UI (:8088) read from it. Prometheus/Grafana run alongside for metrics.

---

## 2. Cluster Facts

| Item | Value |
|---|---|
| Cluster name | `acme-prod-logs` |
| Version | OpenSearch **3.6.0** (tar install, build 2026-04-04, Lucene 10.4) |
| Node | `obs-server-01` — single node, roles `dimr` (data, ingest, master, remote) |
| Host | 192.0.2.10 |
| API | `https://192.0.2.10:8113` |
| Dashboards | `https://192.0.2.10:4510` |
| Health | **YELLOW** — see Known Issues |
| Disk | 18.7 GB indices / 441.8 GB total, 13.9% used (380 GB free) |
| RAM | 84% used, JVM heap only 7% (healthy) |

**Plugins installed (all standard 3.6.0):** alerting, anomaly-detection, ISM (index-management), notifications, observability, security, security-analytics, ML, neural-search, SQL, reports-scheduler, job-scheduler, performance-analyzer, and others. Everything needed for alerting/ISM/security is present — just not fully configured (see Gaps).

### Host-level layout (192.0.2.10, Ubuntu 22.04, SSH user `user` + sudo)

All observability components run as **systemd services on this one VM** (not Kubernetes):

| Service | Binary/path | Port | Purpose |
|---|---|---|---|
| `opensearch.service` | `/opt/opensearch/opensearch-3.6.0` (tar) | 8113 HTTP / 9300 transport | Search engine |
| `opensearch-dashboards.service` | `/opt/opensearch-dashboards/...-3.6.0` | 4510 | Web UI |
| `data-prepper.service` | `/opt/data-prepper` (2.16.0) | 2021 (logs HTTP), 21890 (OTLP), 4900/4994 (internal) | Log + trace ingestion |
| `observability-search.service` | `/opt/observability-search/app.py` | 8088 | Custom dev trace↔log search UI |
| `prometheus.service` | system | 8183 | Metrics (separate stack) |
| `grafana-server.service` | system | 2111 | Dashboards (separate stack) |
| `node_exporter.service` | system | 8004 | Host metrics → Prometheus |

**Key config files:**
- `/opt/opensearch/opensearch-3.6.0/config/opensearch.yml` — `cluster.name: acme-prod-logs`, `discovery.type: single-node`, `network.host: 192.0.2.10`, `http.port: 8113`, `path.data: /data/opensearch`, `path.logs: /var/log/opensearch`, `bootstrap.memory_lock: true`, TLS via `certs/node.pem` + `root-ca.pem` (proper CA, not demo certs), FGAC admin DN `CN=opensearch-admin`
- JVM heap: `-Xms8g -Xmx8g -XX:MaxDirectMemorySize=4g` (set via systemd, overrides jvm.options defaults)
- `/etc/opensearch-deployment/deployment.env` — **identity model doc**: `OS_ADMIN_USER=admin`, `OS_VIEWER_USER=user` (role `logs_viewer`), `OSD_SERVICE_USER=kibanaserver`, `DP_SERVICE_USER=dp_writer` (role `ingest_writer`); index patterns `prod-app-logs-*`, `otel-v1-apm-*`, `otel-v2-apm-*`
- `/opt/data-prepper/pipelines/pipelines.yaml` — all ingestion logic (see §3)
- `/opt/opensearch-security-staging/` — security plugin staging area (pki, extracted configs, `pre-cutover-baseline.txt`, `recovery-path.txt`) — evidence the vendor staged a security cutover
- `/etc/observability-search/observability-search.env` — custom app config

---

## 3. Data Pipeline (how data arrives)

### Logs — Fluent Bit
- Fluent Bit runs on the Kubernetes cluster collecting container stdout/stderr across namespaces.
- Each log doc carries `kubernetes.*` fields (namespace, pod, container, image, host) + parsed fields (`level`, `logger`, `message`, `traceId`, `spanId` where present, `serviceName`, `environment: production`, `timestamp`).
- The index template `standard-application-platform-logs` applies to `prod-app-logs-*` and defines two aliases:
  - **`logs-application`** — app namespaces: `app-hub, backoffice, inquiry, internet-banking, taf-app, taf-flink, transferhub, ussd, ussd-push-payment, wallet`
  - **`logs-platform`** — infra namespaces: `cattle-*, cert-manager, fleet-default, kube-system, longhorn-system, monitoring`
- Fluent Bit config details: `documentation/Kubernetes_Production_Logging_Runbook_Fluent_Bit_OpenSearch.pdf`

### Traces — OpenSearch Data Prepper (not a standalone OTel collector)
- **Data Prepper 2.16.0** (`/opt/data-prepper`, systemd `data-prepper.service`) is the OTLP endpoint. Apps send OTLP directly to **port 21890** — there is no separate OTel collector in the prod path.
- `pipelines.yaml` defines 3 cooperating pipelines:
  - `trace-entry-pipeline` — source `otel_trace_source:21890`, fans out to:
  - `trace-raw-pipeline` — `otel_traces` processor → sink OpenSearch `index_type: trace-analytics-raw` → `otel-v1-apm-span-*`
  - `service-map-pipeline` — `otel_apm_service_map` processor (60s window, state in `/opt/data-prepper/data/otel-apm-service-map/`) → sink `index_type: otel-v2-apm-service-map` → `otel-v2-apm-service-map-*`
- Span fields: `traceId`, `spanId`, `serviceName`, `durationInNanos`, `startTime`/`endTime`, `span.attributes.http@route`, `events.attributes.*`
- Service naming (8 groups): `wallet-` `mobile-` `ib-` `ussd-` `taf-` `inquiry-` `thub-` `backoffice-`
- pipelines.yaml has dated backups (`*.bak.20261107-*`, `*.before-*`) showing the vendor iterated on it Nov 7.

### Logs — Data Prepper `log-pipeline`
- Source: HTTP **port 2021** (ssl:false, internal). Fluent Bit on the k8s cluster POSTs logs here.
- `log-pipeline` processors:
  1. `add_entries` — derives `serviceName` from `kubernetes.labels.observability-service` → `kubernetes.labels.app` → `kubernetes.container_name` (first non-null wins)
  2. `grok` — **15+ log-format patterns** extracting `traceId`, `spanId`, `level`, `appTimestamp`, `logger`, `thread`, `message`, k8s fields etc. `break_on_match: true` — order matters, first match wins
  3. `add_entries` — maps `klogLevel` (I/W/E/F) → `level` (INFO/WARN/ERROR/FATAL) when level absent
- Sink: OpenSearch `index: prod-app-logs-%{yyyy.MM.dd}` as user `dp_writer` (password in pipelines.yaml — do not copy).
- Buffer: bounded_blocking 10240 / batch 160, 2 workers.

### Custom app — `observability-search.service` ("Developer Observability Search")
- `/opt/observability-search/app.py` — **~105 KB single-file Python HTTP app**, systemd service, hardened unit (DynamicUser, NoNewPrivileges, ProtectSystem=strict).
- Listens on **192.0.2.10:8088**; env at `/etc/observability-search/observability-search.env`.
- Purpose: developer-facing trace↔log correlation UI — given a traceId it pulls the matching spans AND the related `prod-app-logs-*` entries (env defines `TRACE_INDEX=otel-v1-apm-span*`, `LOG_INDEX=prod-app-logs-*`, `LOG_EXPLORE_SOURCE=logs-application`).
- Connects to OpenSearch as user `user` (viewer) with password via systemd credential; links out to Dashboards workspace `J3xLz6` and two saved data views.
- Iteration backups in the dir (`app.py.before-endpoint-correlation-*`, `.before-phone-correlation-*`, `.pre-production`) show active development through Nov 13.
- **This component is NOT in any the vendor doc** — treat app.py + its env file as the source of truth.

### Query Insights
- OpenSearch Query Insights writes daily `top_queries-*` indices (~1K docs/day) capturing top-N queries per data stream — useful for spotting expensive searches.

---

## 4. Index Inventory (verified 2026-11-26)

| Pattern | Count | Docs | Size each | Notes |
|---|---|---|---|---|
| `prod-app-logs-YYYY.MM.DD` | ~20 daily | 0.6M–4.6M | 180–955 MB | **No ISM policy attached — grows forever** |
| `otel-v1-apm-span-NNNNNN` | ~20 | ~550K–690K | 330–450 MB | ISM rollover policy (`raw-span-policy`), rollover only, no delete |
| `otel-v2-apm-service-map-NNNNNN` | 20 | varies | ~140–550 KB | ISM rollover policy (`otel-v2-apm-service-map-policy`) |
| `top_queries-*` | 8 daily | ~1K | ~300–500 KB | system-managed |
| `.kibana_3` | 1 | ~740 | ~250 KB | all dashboards/saved objects |
| `.opendistro_security`, `.ql-datasources`, etc. | — | — | tiny | system indices |

Total: **77 indices**, ~18.7 GB.

---

## 5. Dashboards (17 — all present in `.kibana_3`)

**Application / channel:**
- Real-Time Channel Performance (USSD + Mobile, 12 panels, 30s refresh)
- Application Performance
- Deployment & Workload Health

**Infrastructure (Prometheus metrics rendered as OpenSearch dashboards):**
- Infrastructure Health (high-level overview)
- Kubernetes Platform Health
- Kubernetes Infrastructure — 6 Nodes (nodes 21–26)
- Kubernetes Masters / Kubernetes Workers
- Supporting Infrastructure — 13 Servers (nodes 27–39)
- Database Servers (nodes 27–29)
- Redis & Kafka (nodes 30–32)
- PostgreSQL TAF (nodes 33–34)
- Keycloak (36), Keycloak IB (37)
- Nginx (35)
- MinIO & SeaweedFS (39)
- Observability (node 38)

**Index patterns (6):** `otel-v1-apm-span-*` (traces), `otel-v2-apm-service-map*` (service map), Application Logs (`otelLogs` signal → `logs-application`/`logs-platform` aliases), plus legacy `.kibana` index patterns.

Note: infra dashboards visualize **Prometheus metrics** (nodes 21–39 = the 19 production machines + k8s nodes) — they exist as OpenSearch dashboard objects backed by metrics data.

---

## 6. ISM (Index State Management) Policies

| Policy | Pattern | Behavior |
|---|---|---|
| `acme-log-retention` | `acme-*`, `logs-*` | hot → **delete at 30d**. ⚠️ Does NOT match `prod-app-logs-*` — effectively unused |
| `raw-span-policy` | `otel-v1-apm-span-*` | rollover only — **no delete transition** |
| `otel-v2-apm-service-map-policy` | `otel-v2-apm-service-map-*` | rollover only — **no delete transition** |

**Consequence:** app logs and span data grow unbounded (~16+ GB/month combined at current rates). Disk has ~380 GB free → roughly 18–24 months headroom, but retention must be agreed with the bank (policy comment says 30d is the proposed starting point, pending confirmation).

---

## 7. Alerting & Security — Current Reality

- **Alerting monitors: 0.** The alerting plugin is installed but no monitors exist. `documentation/alerting-documentation.md` is a *design spec* (16 alert definitions, PromQL examples, routing, on-call) — treat it as requirements, not deployed state.
- **Notification channels:** unverified — docs reference email/Slack/SMS but no destination config confirmed. Test before relying on it.
- **FGAC users:** `admin` (full access) and `user` (restricted — lacks `cluster:monitor/health`). Internal-users API returned empty under admin — role mappings need a proper audit.
- **TLS:** enabled (HTTPS on 8113/4510). Audit logging: not yet verified.
- **Snapshots:** `_snapshot/_all` returns `{}` — **no snapshot repository configured**. Backup/restore doc exists but no repo registered.

---

## 8. Access & Credentials

Credentials are stored in `documentation/important info` and `documentation/alerting-documentation.md` (also in this folder's plan doc references). Do not copy secrets into new docs — reference the source file.

| Service | Endpoint | Notes |
|---|---|---|
| OpenSearch API | https://192.0.2.10:8113 | basic auth, FGAC enabled |
| OpenSearch Dashboards | https://192.0.2.10:4510 | same auth |
| Prometheus | http://192.0.2.10:8183 | separate stack |
| Grafana | https://192.0.2.10:2111 | separate stack |
| Host SSH | 192.0.2.10 | user `user` (sudo works with same password); all services systemd-managed |
| Dev search UI | http://192.0.2.10:8088 | `observability-search.service` — trace↔log correlation |

Network: on-site `10.0.0.1/24` via gateway `10.0.0.1` (see `documentation/important info` for routes).

---

## 9. Known Issues / Gaps (documented, NOT yet fixed)

| # | Issue | Risk | Status |
|---|---|---|---|
| 1 | App logs have no retention policy (`prod-app-logs-*` unmatched) | Disk fills ~16 GB/mo unbounded | Awaiting bank retention decision |
| 2 | Span/service-map ISM policies rollover but never delete | Same unbounded growth | Pending same decision |
| 3 | **Zero alerting monitors** | No proactive alerting — deck's #1 next-phase item | Not started |
| 4 | Cluster YELLOW — single node, rep:1 everywhere, 82 unassigned shards | No redundancy; masks real shard failures | Plan: add 2nd node |
| 5 | No snapshot repository configured | No backup/restore capability despite runbook | Not verified/configured |
| 6 | FGAC role audit incomplete | Access review pending (deck mentions "final production access review in handover") | deployment.env gives identity model; needs API audit |
| 7 | `acme-log-retention` policy pattern mismatch | Dead policy — confusing for future admins | Fold into fix #1 |
| 8 | `observability-search` custom app undocumented | 105KB app.py is single point of knowledge; no docs, no tests | Document or fold into standard tooling |
| 9 | `pipelines.yaml` contains `dp_writer` password in plaintext | Secret in config file on host | Move to env/credential pattern like observability-search uses |
| 10 | `discovery.type: single-node` in opensearch.yml | Blocks adding node 2 without config change | Part of HA plan |

---

## 10. Useful Day-2 Commands

```bash
OS="https://192.0.2.10:8113"; AUTH="admin:<password>"

# Health / nodes
curl -sk -u $AUTH "$OS/_cluster/health?pretty"
curl -sk -u $AUTH "$OS/_cat/nodes?v"

# Indices by size
curl -sk -u $AUTH "$OS/_cat/indices?v&s=store.size:desc"

# ISM explain (does an index have a policy?)
curl -sk -u $AUTH "$OS/_plugins/_ism/explain/prod-app-logs-2026.11.25?pretty"

# List ISM policies
curl -sk -u $AUTH "$OS/_plugins/_ism/policies?pretty"

# Alerting monitors
curl -sk -u $AUTH -XPOST "$OS/_plugins/_alerting/monitors/_search?size=100" \
  -H 'Content-Type: application/json' -d '{"query":{"match_all":{}}}'

# Dashboards saved objects
curl -sk -u $AUTH -XPOST "$OS/.kibana_3/_search?size=30" \
  -H 'Content-Type: application/json' -d '{"query":{"term":{"type":"dashboard"}}}'

# Search app logs (alias)
curl -sk -u $AUTH -XPOST "$OS/logs-application/_search?size=5" \
  -H 'Content-Type: application/json' \
  -d '{"query":{"match":{"level.keyword":"ERROR"}}}'
```

---

## 11. Documentation Map (what the vendor left)

| File | Contents | Quality |
|---|---|---|
| `Acme_Bank - Observability Management.pptx` | Nov-12 management briefing | Accurate vs. live state |
| `documentation/alerting-documentation.md` | 16-alert spec, routing, on-call | **Spec, not deployed** |
| `documentation/deployment-runbook.md` | k8s deploy/rollback procedures | Good |
| `documentation/backup-restore-procedures.md` | Backup/restore | ⚠️ No snapshot repo found — verify |
| `documentation/acme-production-architecture.md` | Topology/inventory | Template — mostly "Not collected" |
| `documentation/troubleshooting-guide.md` | Common issues | Review before relying |
| `documentation/Kubernetes_Production_Logging_Runbook_Fluent_Bit_OpenSearch.pdf` | Fluent Bit pipeline | Primary pipeline reference |
| `documentation/opensearch_export_2026-11-09.csv` | Real log samples | Confirms field structure |
| `documentation/ACME-Production-System-Management-Documentation2.docx` + v1.1–v1.4 | System management docs | Latest = v1.4 |
| `documentation/ACME-Production-System-Operations-Manual.md` | Ops manual (93KB) | Review |
| `uat2-to-uat1/uat2extra/resources/otel-*-config.yaml` | OTel collector configs (UAT) | Reference for prod config |

---

## 12. Next Steps (when ready — all require approval)

1. Confirm retention period with bank → fix ISM patterns + add delete transitions
2. Spec second OpenSearch node → green cluster + real redundancy
3. Verify notification channel → build alerting monitors (cluster health, disk, P99 latency, error rate, service-down)
4. Register snapshot repo (MinIO/SeaweedFS on 192.0.2.11 likely target) → validate restore
5. Complete FGAC audit + access review for bank handover
6. Fill "Not collected" fields in architecture doc; reconcile alerting doc spec vs. reality
