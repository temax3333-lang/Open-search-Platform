# Unified Entry Point — Reverse Proxy Setup

**Date:** 2025-12-07
**Goal:** one URL (`https://192.0.2.10`) for the search app AND OpenSearch Dashboards.

## Final architecture

```
Browser ──TLS──> python app.py instance on :443 (bank cert)
                    │
                    ├── app paths  → served locally
                    │     /  /search  /journey  /health  /trace/*  /suggest*
                    │
                    └── EVERYTHING else → forwarded to
                          https://192.0.2.10:4510 (Dashboards)
```

No nginx (VM has no internet access to install it). The proxy lives
inside `app.py` itself — ~150 lines added to `Handler`.

## What was tried and rejected

| Approach | Result |
|---|---|
| `server.basePath: /dashboards` in `opensearch_dashboards.yml` | **Broke login** — `/dashboards/startup.js` returned 401, login page couldn't load JS. Reverted; config backup at `opensearch_dashboards.yml.bak-*` |
| nginx via apt | **No internet** on the VM (archive.ubuntu.com unreachable) |

## Files / services involved

| Item | Location |
|---|---|
| Proxy code | `/opt/observability-search/app.py` → `PROXY_TARGETS`/`proxy_upstream()`/`do_proxy()` in `Handler` |
| :443 unit | `/etc/systemd/system/observability-search-443.service` |
| :443 env file | `/etc/observability-search-443/env` (copy of tls env **without** `OBSERVABILITY_PORT`) |
| TLS certs | `/etc/observability-search-443/tls.crt` + `tls.key`, group `obs-search-tls` (640) |
| Dashboards config | `/opt/opensearch-dashboards/opensearch-dashboards-3.6.0/config/opensearch_dashboards.yml` — **unchanged from original** |

## Step-by-step (what was actually done)

### 1. Create the :443 systemd unit

`/etc/systemd/system/observability-search-443.service`:

```ini
[Unit]
Description=Developer Observability Search + Dashboards Proxy (HTTPS :443)
After=network.target

[Service]
Type=simple
EnvironmentFile=/etc/observability-search-443/env
Environment=OBSERVABILITY_PORT=443
Environment=OBSERVABILITY_SSL_CERT=/etc/observability-search-443/tls.crt
Environment=OBSERVABILITY_SSL_KEY=/etc/observability-search-443/tls.key
ExecStart=/usr/bin/python3 /opt/observability-search/app.py
AmbientCapabilities=CAP_NET_BIND_SERVICE
SupplementaryGroups=obs-search-tls
Restart=always
RestartSec=5
DynamicUser=yes
ProtectSystem=strict
ProtectHome=yes
NoNewPrivileges=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
```

```bash
systemctl daemon-reload
systemctl enable --now observability-search-443
```

### 2. Prepare env file and certs

```bash
mkdir -p /etc/observability-search-443
grep -v OBSERVABILITY_PORT /etc/observability-search-tls/env \
    > /etc/observability-search-443/env
chmod 600 /etc/observability-search-443/env

groupadd -f obs-search-tls
cp /etc/observability-search-tls/tls.crt /etc/observability-search-443/
cp /etc/observability-search-tls/tls.key /etc/observability-search-443/
chown root:obs-search-tls /etc/observability-search-443/tls.*
chmod 640 /etc/observability-search-443/tls.*
```

### 3. Proxy logic in app.py

Paths the app owns (everything else → Dashboards :4510):

```python
DASHBOARDS_UPSTREAM = "https://192.0.2.10:4510"
APP_EXACT_PATHS = {"/", "/search", "/journey", "/health"}
APP_PREFIX_PATHS = ("/trace/", "/suggest")
```

`do_proxy()` forwards method, headers (hop-by-hop stripped), body
(Content-Length or chunked), over TLS using `OPENSEARCH_CA`.
`Location` response headers are rewritten from
`https://192.0.2.10:4510/...` to relative `/...` so redirects stay on :443.

`do_GET` checks `do_proxy("GET")` first; `do_POST/PUT/DELETE/PATCH/HEAD/OPTIONS`
added (app previously only had GET).

### 4. App header link

Added `Dashboards →` link (`/app/dashboards`) next to the theme toggle
in `page()`.

### 5. Update :4510 dashboard links

`visualization:acme-transaction-search` markdown in `.kibana_3` now
links to `https://192.0.2.10/` and `/journey` instead of `:8443`.

## Gotchas hit (save yourself the time)

1. **EnvironmentFile beats `Environment=`** — the tls env file contains
   `OBSERVABILITY_PORT=8443`; the 443 unit kept binding 8443 until it got
   its own env file without that line.
2. **DynamicUser can't read `tls.key`** (600, owned by `user`) — fixed with
   group `obs-search-tls` + `SupplementaryGroups`.
