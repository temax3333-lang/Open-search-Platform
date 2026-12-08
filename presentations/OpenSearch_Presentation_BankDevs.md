# Acme Bank — Observability Platform for Developers
## Guide & Overview for the Dev Team

**What you get:** every service you ship is automatically watched — logs, traces, and errors land in one searchable place, and the team gets alerted before customers complain.

---

## Slide 1 — What This Means For You

**Your services are already monitored.** You don't install anything new to get basic coverage:

- ✅ **Logs** — stdout/stderr auto-collected from every pod (Fluent Bit)
- ✅ **Traces** — distributed tracing if your service has the OTel agent
- ✅ **Alerts** — team gets Telegram alerts when things break
- ✅ **Search** — find any request by phone, account, or traceId

---

## Slide 2 — The One Tool You Need: observability-search

**URL:** `http://192.0.2.10:8088`

Search your service's logs and traces without touching OpenSearch dashboards:

| You want to find... | Search by... |
|---|---|
| Everything about a customer | **phone number** (any format works) |
| Everything about an account | **account number** |
| One request end-to-end | **traceId** |
| Errors in your service | service name + level=ERROR |
| A specific log line | text search |

**Phone formats all work:** `0911...`, `+251911...`, `251911...`, with spaces — normalized automatically.

---

## Slide 3 — How to Add Tracing to Your Service (5 min)

If your service isn't traced yet, add the OTel Java agent:

```bash
# JVM arg
-javaagent:/path/to/opentelemetry-javaagent.jar

# Env vars
OTEL_EXPORTER_OTLP_ENDPOINT=http://192.0.2.10:21890
OTEL_SERVICE_NAME=your-service-name        # shows in service map
OTEL_TRACES_SAMPLER=parentbased_traceidratio
OTEL_TRACES_SAMPLER_ARG=1.0                # 100% sampling (current setting)
```

**That's it** — no code changes for basic tracing. Spans appear in `otel-v1-apm-span-*` within seconds.

For non-JVM services: any OTLP-compatible SDK works — send to `192.0.2.10:21890`.

---

## Slide 4 — The traceId Convention (important for correlation)

**Log lines must include the traceId for log↔trace linking:**

```
2026-12-07T10:15:32 INFO  [traceId:abc123def456] PaymentService - processing payment
                        ^^^^^^^^^^^^^^^^^^^^
                        THIS is what links the log to the trace
```

Supported formats (grok patterns handle all three):
- `[traceId:xxx]`
- `[trace=xxx]`
- `[trace_id=xxx]`

**If your log pattern doesn't include traceId,** the :8088 search can't correlate logs↔traces for your service — ask your team lead to add it to the logging pattern (usually one line in logback/log4j config).

---

## Slide 5 — What Gets Collected Automatically

You don't configure anything for these:

| Data | How | Where it lands |
|---|---|---|
| stdout/stderr logs | Fluent Bit DaemonSet on every node | `prod-app-logs-YYYY.MM.DD` |
| Kubernetes events | Built-in | Same pipeline |
| JVM metrics | If Micrometer/OTel metrics enabled | Prometheus → Grafana |

**Retention:** logs ~30 days local + monthly archive to MinIO (indefinite). Traces 14 days.

---

## Slide 6 — Searching: Real Examples

### Find all activity for a phone number
```
http://192.0.2.10:8088 → search: 0911XXXXXXX → time: now-7d
```
Returns: all log lines + trace spans mentioning that MSISDN.

### Find a failed request
```
search: service-name → filter: level=ERROR → time: now-24h
```

### Trace one request across services
```
Get traceId from log → search traceId → see every hop
```

---

## Slide 7 — Dashboards (OpenSearch Dashboards :4510)

For deeper analysis, use OpenSearch Dashboards:

- **`https://192.0.2.10:4510`** — login with your OpenSearch user
- Pre-built dashboards: service health, error rates, trace analytics
- Dev team credentials: check `credentials.md` or ask lead

**For most daily work, :8088 is faster** — Dashboards is for ad-hoc analysis.

---

## Slide 8 — When Something Breaks

**You don't need to check dashboards — alerts come to you.**

| Alert type | What it means | What to do |
|---|---|---|
| `[CRIT] VM/node DOWN` | A server is unreachable | Check infra team |
| `[CRIT] No spans for 20min` | Trace pipeline dead — your service's traces aren't arriving | Check OTel endpoint config |
| `[WARN] OpenSearch disk 85%` | Storage filling | Infra team handles |
| `[WARN] ISM failures` | Retention job failed on some indices | Infra team handles |
| `[INFO] Auto-healed replicas` | ISM bug fixed itself | No action needed |

**Telegram group:** `AcmeObservability` — everyone gets alerts.

---

## Slide 9 — Adding a New Service Checklist

When you deploy a new service:

- [ ] **Logs** — automatic (stdout → Fluent Bit). Just make sure logs go to stdout, not files.
- [ ] **Traces** — add OTel agent + `OTEL_EXPORTER_OTLP_ENDPOINT=http://192.0.2.10:21890`
- [ ] **traceId in logs** — add to logging pattern so :8088 correlation works
- [ ] **service.name** — set `OTEL_SERVICE_NAME` so it shows correctly in service map
- [ ] **Test** — after deploy, search :8088 for your service name → verify logs+traces appear

---

## Slide 10 — Common Issues & Fixes

| Problem | Cause | Fix |
|---|---|---|
| Logs not appearing | App writes to file, not stdout | Log to stdout/stderr |
| Traces not appearing | Wrong OTLP endpoint | Must be `192.0.2.10:21890` |
| traceId not linking | Log pattern missing `[traceId:]` | Add to logback/log4j pattern |
| Service shows as "unknown" | `OTEL_SERVICE_NAME` not set | Set env var |
| Old data not found | Default search = last 2h | Add `time=now-7d` to URL |

---

## Slide 11 — What We're Asking From You

1. **Use :8088 for debugging** — before asking infra, search your own service's logs/traces
2. **Add traceId to log patterns** — if your service doesn't have it, that's the #1 correlation gap
3. **Set OTEL_SERVICE_NAME** — so your service is identifiable in dashboards
4. **Report gaps** — if search doesn't find what you expect, tell us — grok patterns may need updating for your log format
5. **Don't bypass** — don't write custom log shippers; the pipeline handles everything

---

## Slide 12 — Quick Reference Card

```
Search UI:     http://192.0.2.10:8088
Dashboards:    https://192.0.2.10:4510
OTLP traces:   http://192.0.2.10:21890
Log ingest:    http://192.0.2.10:2021
Prometheus:    http://192.0.2.10:8183
Grafana:       https://192.0.2.10:2111
Telegram:      @acmeobservabilitybot → AcmeObservability group

traceId format: [traceId:xxx] or [trace=xxx] in log line
OTel agent:     opentelemetry-javaagent 2.x
```

---

## Appendix — For Your Team Lead

- **Full docs:** `Acme_OpenSearch_Final_docmntaions.md` (architecture), `Observability_Search_App.md` (UI internals)
- **Changes log:** every pipeline/grok change is logged with reason + rollback
- **Grok patterns:** `/opt/data-prepper/pipelines.yaml.tmpl` — if your log format isn't parsing, we add a pattern
- **Retention:** logs ~30d local + archive forever in MinIO; traces 14d
- **Known gap:** if your service writes logs to files (not stdout), they won't be collected — check your logging config
