# Support Guide — Reading Transaction Investigations

**Audience:** support / operations staff who receive customer complaints.
**Goal:** answer "what did this customer do, and where did it fail?"
in under 2 minutes — no tracing knowledge needed.

---

## The one link

```
https://192.0.2.10
```

Everything lives here. You never need another address.

| Tool | URL |
|---|---|
| Search (start here) | `https://192.0.2.10/` |
| Customer journey | `https://192.0.2.10/journey` |
| Dashboards (charts/metrics) | `https://192.0.2.10/app/dashboards` |

---

## Step 1 — Find the customer

You have one of these from the complaint:

| You have | Do this |
|---|---|
| **Phone number** (most common) | Search page → pick **Endpoint Search** → enter phone in "Phone Number" → Search |
| **traceId** (from an error report/log) | Search page → **Trace Search** → paste the 32-character ID → Search |
| **Log text / error message / service logs** | Search page → **Log Search** → filters → results open **in this app** (table with time, service, level, message, traceId). "Open in Dashboards →" link available for raw explorer |
| **Nothing specific** | Search page → Endpoint Search → service/endpoint filters → shows the **Matching transactions** list (no Dashboards needed) |

> Phone format: enter local `09XXXXXXXX` — the system converts it.

## Step 2 — Read the result

### If the phone has MANY transactions → "Matching transactions" list

```
16:28:40 │ mobile-gateway │ POST balance-inquiry │ 12 spans │        Open →
16:12:11 │ payment-svc   │ POST /charge          │ 42 spans │ 2 err  Open →
```

- Newest first. **Red "err" badge = that transaction had failures.**
- Click **"Customer journey — see everything this customer did →"**
  at the top for the full story, or click a row for one transaction.

### If only ONE transaction → straight to the waterfall

## Step 3 — Read the waterfall (one transaction)

```
✓ TRANSACTION OK                          ← or ✗ PROBLEM FOUND
Completed in 262.9 ms across 2 services.

WATERFALL
mobile-gateway   POST /pay    ▓▓▓▓▓▓▓▓▓▓░░░░  262 ms
  payment-svc    charge       ░░▓▓▓▓▓▓▓▓▓░░░  200 ms
  ledger         SELECT       ░░░░░░▓▓░░░░░░   30 ms
```

**How to read it — 4 rules:**

1. **Each row = one step** the request took inside the system.
2. **Indented rows = sub-steps** — e.g. a database call *inside* a service.
3. **The bar's position = when it happened; width = how long it took.**
   A long bar = slow step. A bar far right = happened late.
4. **Red = something failed.**

**You don't need to interpret bars.** Read the verdict box at the top:

- `✓ TRANSACTION OK` → it worked. "Slowest step" tells you what took longest.
- `✗ PROBLEM FOUND — Failed at: service › step (X ms)` → **that's your
  answer.** Tell support/devs exactly that.

Click any row to expand raw details (IDs, attributes, error messages).
Below the waterfall: **LOGS FOR THIS TRANSACTION** — the app's own
messages. **Red log lines = the actual error text** — copy it into the
ticket.

**Export buttons** (top-right of the waterfall): `Spans CSV` = every
step as a spreadsheet row, `Logs CSV` = all log lines, `JSON` = complete
raw data. Use these when a ticket needs evidence attached.

## Step 4 — The customer journey (the "what did he do" view)

```
Customer journey — phone 2519... · last 24h · 12 transactions · 1 with errors

10:00:01  Balance check            mobile-gateway › POST balance-inquiry   [OK]      ▸
10:00:15  Phone/account verified   mobile-authservice › account-phone-check [OK]    ▸
10:00:22  Balance check            mobile-facade › /v1/wallet/balance       [OK]    ▸
10:00:30  Transfer initiated  [IB] [ETB 5,012.00]  thub › transfer.request   [OK]    ▸
10:00:35  SMS / notification       notification › sendSMS                   [OK]    ▸
```

