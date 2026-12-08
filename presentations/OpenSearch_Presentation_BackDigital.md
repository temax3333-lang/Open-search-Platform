# Acme Bank — Observability Platform
## Handover Guide for the Back Digital Team

**Simple version:** your apps send logs and traces to one place. You search them, get alerts, and sleep better.

---

## Slide 1 — What You Got

```
┌─────────────────────────────────────────────────────────────┐
│                    YOUR APPS (k8s cluster)                   │
│         ~40 services: banking, USSD, IB, backoffice          │
└──────────────────────────┬──────────────────────────────────┘
                           │
              ┌────────────┴────────────┐
              ▼                         ▼
        ┌──────────┐              ┌──────────┐
        │  LOGS    │              │ TRACES   │
        │ stdout   │              │ OTel     │
        └────┬─────┘              └────┬─────┘
             │                         │
             ▼                         ▼
      ┌─────────────┐          ┌─────────────┐
      │ Data Prepper│          │ Data Prepper│
      │   :2021     │          │   :21890    │
      └──────┬──────┘          └──────┬──────┘
             │                        │
             └────────┬───────────────┘
                      ▼
              ┌───────────────┐
              │  OpenSearch   │
              │   :8113       │
              │  (the brain)  │
              └───────┬───────┘
                      │
        ┌─────────────┼─────────────┐
        ▼             ▼             ▼
   ┌─────────┐  ┌──────────┐  ┌──────────┐
   │Developer│  │ Dashboards│  │Prometheus│
   │   UI    │  │   :4510   │  │  :8183   │
   │ :8088   │  │           │  │ Grafana  │
   └─────────┘  └──────────┘  │  :2111   │
                              └──────────┘
```

**That's it.** Apps → Data Prepper → OpenSearch → you search/alert.

---

## Slide 2 — Where Things Live (the only map you need)

| What | Where | URL/Path |
|---|---|---|
| **Search UI** (use this daily) | observability VM | `http://192.0.2.10:8088` |
| Dashboards (deep analysis) | observability VM | `https://192.0.2.10:4510` |
| Metrics (CPU/mem/disk) | observability VM | `https://192.0.2.10:2111` |
| Alerts | Telegram group | `AcmeObservability` |
| VM health report | Telegram | auto, Mondays 08:00 |
| Backups | storage VM | MinIO on `192.0.2.11` |

**Three VMs matter:**
- `.38` = observability (everything lives here)
- `.39` = storage (backups)
- `.21` = k8s master (kubectl, alert jobs)

---

## Slide 3 — How to Search (the thing you'll do most)

**URL:** `http://192.0.2.10:8088`

```
┌─────────────────────────────────────────┐
│  Search box: [phone / account / traceId] │
│  Time range: [now-2h ▼]                  │
│                                         │
│  Results: logs + traces together         │
└─────────────────────────────────────────┘
```

**Search by:**
- **Phone** — any format works (`09...`, `+251...`, `251...`)
- **Account number**
- **traceId** — one request across all services
- **Service name** — everything from one app

**Gotcha:** default time window is last 2 hours. For older data, change to `now-7d` or `now-30d`.

---

## Slide 4 — How Data Gets In (simple version)

```
Your app prints a log line
        │
        ▼
Fluent Bit picks it up (runs on every server automatically)
        │
        ▼
Data Prepper receives it, tries 15 "grok patterns" to parse fields
        │
        ▼
OpenSearch stores it in prod-app-logs-YYYY.MM.DD
```

**Traces:** your app's OTel agent sends spans to `192.0.2.10:21890` → Data Prepper → OpenSearch.

**You don't configure collection** — it's automatic for logs. For traces, set one env var:
```
OTEL_EXPORTER_OTLP_ENDPOINT=http://192.0.2.10:21890
```

---

## Slide 5 — How Long Data Lives

| Data | Kept for | Then |
|---|---|---|
| App logs | ~30 days local | Archived to MinIO forever |
| Trace spans | 14 days | Deleted (too bulky) |
| Service maps | 30 days | Deleted |
| Dashboards/config | Forever | Backed up in snapshots |

**Archive job** runs Sundays 02:00 — snapshots old logs to MinIO, then deletes local copies. Log at `~/opensearch-archive.log` on .38.

---

## Slide 6 — Alerts (what you'll see in Telegram)

Every 5 minutes, a job checks everything and posts to **AcmeObservability**:

```
[CRIT] OpenSearch cluster status: red
[CRIT] VM/node DOWN: k8s-worker-2(192.0.2.25)
[WARN] VM usage: middleware-1(192.0.2.30) mem%=87
[WARN] OpenSearch disk 82% used
[INFO] Auto-healed replicas=0 on: .opendistro-ism-managed-index-history-...
```

**Rules:**
- Same alert max 1×/4 hours (no spam)
- `[CRIT]` = act now, `[WARN]` = keep an eye, `[INFO]` = FYI
- Weekly full VM report every Monday 08:00

---

## Slide 7 — What You Own vs What's Documented

| You can change... | How | Risk |
|---|---|---|
| Alert thresholds | Edit `check.sh` ConfigMap | Low — test first |
| Add dashboard | OpenSearch Dashboards :4510 | Low |
| Grok patterns (log parsing) | `pipelines.yaml.tmpl` → restart DP | Medium — test on staging |
| Dev UI features | `app.py` → restart service | Medium — it's one big file |
| Retention policies | ISM API | High — wrong policy = data loss |
| Add VM to monitoring | Prometheus config | Low |

