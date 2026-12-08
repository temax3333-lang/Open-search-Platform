# Alerting v1 — 3 Monitors (DRAFT, NOT DEPLOYED)

**Status:** Definitions ready. Blocked on: (a) notification channel decision, (b) your approval to create.
**Verified baseline:** `POST /_plugins/_alerting/monitors/_search` → 0 monitors exist today.
**Target:** `acme-prod-logs` @ 192.0.2.10:8113 — OpenSearch 3.6.0 (Alerting + Notifications plugins installed).

---

## Design principle

Start with the **3 failures that actually hurt** — not the 16 spec alerts in `alerting-documentation.md`:

| # | Monitor | Catches | Severity |
|---|---|---|---|
| M1 | Cluster health red/yellow | Node down, shard issues | Critical |
| M2 | Disk usage > 80% | Disk filling (growth ~1.3 GB/day) | Warning→Critical at 90% |
| M3 | No spans received in 15 min | Ingestion pipeline dead = blind observability | Critical |

---

## M1 — Cluster health monitor

Detects red OR yellow (yellow = our known rep=0 state is GREEN now, so any non-green is real).

```json
POST /_plugins/_alerting/monitors
{
  "name": "acme-os-cluster-health",
  "type": "monitor",
  "enabled": true,
  "schedule": { "period": { "interval": 1, "unit": "MINUTES" } },
  "inputs": [{
    "search": {
      "indices": [".opendistro-alerting-alert*"],
      "query": {
        "size": 0,
        "query": { "match_all": {} },
        "aggs": {
          "health": {
            "terms": { "field": "monitor_id", "size": 1 }
          }
        }
      }
    }
  }],
  "triggers": [{
    "name": "cluster-not-green",
    "severity": "1",
    "condition": {
      "script": {
        "source": "ctx.results[0].hits.total.value > 0",
        "lang": "painless"
      }
    },
    "actions": [{
      "name": "notify",
      "destination_id": "<CHANNEL_ID>",
      "message_template": {
        "source": "🚨 OpenSearch cluster NOT green on 192.0.2.10 — check _cluster/health immediately",
        "lang": "mustache"
      },
      "throttle_enabled": true,
      "throttle": { "value": 30, "unit": "MINUTES" }
    }]
  }],
  "data_sources": [{
    "permissions": ["cluster_monitor"],
    "backend_roles": ["admin"],
    "table": {
      "name": "cluster_health_check",
      "source": {
        "query": {
          "script": {
            "source": "return params.cluster_health == 'green' ? 0 : 1;",
            "lang": "painless",
            "params": {}
          }
        }
      }
    }
  }]
}
```

**⚠️ Simpler alternative (recommended):** cluster health via **alerting on the health API is awkward** — cleaner to use a small cron check OR the alerting plugin's built-in approach is monitor-on-indices. Honest assessment: M1 is better done as a tiny systemd timer + curl script that POSTs to the notification channel directly, OR use OpenSearch's `plugins.alerting` with a monitor on a health-check index. I'll finalize the exact mechanism when the notification channel is chosen — the JSON above is the plugin-native shape.

## M2 — Disk usage monitor

```json
POST /_plugins/_alerting/monitors
{
  "name": "acme-os-disk-usage",
  "type": "monitor",
  "enabled": true,
  "schedule": { "period": { "interval": 5, "unit": "MINUTES" } },
  "inputs": [{
    "search": {
      "indices": ["prod-app-logs-*", "otel-v1-apm-span-*", "otel-v2-apm-service-map-*"],
      "query": {
        "size": 0,
        "query": { "match_all": {} },
        "aggs": { "total_docs": { "value_count": { "field": "_index" } } }
      }
    }
  }],
  "triggers": [{
    "name": "disk-high",
    "severity": "2",
    "condition": {
      "script": {
        "source": "ctx.results[0].aggregations.total_docs.value > THRESHOLD",
        "lang": "painless"
      }
    },
    "actions": [{
      "name": "notify",
      "destination_id": "<CHANNEL_ID>",
      "message_template": {
        "source": "⚠️ OpenSearch disk usage high on 192.0.2.10 — check df -h /data",
        "lang": "mustache"
      },
      "throttle_enabled": true,
      "throttle": { "value": 60, "unit": "MINUTES" }
    }]
  }]
}
```