- **Oldest → newest** = the customer's actual timeline that day.
- The bold word is the **business step** in plain language (e.g. "Transfer
  initiated"). Chips like `[IB]`, `[ETB 5,012.00]` show channel, amount and
  accounts when the app recorded them.
- `[OK]` = worked. `[FAILED]` + **red left border** = broke.
- **"Why it failed" box** (red, under the card header) tells you the actual
  reason automatically — e.g. *"Transfer processing — insufficient balance
  3.1"*, *"Bank statement request — backend returned HTTP 503"*,
  *"SMS / notification — backend returned HTTP 404"*. No need to dig.
- Click `▸ What happened (N business steps)` to see the steps *within* that
  transaction — each shows the business label plus the technical
  `service › span` name in small grey text.
- `Full trace →` opens the detailed waterfall for that one transaction.
- **`Export CSV`** button (above the cards) downloads the whole journey
  as a spreadsheet: time, action, details, status, traceId — ready to
  attach to a ticket.

**Reading a journey:** start from the FAILED card (if any) → expand it →
the red step is where it broke → open Full trace → read the red log line.
That's the complete story to put in the ticket.

---

## Quick decision guide

```
Customer complains "my payment failed"
        │
        ▼
Search phone ──► many results? ──► Customer journey
        │                              │
        │ one result                   ▼
        ▼                        find FAILED card
   Waterfall directly                 │
        │                             ▼
        └──────────────► expand steps → red step → Full trace → red log = answer
```

## Common questions

**"The search says no trace correlation found."**
That customer did nothing traceable in the time range — widen the time
range (Last 24h / 48h) or check Log Search mode instead.

**"Traces only go back 14 days."**
Older transactions are archived but can't be traced end-to-end. Tell the
customer honestly; logs may still exist (~30 days).

**"I see spans but no/few logs."**
Not all services write traceId into their logs — the waterfall still
shows the full technical path; logs appear only where the app links them.

**"Account number search finds nothing."**
Account numbers are **masked inside traces** (`************3001`), but the
search now also checks application logs where the raw number appears —
so account search works for recent transactions. If nothing is found,
widen the time range or search by **phone number** instead.

## Keywords explained

| Word you see | What it actually means |
|---|---|
| **Transaction** | One customer action end-to-end — e.g. a balance check, a transfer, a login. In the data it is called a *trace*. |
| **Trace / traceId** | The technical ID that links every step of one transaction together. 32-character code like `3b14a23f...`. Always copy it into tickets. |
| **Span** | One step inside a transaction — a service call, a database query, an HTTP request. The waterfall draws one bar per span. |
| **Waterfall** | The visual page showing all spans of one trace as horizontal bars — left = when it started, width = how long it took, red = failed. |
| **Journey** | The customer timeline — every transaction a phone/account made, oldest first, in business language. |
| **Business step** | Plain-English label for a span, e.g. "Balance check", "Transfer initiated", "OTP verified". Shown bold on journey cards. |
| **Phone / MSISDN** | Customer mobile number. Enter local format `09XXXXXXXX` — the system converts it. |
| **Account number** | The customer's bank account (e.g. `0011...3001`). Stored **masked** in traces; search still works via logs. |
| **CIF** | Customer Information File — the bank's internal customer ID number. |
| **Channel chip** | Where the transaction came from: `MB` = mobile banking app, `IB` = internet banking, `USSD` = *604#-style dial codes. |
| **Amount chip** | Transaction value when the app recorded it (e.g. `ETB 5,012.00`). |
| **`****3001` chips** | Masked account numbers — only last 4 digits visible, by design (privacy). |
| **OK / FAILED badge** | Whether the transaction succeeded. FAILED cards have a red border; red steps inside = where it broke. |
| **Error step(s)** | Count of failed spans inside that transaction — more errors = more things went wrong. |
| **Spans / steps count** | How many internal operations the transaction took. 80+ = complex (e.g. a transfer touching many services). |
| **Duration** | Total time the transaction took. Under ~1s is normal for mobile; seconds = slow. |
| **Retention** | How long data is kept: **traces 14 days**, **logs ~30 days**. Older = gone (archived, not searchable). |
| **Correlation** | How the system links a phone/account to a transaction: logs carry the phone → log has traceId → traceId finds the spans. |
| **Dashboards (:4510)** | OpenSearch's raw UI — for engineers running custom queries. Support rarely needs it now. |
| **Export CSV / JSON** | Download buttons — spreadsheet for tickets, JSON for developers. |

## Golden rules for tickets

1. Always include the **traceId** (top of the waterfall page) in the ticket.
2. Copy the **red log line** — it's the app's own error message.
3. Note **which service › step failed** — devs find it instantly.
4. If transaction is `OK` but customer complains — it's likely a
   business-logic issue, not a technical failure. Escalate with the
   journey timeline as evidence.
