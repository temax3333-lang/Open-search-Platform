# Acme Bank — Observability Platform
## Day 1 Briefing (30 minutes)

**One sentence:** all bank service logs and traces go to one place — you search them, get alerts, and see problems before customers do.

---

## Slide 1 — What This Is

```
┌─────────────────────────────────────────────┐
│  Your apps (k8s) send logs + traces          │
│         │                                    │
│         ▼                                    │
│  ┌──────────────┐                            │
│  │ OpenSearch   │  ← the brain               │
│  │ .38:8113     │                            │
│  └──────┬───────┘                            │
│         │                                    │
│    ┌────┴────┬──────────┐                    │
│    ▼         ▼          ▼                    │
│  :8088    :4510      Telegram               │
│  (search) (dashboards) (alerts)              │
└─────────────────────────────────────────────┘
```

**Three URLs to remember:**
- `http://192.0.2.10:8088` — search (phone/account/traceId)
- `https://192.0.2.10:4510` — dashboards
- Telegram group `AcmeObservability` — alerts

---

## Slide 2 — What You Actually Do With It

| Task | How |
|---|---|
| Debug a customer issue | Search :8088 by phone/account |
| See one request end-to-end | Search by traceId |
| Check if service is healthy | OpenSearch health / Grafana |
| Get alerted when things break | Telegram (automatic) |
| Look at old data | ISM keeps ~30d logs, 14d traces |

**You don't configure anything** — collection is automatic.

---

## Slide 3 — How Data Gets There (30 seconds)

```
App prints log → Fluent Bit picks it up → Data Prepper parses → OpenSearch
App sends trace → OTel agent → Data Prepper → OpenSearch
```

**For traces, your app needs one env var:**
```
OTEL_EXPORTER_OTLP_ENDPOINT=http://192.0.2.10:21890
```

That's it. Everything else is automatic.

---

## Slide 4 — What's Monitored

| Layer | What | Where |
|---|---|---|
| Apps | Logs + traces + errors | OpenSearch |
| VMs | CPU/mem/disk/load | Prometheus → Grafana |
| OpenSearch itself | Health/disk/retention | Self-checks |
| All 19 bank VMs | Up/down + resources | Alert CronJob every 5min |

**Alerts go to Telegram** — you don't need to check dashboards constantly.

---

## Slide 5 — The Honest Part (what's not perfect)

| Issue | Status |
|---|---|
| Single OpenSearch node | If .38 dies, rebuild from backups (~hours) |
| SeaweedFS filer :7777 | Still open — needs dev team auth work |
| Dev UI :8088 | No login — internal network only |
| Credentials in plaintext file | Needs vault migration |

**We're not hiding these** — they're documented in the runbook.

---

## Slide 6 — Your First Week

- [ ] Read `Acme_OpenSearch_Final_docmntaions.md` (the main doc)
- [ ] Try :8088 search with a real phone number
- [ ] Check Telegram group — see what alerts look like
- [ ] Run the 5 health check commands (runbook has them)
- [ ] Know who to ask when something breaks

---

## Slide 7 — When Something Breaks

```
No logs?     → Check Fluent Bit → Data Prepper → OpenSearch
No traces?   → Check OTEL_EXPORTER_OTLP_ENDPOINT
Old data?    → Default is last 2h — change to now-7d
Alerts spam? → 4h throttle — same alert won't repeat
Everything?  → Restart: OpenSearch → Data Prepper → observability-search
```

---

## Slide 8 — What's Next

| Priority | Item |
|---|---|
| Now | Your team learns the tools, reads the docs |
| Soon | SeaweedFS filer auth (needs dev team) |
| Later | HA cluster (3 OpenSearch VMs), vault for credentials |

**The platform works.** Your job is to own it — the docs have everything.

---

## Quick Reference (leave this slide up)

```
Search:    http://192.0.2.10:8088
Dashboards: https://192.0.2.10:4510
Grafana:   https://192.0.2.10:2111
Traces:    http://192.0.2.10:21890
Alerts:    Telegram → AcmeObservability

VMs:  .38 observability | .39 storage | .21 k8s master
SSH:  user@<ip> / <REDACTED>
Docs: /home/work/Documents/acme/opensearch /
```
