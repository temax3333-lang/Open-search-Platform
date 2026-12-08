# observability-search UI — Change Log

Separate log for changes to the custom dev UI (`/opt/observability-search/app.py`, http://192.0.2.10:8088). Cluster-level changes stay in `OpenSearch_Changes_Log.md`.

---

## 2026-11-30 — Phone/MSISDN search accepts all formats

**File:** `/opt/observability-search/app.py`
**Backup:** `app.py.before-phone-format-fix-20261130-144842` (same directory)
**Service restarted:** `observability-search` (~instant, stateless)

### Problem

Phone search only worked with bare 9-digit input (the UI shows a "251" prefix chip). Entering a full number like `2519XXXXXXX` was blindly re-prefixed → searched for `2512XXXXXXXXXXX` → misleading "No trace correlation found" even when data existed.

### Changes

| # | Location | Before | After |
|---|---|---|---|
| 1 | New helper `normalize_msisdn()` (before `trace_window`) | — | Strips non-digits; accepts `2519XXXXXXXX`, `09XXXXXXXXX`, `9XXXXXXXX`, `+251...`, spaces/dashes → normalizes to `251XXXXXXXXX` |
| 2 | Trace-mode phone path (~line 4297) | `phone = "251" + phone.lstrip("0")` | `phone = normalize_msisdn(phone)` |
| 3 | Log-mode phone path (~line 4581) | `log_phone = "251" + log_phone.lstrip("0")` | `log_phone = normalize_msisdn(log_phone)` |
| 4 | JS validation ×2 (phone + log_phone) | `/^\d{9}$/` — "Enter the 9 digits after 251." | `/^\d{9}$|^0\d{9}$|^251\d{9}$/` — "Enter MSISDN as 9 digits, 09XXXXXXXXX, or 2519XXXXXXXX." |
| 5 | Input fields ×2 | `maxlength="9"`, `pattern="[0-9]{9}"`, placeholder `987654321` | `maxlength="15"`, `pattern="[0-9+]{9,15}"`, placeholder `912345678 or 2519XXXXXXX` |

### Verified

- `phone=09XXXXXXX` → 302 to Dashboards traces explorer ✅
- `phone=2519XXXXXXX` → 302 to Dashboards traces explorer ✅ (previously broken)
- Python syntax check passed; service active

### Rollback

```bash
ssh user@192.0.2.10
sudo cp /opt/observability-search/app.py.before-phone-format-fix-20261130-144842 \
        /opt/observability-search/app.py
sudo systemctl restart observability-search
```

### Convention note

Per app.py iteration history (`app.py.before-*` backups), every UI change should: backup first with `.before-<desc>-<yyyymmdd-hhmmss>` suffix, restart `observability-search`, verify, and log here.

---

## 2026-11-30 (PM) — MSISDN input auto-accepts all prefix formats

**File:** `/opt/observability-search/app.py`
**Backup:** `app.py.before-phone-format-fix-20261130-144842` (pre-change state)

### Problem

The JS validation regex added in the morning still rejected `+251...` (the `+` sign wasn't allowed), even though the backend `normalize_msisdn()` already handled it.

### Changes

| # | Location | Before | After |
|---|---|---|---|
| 1 | JS validation regex ×2 | `/^\d{9}$|^0\d{9}$|^251\d{9}$/` | `/^\+?\d{9,15}$/` — optional `+`, 9–15 digits |
| 2 | Validation message ×2 | "Enter MSISDN as 9 digits, 09XXXXXXXXX, or 2519XXXXXXXX." | "Enter MSISDN: 9 digits, or with 0 / 251 / +251 prefix." |

Backend unchanged — `normalize_msisdn()` strips non-digits and normalizes all variants to `251XXXXXXXXX`.

### Verified — all formats return 302 to Dashboards

| Input | Result |
|---|---|
| `929935015` (bare 9) | ✅ 302 |
| `09XXXXXXX` (0 prefix) | ✅ 302 |
| `2519XXXXXXX` (intl) | ✅ 302 |
| `+2519XXXXXXX` (+ prefix) | ✅ 302 |
| `251 929 935 015` (spaces) | ✅ 302 |

Service restarted, active. Syntax check passed.

### Hotfix — browser "incorrect format" on ALL phone inputs (same day, PM)

**Problem:** user reported every phone format rejected with format error. Root cause: the `pattern` HTML attribute was written as `[0-9+]{9,15}` inside an f-string template — `{9,15}` was interpreted as a Python tuple → served HTML contained `pattern="[0-9+](9, 15)"` → browser native validation rejected everything.

**Fix:** source changed to `[0-9+]{{9,15}}` (escaped braces) → serves `pattern="[0-9+]{9,15}"` ✅
**Note:** users with the page already open must hard-refresh (Ctrl+F5) to get the fixed HTML.

### Logs-side format verification (same day)

Replicated the app's exact query (`wildcard message *phone*` + `exists traceId` + `time >= now-30d`) directly against OpenSearch:

| Phone | Docs with traceId | UI result |
|---|---|---|
| `2519XXXXXXX` | 3,450 | ✅ 302 |
| `2519XXXXXXX` | 722 | ✅ 302 |
| `2519XXXXXXX` | 937 | ✅ 302 (was 404 before normalize fix — double-prefix bug) |

**Confirmed:** phone numbers appear as raw digits inside `message` across services (`phone-Number:`, `login successful for phone`, `[trace=...]` access logs, URL-encoded `%2B251...`) — the `*phone*` wildcard matches all of them since the digit substring is intact. The earlier 404 was purely the UI double-prefix bug, not missing data.

**Known data limitation:** docs from services that emit no trace context (authservice, customer-service partial) have `traceId` absent → correctly excluded from correlation. Masked numbers (`****xxxx`) cannot be searched.

---

## 2026-11-30 (PM) — Visual polish pass

**File:** `/opt/observability-search/app.py`
**Backup:** `app.py.before-ui-polish-<timestamp>` (same directory)
**Scope:** CSS-only + favicon — zero JS/logic changes. Neutral palette kept (no bank branding per user choice).

### Changes

| Area | Before | After |
|---|---|---|
| Favicon | none (blank tab icon) | inline SVG magnifier in primary blue |
| Card | flat, square corners | subtle elevation shadow + 6px radius |
| Layout | padding 32px top | 36px top / 48px bottom — more breathing room |
| Mode tabs | instant color swap | 150ms color/bg transition, active tab bold |
| Inputs | no transition | border/shadow transition on focus |
| Search button | flat | subtle shadow, hover lift, press-down (:active translateY) |
| Reset button | — | border darkens on hover |
| Dark mode | same shadows as light | softened shadows for dark surfaces |

### Verified

- Syntax OK, service active, markers present in served HTML
- **User action:** hard-refresh (Ctrl+F5) to see changes

### Rollback

```bash
sudo cp /opt/observability-search/app.py.before-ui-polish-* /opt/observability-search/app.py
sudo systemctl restart observability-search
```

---

## 2026-12-07/08 — Major UI expansion: waterfall, journey, exports, activity pages

**File:** `/opt/observability-search/app.py` (local copy: `opensearch /app.py`, synced to `acme--scripts/app.py`)
**Services restarted:** `observability-search`, `observability-search-tls`, `observability-search-443`
**Detail log:** every change also recorded in `OpenSearch_Changes_Log.md` (2025-12-07/08 entries)

### New pages

| Page | URL | What it does |
|---|---|---|
| Trace waterfall | `/trace/<id>` | Visual span tree with timing bars, service colors, filters, error highlighting, per-row details, related logs |
| Verdict box | (inside waterfall) | "✓ TRANSACTION OK" / "✗ PROBLEM FOUND — Failed at: service › step" + auto plain-English reasons (exception messages / HTTP status codes) |
| Matching transactions | (search result) | Readable list of matching traces, each linking to waterfall; Export CSV button |
| Customer journey | `/journey` | Business-language timeline per customer (phone or account): cards per transaction, expandable "What happened" steps, channel/amount/account chips, customer name in subtitle, FAILED cards show red "Why it failed" box |
| Journey form | `/journey` (no params) | Phone/account/time-range entry form |
| Help | `/help` | In-app guide, 8 sections incl. keyword glossary, dark-mode aware, themed to match app |
| Recent | `/history` | Last 8 searches from `acme_recent` cookie (30d), Open links, Clear button |
| Errors | `/errors` | Traces with error spans, last 24h |
| Failed logs | `/failed-logs` | ERROR/WARN logs, last 24h, service+level filters, traceId links |

### Features added to existing pages

| Area | Change |
|---|---|
| Search header | Refresh, Dark mode, **Activity ▾ dropdown** (Recent/Errors/Failed logs), Help, Dashboards links on every page |
| Waterfall topbar | ← New search, Activity ▾, Open in Dashboards, Related logs, Export ▾ (Spans CSV / Logs CSV / All JSON) |
| Journey cards | Export CSV (client-side), "Why it failed" reason box, customer name, business-step labels |
| Transactions list | Export CSV, full nav row (Search/Recent/Errors/Failed logs/Journey/Help) |
| Suggestions | Endpoint (~150 routes), service, HTTP status, log-service dropdowns — all live from OpenSearch |

### Fixes

| Bug | Fix |
|---|---|
| Log Search service dropdown empty | `serviceName` is text+keyword in `prod-app-logs-*`; terms agg moved to `serviceName.keyword` |
| Account search dead-end | `find_account_log_traces()` correlates raw account # in logs → traceIds; masked span attrs can't match |
| Short junk input (phone=123) | `valid_msisdn()`/`valid_account()` guards → 400 instead of wildcard garbage |
| Endpoint search needed other fields | Standalone: single route → transactions list, multi → picker with `exact=1` links |
| `/dashboards/*` URLs 404'd | Proxy rewrites prefix → `/app/dashboards` etc. |
| "Search failed." AJAX | `send_html` detects `X-Requested-With` → JSON `{ok,url}` / `{ok:false,error}` |

### Verification

- `acme--scripts/smoke-test.sh` (also `/opt/observability-search/smoke-test.sh`): **18/18 PASS** on :443+:8088
- Hard-tested: injection/XSS/traversal clean, export whitelist, 501 on non-GET, 20-way concurrency, 50-txn journey 0.43s
- Browser-tested: all tabs, autocomplete, exports, dark mode, dropdowns

### Rollback

```bash
# app.py is deployed at /opt/observability-search/app.py
# previous copies: app.py.before-* backups in same dir (if taken)
sudo systemctl restart observability-search observability-search-tls observability-search-443
```

**Backup taken 2026-12-08:** `app.py.before-activity-pages-20261208-130010` (state after all Dec 7-8 UI work, before any further edits).

**Convention going forward:** every UI change → entry here + timestamped `app.py.before-<change>-<ts>` backup on the VM before deploy.

## 2026-12-08 (PM) — Activity pages hidden from UI
- Removed all entry points to /history, /errors, /failed-logs:
  search-header Activity dropdown, waterfall Activity dropdown,
  help-page Activity dropdown, and the links in journey/transactions/
  activity-page nav rows + journey form footer. Dead JS removed.
- Pages still work at their URLs (200) — hidden, not deleted.
- Backup: app.py.before-hide-activity-<ts> on VM. Smoke 18/18 PASS.

## 2026-12-08 (PM2) — "Recent searches" footer link restored
- Per request: only /history is back — as a subtle centered footer
  link ("Recent searches", muted small text) at the bottom of ALL
  pages: search, waterfall, help, journey form+results, transactions
  list, and the activity pages themselves. /errors and
  /failed-logs remain hidden (URL-only).
- Verified on :8088 + :443, all pages show exactly 1 footer link.
  Backup: app.py.before-history-footer-<ts>. Smoke 18/18 PASS.

## 2026-12-08 (PM3) — Log Search now renders in-app (/logs)
- NEW /logs page: full log search results inside the app — service
  (live dropdown), level, time presets + custom EAT range, trace ID,
  message-contains, phone, account filters. Table: time, service,
  level badge (red ERROR / amber WARN), message (ANSI stripped,
  300-char cap), traceId → waterfall link. Shows total match count.
- "Open in Dashboards →" link preserved for power users (same PPL
  query as before, via log_query()+logs_url()).
- Log Search mode in /search now 302-redirects to /logs?... instead
  of Dashboards. History cookie records "logs <filters>" entries.
- Accepts now-N[smhd] time ranges (e.g. now-72h), not just presets.
- Form hint updated. Verified: service+level, phone, trace, q,
  custom range, :443 — all return real records. Smoke 18/18 PASS.
- Backup: app.py.before-logs-page-<ts>.
- /logs UX fix: arriving with active filters now shows them as
  chips + collapses the filter form into "Edit filters (N)" —
  results first, no duplicate data entry. Bare /logs keeps the
  open form. Backup: app.py.before-logs-chips-<ts>.
