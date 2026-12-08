# Acme OpenSearch — FGAC Security Audit

**Date:** 2026-11-28 · **Source:** `/opt/opensearch-security-staging/prepared/security/*.yml` on 192.0.2.10 + live API checks
**Method:** read-only. Security REST API requires client-cert auth (admin DN), so role data was read from the staged config files the vendor left — these are the files used to build the `.opendistro_security` config index.

---

## 1. Internal users (4 total)

| User | Type | Maps to role | Purpose |
|---|---|---|---|
| `admin` | human | backend_role `admin` → `all_access` | Full cluster admin |
| `user` | human | `logs_viewer` | Read-only log/trace access (dashboards + dev app) |
| `kibanaserver` | service | `kibana_server` (reserved) | OpenSearch Dashboards backend |
| `dp_writer` | service | `ingest_writer` | Data Prepper writes all indices |

Matches `/etc/opensearch-deployment/deployment.env` identity model exactly.

## 2. Role definitions

### `logs_viewer` (assigned to `user`)

**Cluster perms:** `cluster_composite_ops_ro`, `cluster:monitor/main`, QL datasource read, PPL, direct-query read

**Index perms:**
- `prod-app-logs-*`, `otel-v1-apm-*`, `otel-v2-apm-*` → **read only** (search, field_caps, PIT, mappings/get, settings/get)
- `.kibana`, `.kibana_3` → read get/search/mget

**Tenant:** `global_tenant` → `kibana_all_read`

✅ Correctly scoped — viewer cannot write, delete, or change cluster settings. Cannot see cluster health detail (`cluster:monitor/health` not granted — that's why our health check returned 403 for `user`).

### `ingest_writer` (assigned to `dp_writer`)

**Cluster perms:** `indices:admin/template/get`, `indices:admin/template/put`, `cluster_monitor`, **`cluster:admin/opendistro/ism/policy/write` + `/get`**

**Index perms:**
- `prod-app-logs-*`, `otel-v1-apm-*`, `otel-v2-apm-*` → `bulk`, `index`, `create`, `mapping/put`, `create index`, `get`, `exists`, `aliases`
- `*` → `aliases/get`, `data_stream/get` (read-only metadata, all indices)

⚠️ **Observation:** `ingest_writer` can **write ISM policies and index templates** — broader than pure ingest needs. If Data Prepper or its credentials were compromised, an attacker could alter retention policies or templates. Consider narrowing to remove `ism/policy/write` and `template/put` unless Data Prepper genuinely needs them (it doesn't — templates are managed separately).

### Standard plugin roles present

`all_access`, `security_rest_api_*`, `alerting_*`, `anomaly_*`, `knn_*`, `notebooks_*`, `observability_*`, `ppl_*`, `reports_*`, `asynchronous_search_*`, `index_management_*`, `cross_cluster_*`, `query_assistant_*`, `ml_*`, `notifications_*` — all default reserved roles. Custom roles are only `logs_viewer` + `ingest_writer`.

### Role mappings summary

- `admin` → backend_roles `[admin]` → `all_access`
- `user` → `logs_viewer`
- `kibanaserver` → `kibana_server` (reserved)
- `dp_writer` → `ingest_writer`
- `*` (all users) → `own_index`
- `kibanauser` backend role → `kibana_user` (defined but unused — no such user exists)

## 3. TLS & transport

- `opensearch.yml`: TLS on HTTP (8113) + transport (9300) with proper CA — `certs/node.pem`, `node-key.pem`, `root-ca.pem`
- Node DN: `CN=obs-server-01,OU=Observability,O=AcmeBank,C=ET`
- Admin cert DN: `CN=opensearch-admin,OU=Observability,O=AcmeBank,C=ET` — **admin API actions can also be done via client cert** (that's why security REST API demands cert auth)
- `allow_default_init_securityindex: false` — security index was built from staged config, not demo defaults ✅

## 4. Audit logging — VERIFIED NOT WORKING (2026-11-28)

`audit.yml` (staged): **enabled** for REST + transport, `log_request_body: true`, `resolve_indices: true`, ignores `kibanaserver` and AUTHENTICATED/GRANTED_PRIVILEGES categories.

**Verification performed:**
- `_cat/indices/*audit*` → **no `security-auditlog-*` indices exist**
- `/var/log/opensearch/` → only node `.log.gz`/`.json.gz`, **no audit files**
- `log4j2.properties` → **no audit appender**
- `opensearch.yml` → no audit settings (audit config lives in security config only)
- `.opendistro_security` index → unreadable via basic-auth admin (requires admin client cert)

**Conclusion:** audit logging is **not producing any output**. Either the staged `audit.yml` was never applied via `securityadmin.sh`, or the live security config differs. This is a **compliance gap** — no record of who searched or modified data.

**To fix/verify:** apply audit config via `securityadmin.sh` with admin cert, then confirm `security-auditlog-YYYY.MM.DD` indices start appearing.

### Audit scope — what it covers vs. what it doesn't

OpenSearch audit logging records events **at the OpenSearch layer only** (API :8113, transport :9300, Dashboards :4510):

| Captured | NOT captured |
|---|---|
| OpenSearch API auth (basic/cert) — success + failure | Banking app logins (USSD PIN, mobile/internet banking sessions) |
| OpenSearch Dashboards logins (auth goes through OpenSearch Security) | Keycloak/SSO logins (separate system, own event config) |
| Every API call: searches, writes, deletes, config changes | Fluent Bit / Data Prepper collection internals |
| Privilege denials (403s) | OS-level SSH logins to the host (`/var/log/auth.log`) |
| Ingest writes by `dp_writer` (visible as bulk/index calls) | Customer-data access inside applications |

**For the bank:** if the compliance question is *"who accessed the observability platform?"* → OpenSearch audit answers it. If it's *"who logged into banking services?"* → that's Keycloak events + application logs (`prod-app-logs-*` auth entries), a separate workstream outside OpenSearch.

## 5. Findings & recommendations

| # | Finding | Severity | Action |
|---|---|---|---|
| 1 | `ingest_writer` can write ISM policies + index templates | Medium | Narrow role — remove `ism/policy/write`, `template/put` unless required |
| 2 | **Audit logging produces no output** — no auditlog indices/files/appender despite enabled audit.yml | **High** | Apply audit config via securityadmin + admin cert; verify `security-auditlog-*` indices appear |
| 3 | Security REST API requires client cert — `admin` basic-auth can't manage users/roles via API | Info | Use cert auth or `securityadmin.sh` with staged files for role changes |
| 4 | `kibanauser` backend role mapped but no user exists | Info | Harmless; remove or leave |
| 5 | All config files world-readable only by root (`drwx------`) | ✅ Good | Staging dir properly locked down |
| 6 | 15+ `roles.yml.bak.*` / `before-*` files show heavy iteration Nov 10–11 | Info | Document final state; the `.before-*` files reveal the vendor's tuning history |

## 6. Access recap

- Role changes: edit `/opt/opensearch-security-staging/prepared/security/*.yml` → apply via `securityadmin.sh` (needs admin cert) — **do not hand-edit `.opendistro_security` index**
- Day-to-day user mgmt: security REST API with client cert, or securityadmin batch
- `user`/`admin` basic-auth passwords in `documentation/important info`