3. **Port 443 looked "in use"** — it was actually the env-file port bug,
   not a real conflict.
4. **basePath breaks plugin routes** — security plugin serves login/assets
   outside the prefix → 401s. Don't retry unless you also fix exclusions.

## Verification commands

```bash
# App
curl -sk https://192.0.2.10/                          # 200 search UI
curl -sk "https://192.0.2.10/journey?phone=09XXXXXXX&time=now-48h"
curl -sk https://192.0.2.10/trace/<32-hex-traceId>

# Dashboards through proxy
curl -sk -o /dev/null -w '%{redirect_url}' \
    https://192.0.2.10/app/kibana        # → /app/login?nextUrl=...
curl -sk -o /dev/null -w '%{http_code}' https://192.0.2.10/startup.js   # 200
curl -sk -u 'admin:<pw>' -o /dev/null -w '%{http_code}' \
    https://192.0.2.10/api/status        # 200
curl -sk -u 'admin:<pw>' -o /dev/null -w '%{http_code}' \
    https://192.0.2.10/w/J3xLz6/app/dashboards   # 200

# Fallbacks still work
curl -s  http://192.0.2.10:8088/health   # 200
curl -sk https://192.0.2.10:8443/health  # 200
```

## Known limitations

- **No WebSocket proxying** — http.server can't upgrade connections.
  Dashboards features needing live push may fail; core UI works.
- **New app paths must be registered** in `APP_EXACT_PATHS` /
  `APP_PREFIX_PATHS` or they'll route to Dashboards.
- Cookies are host-scoped (port-agnostic) — logging in via :443 also
  authenticates :4510/:8443 in the same browser. Same backend anyway.

---

# All UI changes made on 2025-12-07

Everything below lives in `/opt/observability-search/app.py`
(local copies: `opensearch /app.py`, `opensearch /acme--scripts/app.py`).
Server backups: `app.py.before-waterfall-*`.

## 1. Visual trace waterfall — `/trace/<traceId>`

Search by traceId or single-match phone/account now lands here instead
of the flat Dashboards table.

- Tree-structured spans (parent → child indentation via `parentSpanId`)
- Time-positioned bars: left edge = start, width = duration
- Color per service (`service_color()` palette), **red = error**
  (`status.code == 2`)
- Click any row → expands attributes, span/parent IDs, events
- Filter box + **"Errors only"** checkbox (filters spans AND logs)
- Stats header: total duration, span count, services, error count
- Links: "Open in Dashboards" + "Related logs"

Functions: `get_trace_spans()`, `trace_tree_rows()`, `waterfall_page()`,
`span_kind_label()`, `fmt_duration_ns()`, `service_color()`.

## 2. Plain-English verdict box

Top of every waterfall page so support doesn't need tracing knowledge:

- `✓ TRANSACTION OK — Completed in X ms across N services. Slowest step: ...`
- `✗ PROBLEM FOUND — Failed at: service › span (X ms)`

Computed from span tree: max-duration root span for OK; first
`status.code=2` span (deepest) for failure.

## 3. Transaction logs merged into trace page

`get_trace_logs(trace_id)` queries `LOG_INDEX` for `traceId` matches.
Rendered below the waterfall: time, service, level badge
(`LEVEL_COLORS`: ERROR red / WARN amber / INFO blue / DEBUG gray),
message, spanId. "Errors only" filter covers logs too.

**Caveat:** only works when apps write `traceId` into log records —
coverage is partial.

## 4. "Matching transactions" list page

When phone/account search yields **multiple** traceIds, renders
`transactions_page()` instead of redirecting to Dashboards :4510.

- `find_transactions()`: `terms` agg on `traceId` over `TRACE_INDEX`
  with sub-aggs: span count (`value_count` on `spanId`), error count
  (`filter` on `status.code:2`), service name, first span name;
  sorted by `startTime` desc; capped at 50
- Columns: time, service, operation, span count, red error badge,
  "Open →" link to `/trace/<id>`

## 5. AJAX "Search failed." fix

The search form fetches `/search` with `X-Requested-With:
DeveloperSearch` and expects JSON. `send_html()` treated any response
without a `.error` div as failure — so successful HTML pages
(transactions list, multi-endpoint picker) showed "Search failed."

Fix in `send_html()`:
- `.error` div present → `{ok:false, error}` (unchanged)
- status < 400, no error → `{ok:true, url: self.path}` — result tab
  reloads the same URL without the AJAX header → full HTML page
- `redirect()` was already AJAX-aware (`{ok:true, url}`) — unchanged

## 6. Customer journey — `/journey`

End-to-end "what did this customer do" timeline.

