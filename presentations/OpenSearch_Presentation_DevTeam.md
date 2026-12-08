# Acme Bank — OpenSearch Observability Platform
## Presentation for Dev Team & Team Lead

**Cluster:** `acme-prod-logs` @ `192.0.2.10` — OpenSearch 3.6.0 + Data Prepper 2.16.0
**Date:** 2026-12-07 · **Presenter:** [you]

---

## Slide 1 — Title

**Centralized Observability: Logs, Traces & Metrics for Acme Bank Production**
- One cluster. All services. Full request tracing.
- Live since Nov 2026 · Single node today · HA planned

---

## Slide 2 — The Problem We Solved

| Before | After |
|---|---|
| Logs scattered across ~19 VMs, 8 k8s namespaces | One searchable cluster |
| No request tracing across services | traceId correlation end-to-end |
| No alerting — issues found by customers | Telegram alerts every 5 min |
| No retention policy — disk grows forever | ISM auto-delete + monthly archive |
| No audit trail for security events | Full FGAC audit log |

---

## Slide 3 — Architecture (the one diagram to remember)

```
APPS (k8s .21-.26, ~40 services)
   │ logs (stdout)        │ traces (OTLP)
   ▼                      ▼
Fluent Bit          OTel agent (per app)
   │                      │
   ▼                      ▼
Data Prepper :2021   Data Prepper :21890
   │                      │
   └──────► OpenSearch :8113 ◄────┘
              │
   ┌──────────┼──────────────┐
   ▼          ▼              ▼
Dashboards  Dev UI       Prometheus/Grafana
:4510       :8088        :8183/:2111
   
ALERTS: CronJob every 5min → Telegram @acmeobservabilitybot
        (checks OpenSearch + ALL 19 VMs)
BACKUP: systemd timer Sun 02:00 → snapshot → MinIO .39
```

**Key point:** Data Prepper is the ONLY writer. Everything else reads.

---

## Slide 4 — What Data We Store

| Data type | Index pattern | Volume | Retention |
|---|---|---|---|
| App logs | `prod-app-logs-YYYY.MM.DD` | ~1.3 GB/day | ~30d local → MinIO archive |
| Trace spans | `otel-v1-apm-span-*` | ~430 MB/index | **14 days** (ISM delete) |
| Service maps | `otel-v2-apm-service-map-*` | small | **30 days** |
| Top queries | `top_queries-*` | small | ISM |

**Self-cleaning:** ISM policies auto-delete old indices — disk stays flat.
Archive job snapshots expired logs to MinIO before deleting local.

---

## Slide 5 — How Logs Flow (the pipeline)

```
App prints log → Fluent Bit ships → Data Prepper :2021
  → grok patterns parse fields (15 patterns, first match wins)
  → serviceName + traceId extracted
  → sink → prod-app-logs-YYYY.MM.DD
```

**The traceId fix (Nov 30):** added 3 grok patterns for `[traceId:xxx]` colon format — this is what powers log↔trace correlation.

---

## Slide 6 — How Traces Flow

```
App OTel agent → OTLP → Data Prepper :21890
  → otel_traces processor
  → TWO sinks:
      otel-v1-apm-span-*       (raw spans)
      otel-v2-apm-service-map-* (who-calls-whom topology)
```

**No OTel collector** — apps send directly to Data Prepper. Any standard OTel SDK works (Java agent 2.x recommended).

---

## Slide 7 — Dev-Facing Tool: observability-search :8088

**This is what developers actually use daily.**

- Search by **phone number** (any format: 09…, 251…, +251…, spaces)
- Search by **account number**
- Search by **traceId** → full request journey across services
- Search by service / route / log content
- Combines logs + traces in one view

**Live demo:** search a real phone → 302 redirect → trace + correlated logs.

**Known limit:** default window is `now-2h` — older data needs `time=now-7d` param.

---

## Slide 8 — Alerting: What Fires and When

CronJob `opensearch-alert-check` every **5 minutes**, pinned to worker wo2 (only node with Telegram egress).

