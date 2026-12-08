# Acme Bank — Production Observability Platform

A self-hosted observability stack for a banking environment: OpenSearch for
logs/traces, OpenSearch Dashboards, Data Prepper pipelines, and a custom
Python search UI that turns raw telemetry into support-friendly answers.

> **Sanitized public copy.** All hostnames, IPs, credentials, customer PII,
> and the bank/vendor names have been replaced with documentation values
> (`192.0.2.x`, `acme`, `<REDACTED>`). The code and architecture are real;
> the environment is anonymized.

## Components

| Component | Tech | Purpose |
|---|---|---|
| `app.py` | Python 3 stdlib HTTP server (~8k lines, no frameworks) | Custom search UI: endpoint/trace/phone/account search, customer journeys, log explorer, error triage |
| OpenSearch | 3.x single-node, TLS + FGAC | Log & trace storage (`prod-app-logs-*`, `otel-v1-apm-span-*`) |
| OpenSearch Dashboards | :4510, `basePath=/dashboards` | Raw log explorer, index management, advanced users |
| Data Prepper | pipelines via `pipelines.yaml.tmpl` | Ingest: fluent-bit logs + OTel spans → OpenSearch |
| nginx | :443 reverse proxy | TLS termination, routes `/` → app, `/dashboards` → Dashboards |

## The search app — what makes it different

Support staff don't write queries. The app translates:

- **Phone / account / endpoint / trace-ID search** → matching transactions → waterfall
- **Customer journey** → all transactions for a customer in a time window,
  each card showing business steps ("Transfer initiated", "Balance check")
  instead of span names, with automatic **"Why it failed"** reasons
  (exception messages → HTTP status translation → sibling route names)
- **Log search** → in-app results table (service, level, message, phone,
  account, trace) with traceId → waterfall linking
- **Activity pages** — `/history` (recent searches cookie), `/errors`,
  `/failed-logs`
- Trace waterfall verdicts explain *why* a trace failed in plain English
- ANSI-stripped messages, soft-fail detection (HTTP 200 + `status:FAILURE`),
  recent-searches history, dark mode, CSV/JSON export

## Repository layout

```
examples/mini-observability-stack/   ← runnable demo: docker compose up →
                                        working log search UI (try this first!)
app.py                  the search application (single file, stdlib only)
scripts/                ops scripts: smoke-test, health check, ISM archive,
                        Data Prepper pipeline template, Redis ACL, weekly status
Acme_OpenSearch_*.md    architecture, security/FGAC, final documentation
takeover/               takeover plan, handover, ISM/snapshot proposals
presentations/          stakeholder presentation sources
OpenSearch_*.md         runbook, changes log, UI changes log, improvement plan
Support_User_Guide.md   end-user documentation
Reverse_Proxy_Setup.md  nginx :443 setup
Observability_Search_App.md  UI internals
```

## Design decisions worth noting

- **No web framework** — stdlib `http.server`, single file, easy to audit
  and deploy as a systemd service
- **Secrets via env file only** (`/etc/observability-search/*.env`, 640) —
  nothing hardcoded; app fails closed with empty defaults
- **Soft-fail semantics** — banking APIs return HTTP 200 with
  `status:FAILURE` bodies; the UI distinguishes business refusals (WARN)
  from technical failures (ERROR) instead of trusting status codes
- **Correlation without fields** — many services embed `traceId=`/`phone=`
  in message text rather than populating fields; queries use wildcard
  matching on `message` as a fallback
- **Ops discipline** — timestamped `app.py.before-*` backups before every
  deploy, smoke test (`scripts/smoke-test.sh`) gates every release,
  all changes logged in `*_Changes_Log.md`

## Try it in 2 minutes

Don't want to read 8k lines first? The [`examples/mini-observability-stack`](examples/mini-observability-stack/)
folder is a self-contained version of the same idea — OpenSearch + a
zero-dependency Python ingest/search UI — that runs with one command:

```bash
cd examples/mini-observability-stack
docker compose up -d --build
python3 scripts/seed.py     # loads demo data
# open http://localhost:8080
```

## Deploy

```bash
sudo cp app.py /opt/observability-search/app.py
sudo systemctl restart observability-search observability-search-tls observability-search-443
./scripts/smoke-test.sh   # 18 checks
```

See `Support_User_Guide.md` for users and `takeover/` for the original
platform audit.
