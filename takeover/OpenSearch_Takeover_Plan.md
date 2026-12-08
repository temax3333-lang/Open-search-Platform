---
agent: devin-local
session: amenable-raptor
created: 2026-11-26T14:28:24Z
---
# OpenSearch Takeover: Learn-First Phase (Read-Only)

Spend the first days purely understanding what the vendor built at Acme Bank — read-only audit of data pipelines, indices, dashboards, security, and ops — before proposing any changes.

## Context

Vendor (the vendor) built Acme Bank's observability platform; user is taking lead. **User directive: DO NOT change anything for now — spend the first few days understanding what was built.** All work is strictly read-only.

## Verified Facts So Far (live audit, read-only)

**Cluster:** `acme-prod-logs`, OpenSearch 3.6.0, single node `obs-server-01` @ 192.0.2.10:8113 (API) / :4510 (dashboards)
- Health: YELLOW (82 unassigned replica shards — rep:1 on single node)
- Capacity: RAM 84%, heap 7%, disk 14% used / 380GB free
- Indices: `prod-app-logs-*` (daily, ~550MB/day, ~9M docs), `otel-v1-apm-span-*` (~20 rollover, ~430MB each), `otel-v2-apm-service-map-*` (20 rollovers), `top_queries-*` daily, `.kibana_3` (17 dashboards, 6 index patterns, 302 explore objects)
- ISM: `acme-log-retention` targets `acme-*`/`logs-*` (does NOT match prod-app-logs-*); span policies are rollover-only
- Alerting: **0 monitors**; security: `admin` + restricted `user` accounts

## Phase 1: Understand (next few days — READ-ONLY ONLY)

### 1.1 Data pipeline — how data gets in
- [ ] Trace Fluent Bit config (runbook PDF + live ConfigMap on cluster if accessible): which namespaces/containers ship logs, parsers, retry policy
- [ ] Trace OTel collector config (`uat2-to-uat1/uat2extra/resources/otel-collector-config.yaml` exists locally + prod ConfigMap): receivers, processors (batch/memory_limiter), exporters → where spans/metrics go
- [ ] Identify what writes `top_queries-*` indices (observability plugin? custom?)
- [ ] Check index patterns: which 6 exist, what aliases they use (`logs-application`, `logs-platform`)

### 1.2 What's inside the indices
- [ ] Sample docs from `prod-app-logs-*`: fields, service names, log levels, trace_id correlation
- [ ] Sample spans: service names (ussd-*, wallet-*, etc.), span kinds, error rates per service
- [ ] Service map indices: how service topology is derived
- [ ] top_queries: what's captured (slow queries? from where?)

### 1.3 Dashboards & saved objects
- [ ] Export/list the 17 dashboards: which datasources (logs vs spans vs metrics), what they show
- [ ] 302 explore objects — what are they? (observability plugin generates these)
- [ ] Map dashboards to the deck's claims (12 USSD/Mobile panels, workload CPU/mem, infra groups)

### 1.4 Alerting & notification reality
- [ ] Confirm 0 monitors; check alerting destination config (email/Slack/webhook) — does any channel exist?
- [ ] Check `.opendistro-alerting-config` / notifications plugin state
- [ ] Review `alerting-documentation.md` vs reality — mark spec vs implemented

### 1.5 Security & access
- [ ] FGAC: list internal users, role mappings, what `user` vs `admin` can do
- [ ] Check audit log index exists? (`top_queries` ≠ audit; look for `security-auditlog-*`)
- [ ] TLS config, demo certs vs proper certs
- [ ] Find correct SSH username for 192.0.2.10 → read `opensearch.yml`, jvm.options, ISM/templates on disk

### 1.6 Ops reality
- [ ] How is OpenSearch installed/run on the host? systemd? docker? k8s?
- [ ] Backups: `backup-restore-procedures.md` — verify snapshot repo configured (`_snapshot` API)
- [ ] Capacity trend: project disk growth (~16GB/mo logs + spans) vs 380GB free
- [ ] Who else has access / how the vendor connected (jump host? VPN?)

### 1.7 the vendor documentation review
- [ ] Read remaining docs fully: `backup-restore-procedures.md`, `troubleshooting-guide.md`, `quick-reference.md`, `prod-service-dependency-map.md`, runbook PDF
- [ ] Build glossary: their terminology vs standard OpenSearch terms

## Deliverables (documentation only — files in workspace)

1. `opensearch-architecture-notes.md` — how the whole pipeline works end-to-end (Fluent Bit → OpenSearch, OTel → spans/service-maps, Prometheus stays separate in Grafana)
2. `acme-opensearch-inventory.md` — indices, sizes, growth, dashboards, users, ISM policies, monitors (verified state)
3. `acme-opensearch-gaps.md` — known issues ranked by risk (retention gap, no alerts, yellow cluster, etc.) — for later decision-making
4. Updated plan file with findings as understanding deepens

## Rules during Phase 1

- READ-ONLY API calls + file reads only. No PUT/POST/DELETE, no config changes, no restarts.
- Credentials stay local; never paste secrets into docs.
- Ask before any action that could affect the cluster or other banks' systems.

## Phase 2 (later, after understanding + approvals)

Retention fix → alerting monitors → 2nd node spec → docs/handover. Each change proposed with payloads first.