| Check | Threshold | Severity |
|---|---|---|
| Cluster health ≠ green / unreachable | any | CRIT |
| Host disk | ≥80% / ≥90% | WARN/CRIT |
| Trace pipeline dead (no spans) | >20 min | CRIT |
| **VM down** (Prometheus `up=0`) | any | CRIT |
| **VM memory** | ≥85% / ≥95% | WARN/CRIT |
| **VM disk** | ≥80% / ≥90% | WARN/CRIT |
| **VM load15/cores** | ≥1.5× / ≥3× | WARN/CRIT |
| Prometheus unreachable | query fails | WARN |
| ISM transition failures | any | WARN |

**Delivery:** Telegram bot → supergroup **AcmeObservability** (`chat_id -XXXXXXXXXX`).

**Smart features:**
- 4h throttle per alert set (no spam — hash strips volatile values like `mem=87.3`)
- Auto-heal: ISM replica bug → sets `replicas=0` + sends INFO
- Checks run even when cluster is yellow (diagnostics don't disappear when broken)

---

## Slide 9 — Weekly VM Report

CronJob `vm-status-weekly` — **Mondays 08:00 EAT** sends full 19-VM status to the group:

```
observability: Weekly VM Status 2026-12-08
Masters:      UP .21 mem=34% disk=28% load=0.1x ...
Workers:      UP .24-.26 ...
Database:     UP .27-.29 (YugabyteDB) ...
Middleware:   UP .30-.32 ...
...
Overall: ALL 19 VMs HEALTHY
```

---

## Slide 10 — Backup & Archive

**Two layers:**

| Layer | What | Where |
|---|---|---|
| Snapshots | `acme-s3-repo` → MinIO bucket `acme-os-snapshots` | .39:8121 |
| Monthly archive | Sunday 02:00 timer → snapshot old logs → delete local | .38 |

**Restore tested live** — we restored indices to `archive-*` names and verified data integrity.

**Bug fixed this week:** archive script used monthly snapshot names → second run would delete un-backed-up indices. Now unique per run + membership verification before delete.

---

## Slide 11 — Security Posture (recent hardening)

| Item | Status |
|---|---|
| FGAC roles (admin/user/dp_writer/ingest_writer) | ✅ |
| Audit logging → `/var/log/opensearch/*_security_audit.log` | ✅ fixed Nov 30 |
| Data Prepper password | ✅ rotated + moved to `/etc/data-prepper/dp-sink.env` (was plaintext) |
| `pipelines.yaml` secrets | ✅ zero passwords — `${DP_WRITER_PASS}` rendered at startup |
| SeaweedFS S3 (.39:7222) | ✅ auth added — was fully anonymous |
| **Redis** (.30-.32, all 8 instances) | ✅ `redis_app` ACL enforced — anonymous blocked |
| SeaweedFS filer :7777 | ⚠️ still open — needs dev team (filer protocol) |
| `credentials.md` → vault | ⏳ pending |

---

## Slide 12 — Ops: Daily Health Check (5 min)

```bash
# 1. Cluster health
curl -sk -u admin:PASS 'https://192.0.2.10:8113/_cluster/health'

# 2. Indices
curl -sk -u admin:PASS 'https://192.0.2.10:8113/_cat/indices?v&s=index'

# 3. Services on .38
ssh user@192.0.2.10 'systemctl is-active opensearch opensearch-dashboards data-prepper observability-search prometheus grafana'

# 4. Disk
ssh user@192.0.2.10 'df -h /data'

# 5. Alert job history (on .21)
kubectl -n monitoring get jobs | grep opensearch-alert
```

**Expected:** green cluster, heap <80%, disk <80%, all services active, fresh logs flowing.

---

## Slide 13 — Known Limitations (honest slide — builds trust)

| Limitation | Impact | Plan |
|---|---|---|
| **Single node** | .38 dies → rebuild from snapshots (~hours) | 3-VM HA cluster (Improvement Plan §4) |
| SeaweedFS filer :7777 open | ~7 services use it, anonymous file access | Needs dev team auth update |
| `ingest_writer` role over-privileged | Can write ISM policies, not just ingest | Narrow via securityadmin.sh (needs admin cert) |
| `:8088` dev UI no auth | Internal network only — acceptable for now | Add auth if exposed externally |
| Prometheus-blind alerts | If Prometheus dies, VM checks skip | WARN alert covers this |

---

## Slide 14 — Roadmap

| Priority | Item | Owner |
|---|---|---|
| P1 | HA: 3 dedicated OpenSearch VMs → replicas=1 → green cluster | Infra + this team |
| P1 | SeaweedFS filer auth (.39:7777 + 22.93:6677) | Dev team + infra |
| P2 | `ingest_writer` role narrowing | Needs admin cert |
| P2 | credentials.md → vault | Security team |
| P2 | Second snapshot copy to .39 `/backup` volume | This team |
| P3 | OTel SDK version pinning across apps | Dev team |

---

## Slide 15 — Documentation & Handover

Everything documented in `/home/work/Documents/acme/opensearch /`:

| Doc | Purpose |
|---|---|
| `Acme_OpenSearch_Final_docmntaions.md` | **Main reference** — architecture, data flows, ops, §11 design decisions |
| `OpenSearch_Changes_Log.md` | Every change ever made — date, problem, fix, verification, rollback |
| `OpenSearch_Runbook.md` | Day-2 ops — health checks, incidents, restart order |
| `Acme_OpenSearch_Security_FGAC.md` | Users, roles, permissions detail |
| `Observability_Search_App.md` | :8088 UI internals |
| `acme--scripts/` | All live scripts (check.sh, app.py, archive, pipelines.tmpl, redis-acl) |
| `credentials.md` | All secrets (→ vault pending) |
| `tackover time/` | Historical takeover-era docs (proposals, drafts) |

---

## Slide 16 — Live Demo Script (if time permits)

1. **OpenSearch health:** `curl -sk -u admin:PASS https://192.0.2.10:8113/_cluster/health` → green
2. **Dev UI:** `http://192.0.2.10:8088` → search a phone number → show trace+logs
3. **Indices:** `_cat/indices` → show daily log indices + otel spans
4. **Telegram:** show AcmeObservability group — recent alerts
5. **Retention proof:** `GET _plugins/_ism/policies` → show delete policies

---

## Slide 17 — Q&A Prep

| Question | Answer |
|---|---|
| "What if .38 dies?" | Single node — rebuild from MinIO snapshots in hours; HA plan documented |
| "How much disk?" | ~44G/442G used, ~1.3GB/day growth, ISM caps it |
| "Who can access dashboards?" | FGAC users (admin/user); :8088 is internal-only |
| "Alert fatigue?" | 4h throttle + WARN/CRIT levels + weekly summary |
| "Cost?" | Runs on existing VMs — no new licenses |
| "Why not Elastic?" | OpenSearch = OSS fork, no license cost, same API |
| "Data privacy?" | Internal cluster only, FGAC, audit logging on |
| "How do I add a new service?" | OTel agent → :21890 for traces; logs auto-collected via Fluent Bit; grok pattern if custom format |

---

## Appendix — Key Numbers to Memorize

- **OpenSearch:** 3.6.0, single node, heap 8g/23GB RAM
- **Data Prepper:** 2.16.0, ports 2021 (logs) + 21890 (traces)
- **Indices:** ~113 shards, replicas=0 (single node)
- **Growth:** ~1.3 GB/day, disk 11% used
- **Alert CronJob:** every 5min, 6+ checks, 4h throttle
- **VMs monitored:** 19 across k8s/db/middleware/analytics/web/identity/observability/storage
- **Retention:** logs ~30d+archive, spans 14d, service-maps 30d
- **Scripts:** 4 live (app.py, check.sh, monthly-archive.sh, pipelines.tmpl)