**Golden rule:** every change → write it in `OpenSearch_Changes_Log.md` with date, what, why, rollback.

---

## Slide 8 — Files You Must Not Break

| File | What happens if you break it |
|---|---|
| `/opt/data-prepper/pipelines.yaml.tmpl` | Logs stop parsing or get mangled — silent data corruption |
| `/etc/data-prepper/dp-sink.env` | Data Prepper can't authenticate → ingestion stops |
| `/opt/observability-search/app.py` | :8088 UI dies — devs can't search |
| `opensearch-alert-check-script` ConfigMap | Alerts stop or spam Telegram |
| ISM policies | Wrong delete = **permanent data loss** |

**Before editing anything:** `cp file file.backup-$(date +%s)` — always backup first.

---

## Slide 9 — Security: What's Locked Down vs What's Open

| Service | Auth? | Status |
|---|---|---|
| OpenSearch :8113 | ✅ username/password | Done |
| Dashboards :4510 | ✅ same users | Done |
| Data Prepper password | ✅ in env file | Done |
| SeaweedFS S3 :7222 | ✅ access keys | Done |
| **Redis** | ✅ `redis_app` user | Done this week |
| SeaweedFS filer :7777 | ❌ **open** | ⚠️ needs dev work |
| Dev UI :8088 | ❌ open | Internal only — OK for now |
| credentials.md | plaintext | ⚠️ move to vault |

**Your action items:** filer auth, vault migration, role narrowing.

---

## Slide 10 — Known Issues (honest list)

| Issue | Impact | Fix |
|---|---|---|
| **Single OpenSearch node** | .38 dies → hours rebuild | HA plan exists (3 VMs) |
| SeaweedFS filer :7777 open | Files accessible without auth | Dev team must add auth |
| `ingest_writer` role too powerful | Can change ISM policies | Needs admin cert to narrow |
| Prometheus on same VM | If .38 dies, VM alerts blind | WARN alert covers this |
| Telegram via one worker | If wo2 drains, alerts pause | Documented limitation |

---

## Slide 11 — First Week Checklist

- [ ] Read `Acme_OpenSearch_Final_docmntaions.md` (the main doc)
- [ ] Run the 5 health check commands (runbook has them)
- [ ] Try :8088 search with a real phone number
- [ ] Look at Telegram group — see what alerts look like
- [ ] SSH to .38, .39, .21 — confirm access works
- [ ] Check `credentials.md` — confirm passwords work
- [ ] Skim `OpenSearch_Changes_Log.md` — see what was changed and why

---

## Slide 12 — When Something Breaks

```
No logs appearing?
  → Check Fluent Bit pods → Data Prepper → OpenSearch health

No traces?
  → Check app's OTEL_EXPORTER_OTLP_ENDPOINT = http://192.0.2.10:21890

Logs appear but fields empty?
  → Grok pattern doesn't match your format → ask observability team

timeId not linking logs↔traces?
  → Your log pattern needs [traceId:xxx] or [trace=xxx]

Cluster yellow/red?
  → Check alert group — usually ISM replica bug (auto-heals)

Everything down?
  → Restart order: OpenSearch → Dashboards/Data Prepper → observability-search
  → NEVER restart Data Prepper before OpenSearch is healthy
```

---

## Slide 13 — Quick Reference Card

```
┌─────────────────────────────────────────────────┐
│  Search UI:     http://192.0.2.10:8088         │
│  Dashboards:    https://192.0.2.10:4510        │
│  Grafana:       https://192.0.2.10:2111        │
│  Prometheus:    http://192.0.2.10:8183         │
│  OTLP traces:   http://192.0.2.10:21890        │
│  Log ingest:    http://192.0.2.10:2021         │
│                                                 │
│  VMs:  .38 observability | .39 storage | .21 k8s│
│  SSH:  user@<ip> password: <REDACTED>               │
│  kubectl: sudo KUBECONFIG=/etc/rancher/rke2/... │
│                                                 │
│  Telegram: AcmeObservability group          │
│  Docs: /home/work/Documents/acme/opensearch /    │
└─────────────────────────────────────────────────┘
```

---

## Slide 14 — What to Ask Us vs What You Can Do

| You can do yourself | Ask observability team |
|---|---|
| Search logs/traces | Grok pattern changes |
| Add dashboards | ISM policy changes |
| Read docs/runbook | Data Prepper pipeline edits |
| Check alerts | Archive script changes |
| Restart services | New integrations |
| kubectl get pods/logs | Security role changes |

**We're not disappearing** — but the goal is your team runs this day-to-day. Everything you need is in the docs.

---

## Appendix — The Documents

| Doc | Read when... |
|---|---|
| `Acme_OpenSearch_Final_docmntaions.md` | You want the full picture — start here |
| `OpenSearch_Runbook.md` | Something breaks — incident response |
| `OpenSearch_Changes_Log.md` | You want to know what changed and why |
| `credentials.md` | You need a password |
| `acme--scripts/` | You want to see/edit the actual scripts |
| `tackover time/` | Historical context — proposals, drafts |
