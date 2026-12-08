# observability-search — Custom Developer Search App

**Host:** 192.0.2.10 · **Service:** `observability-search.service` · **URL:** `http://192.0.2.10:8088`
**Code:** `/opt/observability-search/app.py` (~105 KB, single file, Python 3 stdlib only — no frameworks)
**Config:** `/etc/observability-search/observability-search.env`
**Documented:** 2026-11-28 (previously undocumented — built by dev `nhxttx` per app footer, iterated through Nov 13)

---

## What it does

A developer-facing search UI that correlates **traces ↔ logs** in OpenSearch. Where Dashboards shows aggregated metrics, this app answers "show me everything about THIS request/phone/account."

### Search dimensions (from UI placeholders + code)

| Input | What it searches |
|---|---|
| **Trace ID** (32-hex) | Spans in `otel-v1-apm-span-*` + correlated `prod-app-logs-*` entries sharing that traceId |
| **Phone number** | `find_trace_ids_for_phone()` → traces → their logs |
| **Account number** | `find_trace_ids_for_account()` → traces → their logs |
| **Service name** | `find_services()`, `find_log_services()` — dropdown suggestions |
| **HTTP route** | `find_routes()` — e.g. `/api/v1/transferhub/internal` |
| **HTTP status / method** | `find_http_statuses()` |
| **Free text** | error keywords: "timeout, exception, connection refused..." |
| **Time range** | `parse_custom_time()`, `trace_window()` — custom windows around trace timestamps |

### HTTP endpoints (GET only)

| Route | Purpose |
|---|---|
| `/` | Main search UI (single-page HTML, server-rendered) |
| `/health` | Health check |
| `/suggest-service` | Service-name autocomplete (JSON) |
| `/suggest` | Generic field suggestions (JSON) |

No POST endpoints — pure read-only against OpenSearch. ✅ safe.

## How it works internally

```
Browser ──► app.py (python3 http.server, ThreadingHTTPServer)
              │ env config: OPENSEARCH_URL, OPENSEARCH_USERNAME=user,
              │             OPENSEARCH_CA, TRACE_INDEX, LOG_INDEX,
              │             LOG_EXPLORE_SOURCE=logs-application,
              │             DASHBOARDS_BASE + WORKSPACE=J3xLz6,
              │             TRACE/LOG_DATA_VIEW_IDs
              ▼
        OpenSearch API (HTTPS :8113, basic auth as `user`)
        ├─ otel-v1-apm-span-*   (trace analytics)
        └─ logs-application     (alias → prod-app-logs-*)
              │
              ▼
        Renders HTML: span tree + timings + correlated log lines
        + links out to Dashboards workspace J3xLz6
```

Key functions: `os_search()`/`os_search_index()` (HTTPS calls with cert verification), `resolve_trace()`, `find_trace_ids_for_phone/account()`, `trace_filters()`, `log_query()`, `endpoint_filters()`.

## systemd unit (hardened — good example)

```ini
[Service]
Type=simple
EnvironmentFile=/etc/observability-search/observability-search.env
ExecStart=/usr/bin/python3 /opt/observability-search/app.py
Restart=on-failure
DynamicUser=yes
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
```

Binds `192.0.2.10:8088` (env `OBSERVABILITY_BIND`). Password comes via **systemd credential** (`CREDENTIALS_DIRECTORY/opensearch-password`), not env — better pattern than `pipelines.yaml` uses.

## Iteration history (from backup files in dir)

`app.py.before-endpoint-correlation-20261113-*`, `.before-log-search-fix-*`, `.before-phone-correlation-*`, `.before-traceid-keyword-*`, `.pre-production` — active development Nov 7→13. Always diff before editing; keep the same backup convention.

## Ops

```bash
ssh user@192.0.2.10
sudo systemctl status observability-search
sudo journalctl -u observability-search -f
sudo systemctl restart observability-search   # stateless, instant
```

Env changes: edit `/etc/observability-search/observability-search.env` → `sudo systemctl restart observability-search`

## Risks / notes

- **Single file, single author** — if `nhxttx` leaves, this doc + code comments are the only knowledge. Consider moving to a git repo.
- Binds a specific IP (`192.0.2.10`) not localhost — reachable from internal network; no auth of its own (relies on network segmentation + OpenSearch creds server-side). Anyone who can reach :8088 can search all logs — acceptable internally, note for security review.
- Uses `user` (logs_viewer) creds — correctly least-privilege ✅
- `LOG_INDEX` env says `prod-app-logs-*` but `LOG_EXPLORE_SOURCE=logs-application` (alias) — alias is the better path; env name is slightly misleading.