- Route: `GET /journey?phone=|account=&time=&time_to=`
- No params → `journey_form_page()` (phone/account + time presets:
  2h/24h/48h/7d)
- `find_trace_ids_for_phone()` / `find_trace_ids_for_account()` →
  `find_transactions()` → reversed (oldest first)
- `get_spans_for_traces()` fetches all spans for up to 50 traces in
  ONE query (`terms` on traceId, size 4000)
- `journey_steps()` → `trace_tree_rows()` depth ≤ 1, cap 15 steps
- **Business timeline (2025-12-07 redesign):** `BUSINESS_RULES` maps
  span names → friendly labels (`transfer.request` → "Transfer
  initiated", `POST balance-inquiry` → "Balance check", etc.);
  `is_noise_span()` hides SQL/health/heartbeat noise; cards show
  business action + chips for channel/amount/accounts when present
  (`trace_business_info()` reads `span.attributes.tx@channel`,
  `amount`, `account@from/to/operation`); inner steps show label +
  raw `service › span` in small text
- Each card: time, business action + chips, spans, duration,
  OK/FAILED badge, expandable `<details>` with step list,
  "Full trace →" link
- FAILED cards get red left border (`errcard`)
- **Known data gap:** phone number is NOT in trace attributes —
  journey lookup relies on log→traceId correlation. Dev-team request
  logged in `OpenSearch_Improvement_Plan.md` §7.

## 7. Unified entry point — `:443` reverse proxy

See top of this file. App paths served locally, everything else →
Dashboards :4510. Includes `/dashboards/*` → root-path rewrite
(`/dashboards/app/x` → `/app/x`) added after "Application Not Found".

## 8. In-app Help page — `/help`

`help_page()` — support guide rendered in app theme (CSS variables,
dark mode via shared `acme-dev-search-theme` key):

- Topbar (eyebrow + env badge + title + Dark mode + ← Search)
- 7 numbered sections: one link, find customer, read result,
  journey, decision guide, FAQ table, ticket golden rules
- Styled mock waterfall/journey, callouts, tables

Registered in `APP_EXACT_PATHS` so :443 serves it locally.

## 9. Header links

Every `page()` now shows **Help** (`/help`) and **Dashboards →**
(`/app/dashboards`) in `.top-actions`.

## 10. Export options (2025-12-08)

- **Waterfall topbar:** `Spans CSV` / `Logs CSV` / `JSON` buttons →
  `/trace/<id>?export=spans.csv|logs.csv|spans.json|all.json`
  (`trace_export()` + `Handler.send_download()`; real
  Content-Disposition filenames like `trace-<id>-spans.csv`)
- **Journey page:** `Export CSV` button — client-side JS serializes
  `.jcard` data attributes → `customer-journey.csv`
- **Transactions list:** `Export CSV` button — same pattern →
  `transactions.csv` (time, service, operation, spans, errors, traceId)

## 11. :4510 Transaction Explorer dashboard

- Dashboard `acme-transaction-explorer` in workspace `J3xLz6`
  (`.kibana_3`), one markdown panel `visualization:acme-transaction-search`
- Markdown links updated twice: `:8443` → `:443` (`/` and `/journey`)
- NOTE: Dashboards markdown escapes raw HTML — no iframe embedding
  possible; links are the bridge.

## 12. Bugs/gotchas hit today

| Issue | Fix |
|---|---|
| Python 3.10 on server: f-string can't contain backslash | Extract expressions out of f-strings |
| `last_end` agg returns epoch millis, not ISO | `float()` first, `parse_span_time` fallback |
| `server.basePath` broke Dashboards login assets | Reverted; proxy-by-default design instead |
| EnvironmentFile `OBSERVABILITY_PORT=8443` overrode unit's 443 | Dedicated env file for :443 unit |
| DynamicUser couldn't read `tls.key` (600 user:user) | `obs-search-tls` group + `SupplementaryGroups` |
| `/dashboards/*` → "Application Not Found" | Prefix rewrite in `do_proxy()` |
| Multi-trace searches → "Search failed." | `send_html` ok:true for status<400 |

## 13. New/changed URL map (all work on :443)

| URL | Shows |
|---|---|
| `/` | Search UI (3 modes: Endpoint / Trace / Log) |
| `/search?...` | Search handler (AJAX JSON or HTML result) |
| `/trace/<32hex>` | Visual waterfall + logs + verdict |
| `/trace/<32hex>?export=spans.csv\|logs.csv\|spans.json\|all.json` | File download |
| `/journey` | Journey search form |
| `/journey?phone=...&time=...` | Customer timeline |
| `/help` | In-app support guide |
| `/suggest-service`, `/suggest-endpoint`, `/suggest-*` | Autocomplete JSON |
| `/health` | `OK` |
| everything else | → Dashboards :4510 |
