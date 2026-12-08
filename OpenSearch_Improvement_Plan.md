# OpenSearch Improvement Plan — Acme Bank

**What this is:** the forward-looking plan — proposed changes, pending decisions, and backlog. Nothing here is applied yet; each item needs approval. Day-to-day operations live in `OpenSearch_Runbook.md`; what exists today is documented in `Acme_OpenSearch_Handover.md`.

**Last updated:** 2026-11-28

---

## Status overview

| # | Item | Status | Blocker |
|---|---|---|---|
| 1 | Snapshot repository → MinIO + monthly archive | ✅ DONE 2026-11-28 | — |
| 2 | Retention / ISM fix | ✅ DONE 2026-11-30 (spans 14d, maps 30d delete; logs via archive) | — |
| 3 | Alerting v1 (3 monitors) | ✅ DEPLOYED 2026-11-28 (temp Telegram via k8s CronJob) | Replace with bank channel later |
| 4 | Go-live HA | ❌ DECIDED: NO HA — single node accepted | — closed |
| 5 | Security & hygiene backlog | Open | — |
| 6. | Doc reconciliation | ✅ DONE 2026-11-28 | — |

---

## 1. Snapshot repository → MinIO — ✅ DONE 2026-11-28

- **What was built:** `acme-s3-repo` (type `s3`) → `http://192.0.2.11:8121`, bucket `acme-os-snapshots` — verified end-to-end (repo `_verify` SUCCESS + test snapshot SUCCESS + objects confirmed in MinIO)
- **repository-s3 plugin** was missing — installed manually (host has no internet; zip fetched on admin workstation)
- **Credentials:** dedicated MinIO user `os-snapshot` (bucket-scoped policy) → stored in **OpenSearch keystore** as `s3.client.default.*`, NOT in repo settings
- **Automation:** `/opt/opensearch-archive/monthly-archive.sh` + `opensearch-archive.timer` (weekly Sun 02:00) — snapshots `prod-app-logs-*` older than 30d as `acme-logs-YYYY-MM`, verifies SUCCESS, then deletes local indices
- **Docs:** `Monthly_Archive_Proposal.md` (design), changes log has full command record
- **Remaining:** bank confirm 30-day figure; MinIO bucket lifecycle/expiration policy (storage team); first real archive ~Dec 7

## 2. Retention / ISM fix (✅ BANK CONFIRMED 30 DAYS — ready to apply)

- **Problem:** `acme-log-retention` ISM policy targets `acme-*`/`logs-*` but real indices are `prod-app-logs-*` → **no lifecycle at all**. Logs grow ~550 MB/day (~1.3 GB/day incl. spans) forever. Verified via `_plugins/_ism/explain` → `policy_id: null`
- **Fix:**
  - Add `prod-app-logs-*` to the retention policy's `ism_template.index_patterns` (or create dedicated `prod-app-logs-retention` policy)
  - Add `min_index_age → delete` transitions to `raw-span-policy` and `otel-v2-apm-service-map-policy` (currently rollover-only, never delete)
  - Attach policy to existing indices via ISM add API
- ~~**Blocker:** bank must confirm retention days~~ → **CONFIRMED: 30 days, 2026-11-28**
- **Note:** archive script (`monthly-archive.sh`) already deletes `prod-app-logs-*` at 30d via snapshot→delete. ISM fix covers span/service-map indices (add delete transitions at 30d) + optional native delete for logs as belt-and-suspenders
- **Verify after:** `_plugins/_ism/explain/prod-app-logs-<latest>` shows policy + state

## 3. Alerting v1 — ✅ DEPLOYED 2026-11-28 (temporary Telegram channel)

**What runs now:** k8s CronJob `opensearch-alert-check` in `monitoring` ns (master .21), every 5 min, pinned to worker `k8s-node-01` (only node with telegram egress). Checks: cluster health ≠green/unreachable, disk ≥80/90%, span pipeline stale >20min → Telegram `@acmeobservabilitybot`.

- **Why CronJob not plugin monitors:** alerting plugin can't query host metrics; CronJob also alerts when .38 is fully dead
- **Known limits:** pinned to wo2 (if it drains, alerts pause); telegram egress flaky (script timeouts → next run retries); alerts every 5min while broken (noisy by design for pilot)
- **Replacement path:** when bank provides real channel (email/Slack/SOAP), swap `TG_TOKEN`/`TG_CHAT` send block or migrate to OpenSearch notification destination — script structure unchanged
- **Docs:** `Alert_Monitors_v1_Draft.md` (plugin-monitor alternative), changes log has full deploy record
- Later: P99 latency / error-rate monitors per service group (needs baseline from real traffic first).

## 4. Go-live HA — ❌ DECIDED: NO HA (closed 2026-11-28)

**Decision:** single-node OpenSearch accepted for production — no second/third node. Observability is not on the transaction path; Fluent Bit disk-buffers through outages; snapshots to MinIO now provide data protection.

