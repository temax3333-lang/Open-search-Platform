# Acme Bank — OpenSearch Architecture & Data Flow

**Date:** 2026-11-27 · Companion to `Acme_OpenSearch_Handover.md`
**Verified against live host 192.0.2.10 and cluster `acme-prod-logs`**

Everything below runs on **one VM: 192.0.2.10** (Ubuntu 22.04), managed by systemd.

---

## 1. System Architecture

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
 │  ┌──────────────────────┐   ┌────────────────────────────┐  │         │
 │  │ trace-entry-pipeline │   │ log-pipeline               │  │         │
 │  │  otel_trace_source   │   │  http source :2021         │  │         │
 │  │       :21890         │   │  grok ×15 patterns         │  │         │
 │  └──────────┬───────────┘   │  klogLevel→level map       │  │         │
 │             │               └─────────────┬──────────────┘  │         │
 │             ▼                             ▼                 │         │
 │  ┌────────────────────┐        ┌───────────────────────┐    │         │
 │  │ trace-raw-pipeline │        │ sink: dataprepper_    │    │         │
 │  │ otel_traces        │        │       writer          │    │         │
 │  └─────────┬──────────┘        └───────────┬───────────┘    │         │
 │            │                               │                │         │
 │            ▼                               ▼                │         │
 │  ┌────────────────────┐        ┌───────────────────────┐    │         │
 │  │ service-map-       │        │ prod-app-logs-        │    │         │
 │  │ pipeline           │        │   %{yyyy.MM.dd}       │    │         │
 │  │ (60s window,       │        │ (daily, ~550MB)       │    │         │
 │  │  sqlite state)     │        └───────────────────────┘    │         │
 │  └─────────┬──────────┘                                     │         │
 └────────────┼────────────────────────────────────────────────┘         │
              │ HTTPS :8113 (TLS, FGAC users)                              │
              ▼                                                            │
 ┌─────────────────────────────────────────────────────────────────────┐  │
 │              OpenSearch 3.6.0  acme-prod-logs (single node)         │  │
 │  otel-v1-apm-span-*  │  otel-v2-apm-service-map-*  │  prod-app-logs-*│ │
 │  top_queries-*       │  .kibana_3 (17 dashboards)   │  ISM policies   │ │
 └───────┬──────────────────┬───────────────────┬───────────────────────┘  │
         │                  │                   │                           │
         ▼                  ▼                   ▼                           │
  ┌─────────────┐   ┌──────────────┐   ┌──────────────────┐                  │
  │ Dashboards  │   │ observability│   │ Data Prepper     │                  │
  │  :4510      │   │ -search :8088│   │ sinks (ingest)   │                  │
  │ (17 boards) │   │ custom dev UI│   │ dataprepper_     │                  │
  └─────────────┘   └──────────────┘   │ writer           │                  │
                                      └──────────────────┘                  │
                                                                          │
  SEPARATE STACK (same VM, Prometheus metrics — NOT in OpenSearch):        │
  node_exporter :8004 ──► Prometheus :8183 ──► Grafana :2111               │
 └─────────────────────────────────────────────────────────────────────┘
```

### Services on 192.0.2.10 (all systemd)

| Service | Path | Port(s) | Role |
|---|---|---|---|
| `opensearch.service` | `/opt/opensearch/opensearch-3.6.0` | 8113, 9300 | Search engine |
| `opensearch-dashboards.service` | `/opt/opensearch-dashboards/...-3.6.0` | 4510 | Web UI |
| `data-prepper.service` | `/opt/data-prepper` (v2.16.0) | 2021, 21890, 4900, 4994 | Log + trace ingestion |
| `observability-search.service` | `/opt/observability-search/app.py` | 8088 | Custom dev trace↔log UI |
| `prometheus.service` | system | 8183 | Metrics |
| `grafana-server.service` | system | 2111 | Metrics dashboards |
| `node_exporter.service` | system | 8004 | Host metrics |

### Identity / security model

From `/etc/opensearch-deployment/deployment.env`:

| Identity | Type | Role |
|---|---|---|
| `admin` | human | cluster admin |
| `user` | human | `logs_viewer` (read-only) |
| `kibanaserver` | service | OpenSearch Dashboards backend |
| `dp_writer` | service | `ingest_writer` (writes indices) |

FGAC admin cert DN: `CN=opensearch-admin,OU=Observability,O=AcmeBank,C=ET` · TLS: proper CA (`certs/node.pem` + `root-ca.pem`), not demo certs.

---

## 2. Data Flow — how a request becomes searchable

### 2a. Logs path

```
K8s container stdout/stderr
        │
        ▼