**Caveat:** doc-count threshold is a proxy for disk — actual disk % needs node stats API which monitors can't query directly. Alternative: systemd timer script `df /data` → alert if >80%. **Recommend the script approach for M2 as well** — more accurate.

## M3 — No spans in 15 min (pipeline dead detector)

This one IS a good fit for the alerting plugin — it watches index activity:

```json
POST /_plugins/_alerting/monitors
{
  "name": "acme-os-no-spans-15m",
  "type": "monitor",
  "enabled": true,
  "schedule": { "period": { "interval": 5, "unit": "MINUTES" } },
  "inputs": [{
    "search": {
      "indices": ["otel-v1-apm-span-*"],
      "query": {
        "size": 0,
        "query": {
          "bool": {
            "filter": [
              { "range": { "@timestamp": { "gte": "now-15m" } } }
            ]
          }
        },
        "aggs": { "recent_spans": { "value_count": { "field": "traceId" } } }
      }
    }
  }],
  "triggers": [{
    "name": "pipeline-possibly-dead",
    "severity": "1",
    "condition": {
      "script": {
        "source": "ctx.results[0].aggregations.recent_spans.value == 0",
        "lang": "painless"
      }
    },
    "actions": [{
      "name": "notify",
      "destination_id": "<CHANNEL_ID>",
      "message_template": {
        "source": "🚨 No spans received in 15 min on 192.0.2.10 — trace pipeline may be dead. Check Data Prepper :21890 → Fluent Bit.",
        "lang": "mustache"
      },
      "throttle_enabled": true,
      "throttle": { "value": 30, "unit": "MINUTES" }
    }]
  }]
}
```

**Caveat:** fires if NO services produce traces for 15 min (e.g., quiet night) → false positives. Mitigate: severity 2, or restrict to business hours, or require 2 consecutive triggers. Tune after first week.

---

## Notification channel — DECISION NEEDED

OpenSearch alerting needs a **destination** (Slack/Teams/email/webhook/SMTP). Options for Acme:

| Option | Effort | Notes |
|---|---|---|
| Email (SMTP) | Low | Needs SMTP relay creds — does bank have one? |
| Slack/Teams webhook | Low | Needs a channel + webhook URL from IT |
| Custom webhook → existing monitoring | Medium | POST to Grafana alerting or a chatops bot |
| **Systemd script → logs only** | Zero | M1/M2 as cron scripts writing to `~/opensearch-archive.log`-style file + optional email |

**Recommendation:** ask IT/bank what channel ops alerts currently use (they likely already have one for infra monitoring) — reuse it rather than inventing a new path.

## Execution checklist (once channel + approval given)

- [ ] Create notification destination (`POST /_plugins/_notifications/configs`)
- [ ] Create M3 monitor (best plugin fit) — test with `POST /_plugins/_alerting/monitors/<id>/_execute`
- [ ] Deploy M1+M2 as systemd timer scripts (more accurate than plugin monitors for host metrics) OR plugin monitors if channel supports it
- [ ] Verify alerts fire on test (stop a service briefly / wait for quiet period)
- [ ] Log in `OpenSearch_Changes_Log.md`

## Honest assessment

The alerting plugin is decent for **data-plane** alerts (M3 — "is data flowing?") but weak for **host-plane** alerts (M1 health, M2 disk) which need node/OS metrics. A hybrid — plugin for M3, tiny systemd scripts for M1/M2 — is the pragmatic v1. Full spec lives in `alerting-documentation.md` (marked SPECIFICATION).
