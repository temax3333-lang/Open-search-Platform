# Acme Bank — Observability Platform
## How It Works

**One sentence:** every bank service sends its logs and traces to one place — you search them, get alerts, and see problems before customers do.

---

## 1. The Big Picture

```
┌─────────────────────────────────────────────┐
│  Bank apps (k8s)                            │
│  ┌─────────┐  ┌─────────┐  ┌─────────┐      │
│  │ logs    │  │ traces  │  │ metrics │      │
│  └────┬────┘  └────┬────┘  └────┬────┘      │
└───────┼────────────┼────────────┼───────────┘
        ▼            ▼            ▼
   ┌────────────────────────────────┐
   │  Data Prepper (.38:2021)       │  ← collects & parses
   └───────────────┬────────────────┘
                   ▼
   ┌────────────────────────────────┐
   │  OpenSearch (.38:8113)         │  ← stores everything
   └───┬───────────┬──────────┬─────┘
       ▼           ▼          ▼
   ┌───────┐  ┌─────────┐ ┌──────────┐
   │ :8088 │  │ :4510   │ │ Telegram │
   │ search│  │dashboards│ │ alerts   │
   └───────┘  └─────────┘ └──────────┘
```

**Three tools you'll actually use:**

| Tool | URL | What for |
|---|---|---|
| Search | `http://192.0.2.10:8088` | Find logs/traces by phone, account, traceId |
| Dashboards | `https://192.0.2.10:4510` | OpenSearch dashboards |
| Alerts | Telegram → `AcmeObservability` | Automatic notifications |

---

## 2. How Data Gets There

```
App prints a log line
      │
      ▼
Fluent Bit (sidecar) picks it up
      │
      ▼
Data Prepper parses it → sends to OpenSearch
      │
      ▼
Stored in index → searchable in :8088
```

**For traces, an app needs one setting:**

```
OTEL_EXPORTER_OTLP_ENDPOINT=http://192.0.2.10:21890
```

Everything else — collection, parsing, storage, alerts — is automatic.

---

## 3. What Gets Collected

| Data | What it shows | Kept for |
|---|---|---|
| App logs | What each service did | ~30 days, then archived |
| Traces | One request's journey across services | 14 days |
| Metrics | CPU/mem/disk per VM | via Prometheus → Grafana |

**Automatic cleanup:** old data deletes itself on schedule — disk usage stays flat.

---

## 4. Searching — The Main Tool

Open `http://192.0.2.10:8088` and search by:

- **Phone number** — any format works (09…, 251…, +251…)
- **Account number**
- **traceId** — one request end-to-end across all services
- **Service name** — e.g. `payment-service`
- **Keywords** — errors, transaction IDs, anything in the log

**Example:** a customer says "my transfer failed at 2pm" → search their phone → see every service that touched that request, in order.

---

## 5. Alerts — You Don't Watch Dashboards

A check runs **every 5 minutes** and sends Telegram alerts for:

- OpenSearch itself unhealthy / disk filling
- Trace pipeline stopped
- Any of the 19 bank VMs down, out of memory, or disk full
- Other critical errors

**Same alert won't spam** — repeats are throttled to once per 4 hours.
**Weekly report** — every Monday 08:00, VM status summary to the group.

---

## 6. The Honest Part

| Thing | Status |
|---|---|
| One OpenSearch server | If it dies, restore from backups (~hours) |
| SeaweedFS file browser port | Still open — auth work in progress |
| Search UI | No login — internal network only |
| Passwords | In a file — moving to vault later |

**None of these block daily use.** They're tracked in the docs.

---

## 7. Quick Reference

```
Search logs/traces :  http://192.0.2.10:8088
Dashboards        :  https://192.0.2.10:4510
Grafana           :  https://192.0.2.10:2111
Alerts            :  Telegram → AcmeObservability

Main VM           :  192.0.2.10 (everything observability)
Storage VM        :  192.0.2.11 (backups, SeaweedFS)
k8s cluster       :  .21 master, .22-.26 workers

SSH               :  user@<ip> / <REDACTED>
Docs              :  /home/work/Documents/acme/opensearch /
```

---

## Live Demo (if time)

1. Open `:8088` → search a real phone number → show logs + trace
2. Open Telegram group → show a recent alert
3. Show `/_cluster/health` → green