Fluent Bit (DaemonSet, k8s cluster)
        │  adds kubernetes.* fields (namespace, pod, container, image, host)
        │  HTTP POST
        ▼
Data Prepper log-pipeline  (port 2021)
        │
        ├─ add_entries: serviceName =
        │    kubernetes.labels.observability-service
        │    → kubernetes.labels.app
        │    → kubernetes.container_name
        │
        ├─ grok: 15+ patterns, first match wins (break_on_match)
        │    extracts: traceId, spanId, level, appTimestamp,
        │              logger, thread, message, klogLevel ...
        │
        └─ add_entries: klogLevel I/W/E/F → level INFO/WARN/ERROR/FATAL
        │
        ▼  HTTPS :8113 as dp_writer
prod-app-logs-%{yyyy.MM.dd}   (daily index, ~550 MB/day)
        │
        ├─ alias logs-application  (10 app namespaces)
        └─ alias logs-platform     (infra namespaces)
```

### 2b. Traces path

```
Instrumented service (OTel SDK in app)
        │  OTLP/gRPC
        ▼
Data Prepper trace-entry-pipeline  (otel_trace_source, port 21890)
        │
        ├──────────────────────────┬───────────────────────────┐
        ▼                          ▼                           │
trace-raw-pipeline          service-map-pipeline                │
  otel_traces processor       otel_apm_service_map processor     │
        │                      (60s window, sqlite state)        │
        ▼                      route: SERVICE_MAP events only    │
otel-v1-apm-span-*           ▼                                   │
(trace-analytics-raw        otel-v2-apm-service-map-*            │
 index_type, ISM rollover)                                        │
```

### 2c. End-to-end: one USSD request

```
User dials *127#
   │
   ▼
ussd-gateway ──OTLP span (traceId=abc123)──► Data Prepper :21890
   │                                              │
   │                                              ├─► otel-v1-apm-span-* (raw span)
   │                                              └─► service-map-* (aggregated edges)
   │
   ├─ writes log line containing [trace=abc123 span=...] ──► stdout
   │        │
   │        ▼
   │   Fluent Bit ──HTTP──► Data Prepper :2021
   │                              │  grok extracts traceId=abc123
   │                              ▼
   │                        prod-app-logs-YYYY.MM.DD
   │
   ▼
Developer opens http://192.0.2.10:8088, searches traceId=abc123
   ├─ app.py queries otel-v1-apm-span-* → span tree + per-span timings
   ├─ app.py queries prod-app-logs-*     → correlated application logs
   └─ links to OpenSearch Dashboards workspace J3xLz6 for full trace view
```

### 2d. Dashboards / query path (read side)

```
User ──► https://192.0.2.10:4510 (Dashboards, user=admin/user)
              │  .kibana_3 saved objects: 17 dashboards, 6 index patterns
              ▼
        OpenSearch :8113 ──► indices (logs / spans / service-maps)

Developer ──► http://192.0.2.10:8088 (observability-search, user=user)
              │  app.py → OpenSearch API directly (viewer creds)
              ▼
        span tree + correlated logs + links to Dashboards
```

---

## 3. Index Map

| Index pattern | Writer | Lifecycle | Contents |
|---|---|---|---|
| `prod-app-logs-YYYY.MM.DD` | Data Prepper log-pipeline | **none — grows forever** | parsed app/platform logs |
| `otel-v1-apm-span-NNNNNN` | Data Prepper trace-raw | ISM rollover only | raw spans (~430 MB each) |
| `otel-v2-apm-service-map-NNNNNN` | Data Prepper service-map | ISM rollover only | service topology edges |
| `top_queries-*` | Query Insights | daily | top-N expensive queries |
| `.kibana_3` | Dashboards | system | 17 dashboards, index patterns, saved searches |

---

## 4. Ports Cheat Sheet (192.0.2.10)

| Port | Service | Direction |
|---|---|---|
| 22 | SSH (`user`) | admin access |
| 2021 | Data Prepper log HTTP source | Fluent Bit → ingest |
| 21890 | Data Prepper OTLP trace source | apps → ingest |
| 4900 / 4994 | Data Prepper internal | DP internals |
| 8004 | node_exporter | → Prometheus |
| 8088 | observability-search (custom UI) | developers |
| 8113 | OpenSearch API (HTTPS) | everyone |
| 4510 | OpenSearch Dashboards (HTTPS) | everyone |
| 8183 | Prometheus | metrics |
| 2111 | Grafana | metrics UI |
| 9300 | OpenSearch transport | node-internal |