**Prior analysis (kept for reference):**
- ✅ Single-node accepted for pilot (observability ≠ transaction path; Fluent Bit disk-buffers through outages)
- ✅ HA on k8s **workers rejected** — CPU requests already 68–75% at pilot, worsens at go-live; OpenSearch indexing is CPU-bursty
- ✅ HA on k8s **masters rejected** — 4c/8GB nodes running etcd/apiserver; OS CPU bursts risk control-plane instability; `CriticalAddonsOnly` taint

**Go-live options (needs capacity model):**
- **A — recommended:** 3 dedicated OpenSearch VMs (~8 vCPU / 32 GB each), migrate existing cluster config, add nodes → `rep:1` → green + real HA
- **B:** dedicated/tained k8s node pool (`role=opensearch` label + taint, Longhorn PVCs)

**When nodes are added:** set `number_of_replicas: 1` on data indices (revert 2026-11-27 change), adjust/remove `single-node-replicas-0` template.
**Evidence:** `note.text` — full node inspection report.

## 5. Security & hygiene backlog

- [x] FGAC audit complete → `Acme_OpenSearch_Security_FGAC.md` (found: `ingest_writer` over-privileged, audit indices missing)
- [x] `observability-search` app documented → `Observability_Search_App.md`
- [x] Move `dp_writer` password out of `/opt/data-prepper/pipelines/pipelines.yaml` → **DONE 2026-12-01**: password rotated + lives in `/etc/data-prepper/dp-sink.env` (640 root:dataprepper); `pipelines.yaml.tmpl` uses `${DP_WRITER_PASS}` rendered at DP start via systemd `ExecStartPre`+envsubst. `pipelines.yaml` contains no secrets
- [ ] 🔶 **SECURITY GAP (deferred):** Narrow `ingest_writer` role — currently can write ISM policies + index templates, not just ingest data. Fix needs `securityadmin.sh` + admin client cert (`CN=opensearch-admin`) — cert location TBD with infra/the vendor. Details: `Acme_OpenSearch_Security_FGAC.md` §5
- [x] ~~Verify audit logging~~ → **FIXED 2026-11-30**: root cause = no audit sink configured (`plugins.security.audit.type` unset). Added log4j sink → `/var/log/opensearch/acme-prod-logs_security_audit.log` (JSON, daily rotation, 30 files). Verified with test events. See Changes_Log.
- [x] SeaweedFS S3 (:7222) unauthenticated → **FIXED 2026-12-03**: `s3.config` identity `s3-admin` added; anonymous → 403, SigV4 works. ⚠️ unit is Ansible-managed — flag needs adding to the Ansible role or a run will revert it
- [ ] Plaintext admin passwords across `documentation/` files — move to password manager
- [ ] `discovery.type: single-node` in opensearch.yml — must change when adding node 2

## 6. Doc reconciliation — ✅ DONE 2026-11-28

- [x] `alerting-documentation.md` → **"SPECIFICATION — NOT DEPLOYED"** banner added (0 monitors verified)
- [x] `backup-restore-procedures.md` → **"OPENSEARCH NOT COVERED"** banner added (no snapshot repo verified)
- [x] `acme-production-architecture.md` → verified-values addendum added at top (full detail lives in `Acme_OpenSearch_Handover.md`)
- [x] Keep `OpenSearch_Changes_Log.md` updated for every applied change (ongoing)

---

## 7. App instrumentation requests (for development team)

The `/journey` business-timeline page (`https://192.0.2.10/journey`) works by
correlating **logs → traceId → spans**. It has a hard limitation: **traces do not
carry the customer phone number**, so phone searches depend on log correlation
(logs have `correlation.msisdn`; spans do not).

**Requested changes to application tracing:**

- [ ] **Add customer phone to trace spans** — set a span attribute such as
      `correlation.msisdn` (or `customer.phone`) on gateway/inbound spans
      (mobile-gateway, ussd-gateway, mobile-facade, thub). With this, journey
      lookup becomes direct and reliable instead of log-correlation-based.
- [ ] **Add business attributes consistently** — `span.attributes.amount`,
      `tx@channel`, `account@from`/`account@to`/`account@operation` currently
      exist only on a small subset of thub spans (46 amount spans total, mostly
      old). Propagating them on all transfer/payment spans would let the journey
      page show "Transfer to X — ETB Y" chips on every transaction.
- [ ] **Business-friendly span names** — span names like
      `transfer.request`, `taf.decision`, `tx.exec.sync` (thub) and
      `POST balance-inquiry`, `POST wallet-balance` (mobile-gateway) map well to
      business steps. Keeping this naming convention on new services makes the
      business timeline readable without code changes.

Until then the journey page uses a `BUSINESS_RULES` name→label mapping in
`app.py` — new span names need a rule added there to display nicely.

---

## Working agreement

1. **Nothing changes without approval** — every item above produces a payload/proposal first
2. **Read-only by default** — audits and verification need no approval
3. **Log every change** in `OpenSearch_Changes_Log.md` with date, commands, verification, rollback
