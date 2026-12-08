#!/usr/bin/env python3

import base64
import html
import http.client
import os
import ssl
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BIND = os.environ.get("OBSERVABILITY_BIND", "127.0.0.1").strip()
PORT = int(os.environ.get("OBSERVABILITY_PORT", "8088"))
ENVIRONMENT = os.environ.get("OBSERVABILITY_ENVIRONMENT", "uat").strip()
ENVIRONMENT_LABEL = os.environ.get(
    "OBSERVABILITY_ENV_LABEL",
    ENVIRONMENT.upper()
).strip()
CURRENT_YEAR = __import__("datetime").datetime.now().year

OPENSEARCH = os.environ.get("OPENSEARCH_URL", "http://127.0.0.1:9200").rstrip("/")
OPENSEARCH_USERNAME = os.environ.get("OPENSEARCH_USERNAME", "")
OPENSEARCH_PASSWORD = os.environ.get("OPENSEARCH_PASSWORD", "")
OPENSEARCH_CA = os.environ.get("OPENSEARCH_CA", "")

# Prefer a systemd credential over an environment variable for the password.
if not OPENSEARCH_PASSWORD:
    credentials_dir = os.environ.get("CREDENTIALS_DIRECTORY", "")
    credential_path = os.path.join(credentials_dir, "opensearch-password")

    if credentials_dir and os.path.isfile(credential_path):
        with open(credential_path, "r", encoding="utf-8") as f:
            OPENSEARCH_PASSWORD = f.read().strip()
TRACE_INDEX = os.environ.get("TRACE_INDEX", "otel-v1-apm-span*")
LOG_INDEX = os.environ.get("LOG_INDEX", "logs-v2-*")

# Reverse proxy: this app owns a few paths; EVERYTHING else is
# forwarded to OpenSearch Dashboards. This lets a single HTTPS
# endpoint serve both tools.
DASHBOARDS_UPSTREAM = "https://192.0.2.10:4510"

# Exact paths owned by this app: see APP_EXACT_PATHS below.
# Path prefixes owned by this app: see APP_PREFIX_PATHS below.

PROXY_HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate",
    "proxy-authorization", "te", "trailer",
    "transfer-encoding", "upgrade", "host", "content-length",
}
LOG_EXPLORE_SOURCE = os.environ.get(
    "LOG_EXPLORE_SOURCE", "logs-application"
).strip()

DASHBOARDS_BASE = os.environ.get("DASHBOARDS_BASE", "http://localhost:5601").rstrip("/")
WORKSPACE = os.environ.get("DASHBOARDS_WORKSPACE", "").strip()
workspace_prefix = f"/w/{WORKSPACE}" if WORKSPACE else ""
DASHBOARD_ID = os.environ.get("DASHBOARDS_DEVELOPER_DASHBOARD_ID", "").strip()

TRACE_DV = os.environ.get("TRACE_DATA_VIEW_ID", "").strip()
LOG_DV = os.environ.get("LOG_DATA_VIEW_ID", "").strip()

ROUTE_FIELD = "span.attributes.http@route"
METHOD_FIELD = "span.attributes.http@request@method"
STATUS_FIELD = "span.attributes.http@response@status_code"
DURATION_FIELD = "durationInNanos"

TRACE_RE = re.compile(r"^[0-9a-fA-F]{32}$")

APP_EXACT_PATHS = {
    "/", "/search", "/journey", "/help", "/health",
    "/history", "/errors", "/failed-logs", "/logs",
}
APP_PREFIX_PATHS = ("/trace/", "/suggest")

HISTORY_COOKIE = "acme_recent"
HISTORY_MAX = 8


def read_history_cookie(cookie_header):
    """Parse the recent-searches cookie into a list of entries."""
    for part in (cookie_header or "").split(";"):
        part = part.strip()
        if part.startswith(HISTORY_COOKIE + "="):
            try:
                data = json.loads(
                    urllib.parse.unquote(
                        part.split("=", 1)[1]
                    )
                )
                if isinstance(data, list):
                    return data
            except Exception:
                return []
    return []


def history_entry_for(path, query):
    """Build a {label,url,ts} entry for a completed search/journey."""
    q = urllib.parse.parse_qs(query or "")

    def g(k):
        return (q.get(k) or [""])[0].strip()

    if path == "/journey":
        who = g("phone") or g("account")
        if not who:
            return None
        label = ("phone " if g("phone") else "account ") + who
    elif path == "/logs":
        bits = [
            g("service"), g("level"), g("q"),
            g("phone"), g("account"), g("trace"),
        ]
        label = "logs " + " ".join(
            b for b in bits if b
        )
        if not label.strip("logs "):
            return None
    elif path == "/search":
        mode = g("mode") or "endpoint"
        if mode == "trace":
            if not g("trace"):
                return None
            label = "trace " + g("trace")[:12]
        elif mode == "log":
            bits = [
                g("log_service"), g("log_level"),
                g("log_message"), g("log_phone"),
                g("log_account"), g("log_trace"),
            ]
            label = "logs " + " ".join(
                b for b in bits if b
            )
        else:
            bits = [
                g("endpoint"), g("service"), g("method"),
                g("status"), g("phone"), g("account"),
            ]
            label = " ".join(b for b in bits if b)
        if not label.strip():
            return None
        label = "search " + label.strip()
    else:
        return None

    label = label[:80]
    return {
        "label": label,
        "url": path + ("?" + query if query else ""),
        "ts": int(time.time()),
    }


def history_set_cookie(path, query, cookie_header):
    """Return a Set-Cookie header value, or None."""
    entry = history_entry_for(path, query)
    if not entry:
        return None

    items = read_history_cookie(cookie_header)
    items = [
        i for i in items
        if isinstance(i, dict) and i.get("url") != entry["url"]
    ]
    items.insert(0, entry)
    items = items[:HISTORY_MAX]

    raw = urllib.parse.quote(
        json.dumps(items, separators=(",", ":"))
    )
    return (
        f"{HISTORY_COOKIE}={raw}; Path=/; "
        "Max-Age=2592000; SameSite=Lax"
    )


# ---------------------------------------------------------
# OpenSearch
# ---------------------------------------------------------

def _os_headers():
    headers = {"Content-Type": "application/json"}

    if OPENSEARCH_USERNAME:
        raw = f"{OPENSEARCH_USERNAME}:{OPENSEARCH_PASSWORD}".encode("utf-8")
        token = base64.b64encode(raw).decode("ascii")
        headers["Authorization"] = f"Basic {token}"

    return headers


def _os_ssl_context():
    if not OPENSEARCH.startswith("https://"):
        return None

    if OPENSEARCH_CA:
        return ssl.create_default_context(cafile=OPENSEARCH_CA)

    return ssl.create_default_context()


def os_search_index(index, body):
    req = urllib.request.Request(
        f"{OPENSEARCH}/{index}/_search",
        data=json.dumps(body).encode("utf-8"),
        headers=_os_headers(),
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=10, context=_os_ssl_context()) as r:
            return json.loads(r.read().decode("utf-8"))

    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        raise RuntimeError(
            f"OpenSearch HTTP {e.code}: {detail}"
        )

    except Exception as e:
        raise RuntimeError(
            f"OpenSearch query failed: {e}"
        )


def os_search(body):
    return os_search_index(TRACE_INDEX, body)


def resolve_trace(trace_id):
    data = os_search({
        "size": 1,
        "_source": [
            "traceId",
            "spanId",
            "serviceName",
            "name",
            "startTime",
            "endTime"
        ],
        "sort": [
            {"startTime": {"order": "asc"}}
        ],
        "query": {
            "term": {
                "traceId": trace_id
            }
        }
    })

    hits = data.get("hits", {}).get("hits", [])

    if not hits:
        return None

    return hits[0].get("_source", {})



# ---------------------------------------------------------
# Time helpers
# ---------------------------------------------------------

def parse_trace_time(value):
    if value is None:
        return None

    try:
        if isinstance(value, (int, float)):
            n = float(value)

            if n > 1e17:
                n /= 1_000_000_000
            elif n > 1e14:
                n /= 1_000_000
            elif n > 1e11:
                n /= 1_000

            return datetime.fromtimestamp(
                n,
                tz=timezone.utc
            )

        s = str(value).strip()

        if s.endswith("Z"):
            s = s[:-1] + "+00:00"

        dt = datetime.fromisoformat(s)

        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)

        return dt.astimezone(timezone.utc)

    except Exception:
        return None


def iso_z(dt):
    return (
        dt.astimezone(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def parse_custom_time(value):
    """
    Convert HTML datetime-local in EAT/UTC+03
    to an ISO UTC timestamp for OpenSearch.
    """
    if not value:
        return None

    try:
        dt = datetime.fromisoformat(value)

        eat = timezone(
            timedelta(hours=3)
        )

        if dt.tzinfo is None:
            dt = dt.replace(
                tzinfo=eat
            )

        return iso_z(
            dt.astimezone(
                timezone.utc
            )
        )

    except Exception:
        return None


def normalize_msisdn(phone):
    """
    Normalize an MSISDN to 251XXXXXXXXX (12 digits).

    Accepts: 2519XXXXXXXX, 09XXXXXXXXX, 9XXXXXXXX, +2519XXXXXXXX,
    or any formatting with spaces/dashes.
    """

    digits = "".join(c for c in phone if c.isdigit())

    if digits.startswith("251") and len(digits) == 12:
        return digits

    digits = digits.lstrip("0")

    if len(digits) == 9:
        return "251" + digits

    return digits


def valid_msisdn(phone):
    """True if the value plausibly is a phone number (9-12 digits)."""
    digits = "".join(c for c in str(phone or "") if c.isdigit())
    return len(digits) in (9, 10, 12)


def valid_account(account):
    """True if the value plausibly is an account number."""
    digits = "".join(c for c in str(account or "") if c.isdigit())
    return len(digits) >= 8


def trace_window(span):
    dt = parse_trace_time(
        span.get("startTime")
    )

    if not dt:
        return "now-7d", "now"

    # Give developers enough context before/after transaction.
    return (
        iso_z(dt - timedelta(minutes=15)),
        iso_z(dt + timedelta(minutes=15))
    )


# ---------------------------------------------------------
# OpenSearch URL helpers
# ---------------------------------------------------------

def rq(value):
    value = str(value)
    value = value.replace("!", "!!")
    value = value.replace("'", "!'")
    return "'" + value + "'"



def ppl_string(value):
    """
    Quote a value as a PPL string literal.
    Single quotes are escaped by doubling them.
    """
    value = str(value)
    return "'" + value.replace("'", "''") + "'"


def traces_url(
    query,
    time_from="now-2h",
    time_to="now"
):
    """
    Build a native OpenSearch Discover -> Traces URL.

    _g = global time range
    _q = trace dataset + native PPL query
    _a = native Traces display state
    """

    global_state = (
        "("
        "filters:!(),"
        "refreshInterval:(pause:!t,value:0),"
        f"time:(from:{rq(time_from)},to:{rq(time_to)})"
        ")"
    )

    # The native Traces app stores the PPL text URI-encoded
    # inside the Rison _q state.
    encoded_query = urllib.parse.quote(
        query,
        safe="*'@"
    )

    # Escape apostrophes for Rison while preserving the
    # percent-encoded PPL query.
    encoded_query = (
        encoded_query
        .replace("!", "!!")
        .replace("'", "!'")
    )

    query_state = (
        "("
        "dataset:("
        f"id:{rq(TRACE_DV)},"
        "timeFieldName:endTime,"
        f"title:{rq(TRACE_INDEX)},"
        "type:INDEX_PATTERN"
        "),"
        "language:PPL,"
        f"query:'{encoded_query}'"
        ")"
    )

    app_state = (
        "("
        "legacy:("
        "columns:!("
        "traceId,"
        "spanId,"
        "status.code,"
        "attributes.http.status_code,"
        "resource.attributes.service.name,"
        "kind,"
        "name,"
        "durationNano,"
        "durationInNanos,"
        "serviceName,"
        "'span.attributes.account',"
        "'span.attributes.account@from',"
        "'span.attributes.account@to'"
        "),"
        "interval:auto,"
        "isDirty:!f,"
        "sort:!()"
        "),"
        "tab:("
        "logs:(),"
        "patterns:(usingRegexPatterns:!f)"
        "),"
        "ui:("
        "activeTabId:logs,"
        "showHistogram:!t"
        ")"
        ")"
    )

    safe = "()!,:$'"

    g = urllib.parse.quote(
        global_state,
        safe=safe
    )

    return (
        f"{DASHBOARDS_BASE}{workspace_prefix}/"
        "app/explore/traces/#"
        f"?_g={g}"
        f"&_q={query_state}"
        f"&_a={app_state}"
    )


def find_trace_ids_for_phone(
    phone,
    time_from="now-2h",
    time_to="now",
    limit=200
):
    """
    Find genuine OTEL trace IDs associated with an MSISDN.

    Primary correlation:
      correlation.msisdn -> traceId

    Legacy structured MSISDN fields remain as fallbacks.
    Only log records containing a real traceId are used.
    """

    if not phone:
        return []

    data = os_search_index(
        LOG_INDEX,
        {
            "size": 0,
            "query": {
                "bool": {
                    "filter": [
                        {
                            "range": {
                                "time": {
                                    "gte": time_from,
                                    "lte": time_to
                                }
                            }
                        },
                        {
                            "bool": {
                                "should": [
                                    {
                                        "term": {
                                            "correlation.msisdn.keyword": phone
                                        }
                                    },
                                    {
                                        "term": {
                                            "correlation.msisdn": phone
                                        }
                                    },
                                    {
                                        "term": {
                                            "msisdn.keyword": phone
                                        }
                                    },
                                    {
                                        "term": {
                                            "requestList.msisdn.keyword": phone
                                        }
                                    },
                                    {
                                        "wildcard": {
                                            "message": {
                                                "value": f"*{phone}*"
                                            }
                                        }
                                    }
                                ],
                                "minimum_should_match": 1
                            }
                        },
                        {
                            "exists": {
                                "field": "traceId"
                            }
                        }
                    ]
                }
            },
            "aggs": {
                "trace_ids": {
                    "terms": {
                        "field": "traceId.keyword",
                        "size": limit
                    }
                }
            }
        }
    )

    buckets = (
        data.get("aggregations", {})
        .get("trace_ids", {})
        .get("buckets", [])
    )

    return [
        str(item["key"])
        for item in buckets
        if item.get("key") and str(item["key"]) != "-"
    ]



def find_phone_log_count(
    phone,
    time_from="now-2h",
    time_to="now"
):
    """
    Count structured log records associated with an MSISDN,
    regardless of whether trace context is available.
    """

    if not phone:
        return 0

    data = os_search_index(
        LOG_INDEX,
        {
            "size": 0,
            "track_total_hits": True,
            "query": {
                "bool": {
                    "filter": [
                        {
                            "range": {
                                "time": {
                                    "gte": time_from,
                                    "lte": time_to
                                }
                            }
                        },
                        {
                            "bool": {
                                "should": [
                                    {
                                        "term": {
                                            "correlation.msisdn.keyword": phone
                                        }
                                    },
                                    {
                                        "term": {
                                            "correlation.msisdn": phone
                                        }
                                    },
                                    {
                                        "term": {
                                            "msisdn.keyword": phone
                                        }
                                    },
                                    {
                                        "term": {
                                            "requestList.msisdn.keyword": phone
                                        }
                                    },
                                    {
                                        "wildcard": {
                                            "message": {
                                                "value": f"*{phone}*"
                                            }
                                        }
                                    }
                                ],
                                "minimum_should_match": 1
                            }
                        }
                    ]
                }
            }
        }
    )

    total = (
        data.get("hits", {})
        .get("total", 0)
    )

    if isinstance(total, dict):
        return int(total.get("value", 0))

    return int(total or 0)




def find_trace_ids_for_account(
    account,
    time_from="now-2h",
    time_to="now",
    limit=200
):
    """
    Find genuine OTEL trace IDs associated with an account.
    """

    if not account:
        return []

    data = os_search_index(
        TRACE_INDEX,
        {
            "size": 0,
            "query": {
                "bool": {
                    "filter": [
                        {
                            "range": {
                                "endTime": {
                                    "gte": time_from,
                                    "lte": time_to
                                }
                            }
                        },
                        {
                            "bool": {
                                "should": [
                                    {
                                        "term": {
                                            "span.attributes.account": account
                                        }
                                    },
                                    {
                                        "term": {
                                            "span.attributes.account@from": account
                                        }
                                    },
                                    {
                                        "term": {
                                            "span.attributes.account@to": account
                                        }
                                    }
                                ],
                                "minimum_should_match": 1
                            }
                        },
                        {
                            "exists": {
                                "field": "traceId"
                            }
                        }
                    ]
                }
            },
            "aggs": {
                "trace_ids": {
                    "terms": {
                        "field": "traceId",
                        "size": limit
                    }
                }
            }
        }
    )

    buckets = (
        data.get("aggregations", {})
        .get("trace_ids", {})
        .get("buckets", [])
    )

    trace_ids = [
        str(item["key"])
        for item in buckets
        if item.get("key") and str(item["key"]) != "-"
    ]

    # Fallback: account numbers in span attributes are masked
    # (************3001), so also correlate via application logs —
    # log records carry the raw number plus a traceId.
    try:
        log_data = os_search_index(
            LOG_INDEX,
            {
                "size": 0,
                "query": {
                    "bool": {
                        "filter": [
                            {
                                "range": {
                                    "time": {
                                        "gte": time_from,
                                        "lte": time_to
                                    }
                                }
                            },
                            {
                                "wildcard": {
                                    "message": {
                                        "value": f"*{account}*"
                                    }
                                }
                            },
                            {
                                "exists": {
                                    "field": "traceId"
                                }
                            }
                        ]
                    }
                },
                "aggs": {
                    "trace_ids": {
                        "terms": {
                            "field": "traceId.keyword",
                            "size": limit
                        }
                    }
                }
            }
        )

        log_buckets = (
            log_data.get("aggregations", {})
            .get("trace_ids", {})
            .get("buckets", [])
        )

        for item in log_buckets:
            key = str(item.get("key") or "")
            if key and key != "-" and key not in trace_ids:
                trace_ids.append(key)
    except Exception:
        pass

    return trace_ids


def find_trace_ids_for_endpoint(
    route,
    service="",
    method="",
    status="",
    time_from="now-2h",
    time_to="now",
    limit=200
):
    """
    Find trace IDs whose server spans match an exact route
    (plus optional service/method/status filters).
    """
    if not route:
        return []

    filters = [
        {"term": {"kind": "SPAN_KIND_SERVER"}},
        {"term": {ROUTE_FIELD: route}},
        {
            "range": {
                "endTime": {
                    "gte": time_from,
                    "lte": time_to
                }
            }
        },
    ]

    if service:
        filters.append({"term": {"serviceName": service}})

    if method:
        filters.append({"term": {METHOD_FIELD: method}})

    if status:
        try:
            filters.append(
                {"term": {STATUS_FIELD: int(status)}}
            )
        except (TypeError, ValueError):
            filters.append({"term": {STATUS_FIELD: status}})

    data = os_search_index(
        TRACE_INDEX,
        {
            "size": 0,
            "track_total_hits": False,
            "query": {"bool": {"filter": filters}},
            "aggs": {
                "trace_ids": {
                    "terms": {
                        "field": "traceId",
                        "size": limit
                    }
                }
            }
        }
    )

    buckets = (
        data.get("aggregations", {})
        .get("trace_ids", {})
        .get("buckets", [])
    )

    return [
        str(item["key"])
        for item in buckets
        if item.get("key") and str(item["key"]) != "-"
    ]


def find_account_log_count(
    account,
    time_from="now-2h",
    time_to="now"
):
    """
    Count log records containing the account identifier.
    """

    if not account:
        return 0

    data = os_search_index(
        LOG_INDEX,
        {
            "size": 0,
            "track_total_hits": True,
            "query": {
                "bool": {
                    "filter": [
                        {
                            "range": {
                                "time": {
                                    "gte": time_from,
                                    "lte": time_to
                                }
                            }
                        },
                        {
                            "wildcard": {
                                "message": {
                                    "value": f"*{account}*"
                                }
                            }
                        }
                    ]
                }
            }
        }
    )

    total = (
        data.get("hits", {})
        .get("total", 0)
    )

    if isinstance(total, dict):
        return int(total.get("value", 0))

    return int(total or 0)


def find_customer_name(phone, time_from="now-7d", time_to="now"):
    """
    Best-effort customer full_name from auth-service logs.
    Only trusts 'customer-state for <phone>' records so
    counterparty names from transfers are never picked up.
    """
    if not phone:
        return ""

    try:
        data = os_search_index(
            LOG_INDEX,
            {
                "size": 5,
                "query": {
                    "bool": {
                        "filter": [
                            {
                                "range": {
                                    "time": {
                                        "gte": time_from,
                                        "lte": time_to
                                    }
                                }
                            },
                            {
                                "wildcard": {
                                    "message": {
                                        "value": f"*{phone}*"
                                    }
                                }
                            },
                            {
                                "wildcard": {
                                    "message": {
                                        "value": "*full_name*"
                                    }
                                }
                            }
                        ]
                    }
                },
                "_source": ["message"]
            }
        )

        needle = f"customer-state for {phone}"
        for h in data.get("hits", {}).get("hits", []):
            m = h.get("_source", {}).get("message") or ""
            if isinstance(m, list):
                m = " ".join(str(x) for x in m)
            if needle not in m:
                continue
            mm = re.search(
                r'full_name["\']?\s*:\s*["\']([^"\']+)', m
            )
            if mm:
                name = mm.group(1).strip()
                if name:
                    return name
    except Exception:
        pass

    return ""



# ---------------------------------------------------------
# Endpoint search
# ---------------------------------------------------------

def find_routes(
    endpoint,
    service="",
    method="",
    status="",
    time_from="now-2h",
    min_duration_ns=0
):
    filters = [
        {
            "term": {
                "kind": "SPAN_KIND_SERVER"
            }
        },
        {
            "range": {
                "endTime": {
                    "gte": time_from,
                    "lte": "now"
                }
            }
        }
    ]

    if endpoint:
        filters.append({
            "wildcard": {
                ROUTE_FIELD: {
                    "value": f"*{endpoint}*",
                    "case_insensitive": True
                }
            }
        })

    if service:
        filters.append({
            "term": {
                "serviceName": service
            }
        })

    if method:
        filters.append({
            "term": {
                METHOD_FIELD: method
            }
        })

    if status:
        try:
            v = int(status)
        except ValueError:
            v = status

        filters.append({
            "term": {
                STATUS_FIELD: v
            }
        })

    if min_duration_ns:
        filters.append({
            "range": {
                DURATION_FIELD: {
                    "gte": int(min_duration_ns)
                }
            }
        })

    data = os_search({
        "size": 0,
        "query": {
            "bool": {
                "filter": filters
            }
        },
        "aggs": {
            "routes": {
                "terms": {
                    "field": ROUTE_FIELD,
                    "size": 500,
                    "order": {
                        "_count": "desc"
                    }
                }
            }
        }
    })

    return (
        data.get("aggregations", {})
        .get("routes", {})
        .get("buckets", [])
    )


def find_log_services(
    prefix="",
    time_from="now-7d"
):
    filters = [
        {
            "range": {
                "time": {
                    "gte": time_from,
                    "lte": "now"
                }
            }
        },
        {
            "exists": {
                "field": "serviceName"
            }
        }
    ]

    if prefix:
        filters.append({
            "wildcard": {
                "serviceName.keyword": {
                    "value": f"*{prefix}*",
                    "case_insensitive": True
                }
            }
        })

    data = os_search_index(
        LOG_INDEX,
        {
            "size": 0,
            "query": {
                "bool": {
                    "filter": filters
                }
            },
            "aggs": {
                "services": {
                    "terms": {
                        "field": "serviceName.keyword",
                        "size": 200,
                        "order": {
                            "_count": "desc"
                        }
                    }
                }
            }
        }
    )

    return [
        row
        for row in (
            data.get("aggregations", {})
            .get("services", {})
            .get("buckets", [])
        )
        if row.get("key")
        and str(row.get("key")).strip() != "-"
    ]


def find_http_statuses(
    time_from="now-7d"
):
    filters = [
        {
            "term": {
                "kind": "SPAN_KIND_SERVER"
            }
        },
        {
            "range": {
                "endTime": {
                    "gte": time_from,
                    "lte": "now"
                }
            }
        },
        {
            "exists": {
                "field": STATUS_FIELD
            }
        }
    ]

    data = os_search({
        "size": 0,
        "query": {
            "bool": {
                "filter": filters
            }
        },
        "aggs": {
            "statuses": {
                "terms": {
                    "field": STATUS_FIELD,
                    "size": 50,
                    "order": {
                        "_key": "asc"
                    }
                }
            }
        }
    })

    return (
        data.get("aggregations", {})
        .get("statuses", {})
        .get("buckets", [])
    )


def find_services(
    prefix="",
    time_from="now-2h"
):
    filters = [
        {
            "term": {
                "kind": "SPAN_KIND_SERVER"
            }
        },
        {
            "range": {
                "endTime": {
                    "gte": time_from,
                    "lte": "now"
                }
            }
        }
    ]

    if prefix:
        filters.append({
            "wildcard": {
                "serviceName": {
                    "value": f"*{prefix}*",
                    "case_insensitive": True
                }
            }
        })

    data = os_search({
        "size": 0,
        "query": {
            "bool": {
                "filter": filters
            }
        },
        "aggs": {
            "services": {
                "terms": {
                    "field": "serviceName",
                    "size": 200,
                    "order": {
                        "_count": "desc"
                    }
                }
            }
        }
    })

    return (
        data.get("aggregations", {})
        .get("services", {})
        .get("buckets", [])
    )


def endpoint_filters(
    route="",
    service="",
    method="",
    status="",
    min_duration_ns=0,
    account="",
    trace_ids=None
):
    """
    Build native PPL for Discover -> Traces.

    Log level is intentionally not included because it belongs
    to the centralized log dataset, not the trace dataset.
    """

    lines = [
        f"source = {TRACE_INDEX}"
    ]

    if route:
        lines.append(
            f"| where `{ROUTE_FIELD}` = {ppl_string(route)}"
        )

    if service:
        lines.append(
            f"| where serviceName = {ppl_string(service)}"
        )

    if method:
        lines.append(
            f"| where `{METHOD_FIELD}` = {ppl_string(method)}"
        )

    if status:
        try:
            status_value = str(int(status))
        except (TypeError, ValueError):
            status_value = ppl_string(status)

        lines.append(
            f"| where `{STATUS_FIELD}` = {status_value}"
        )

    if min_duration_ns:
        lines.append(
            f"| where {DURATION_FIELD} >= {int(min_duration_ns)}"
        )

    if account and not trace_ids:
        value = ppl_string(account)
        lines.append(
            "| where ("
            f"`span.attributes.account` = {value} "
            f"OR `span.attributes.account@from` = {value} "
            f"OR `span.attributes.account@to` = {value}"
            ")"
        )

    if trace_ids:
        expressions = [
            f"traceId = {ppl_string(trace_id)}"
            for trace_id in trace_ids
        ]
        lines.append(
            "| where (" + " OR ".join(expressions) + ")"
        )

    return "\n".join(lines)


def trace_filters(trace_id):
    """Build native PPL for one complete trace."""

    return "\n".join([
        f"source = {TRACE_INDEX}",
        f"| where traceId = {ppl_string(trace_id)}"
    ])


def log_query(
    service="",
    level="",
    trace_id="",
    message="",
    phone="",
    account=""
):
    """
    Build native PPL for Discover -> Logs.
    """

    lines = [
        f"source = {LOG_EXPLORE_SOURCE}"
    ]

    if service:
        lines.append(
            f"| where serviceName = {ppl_string(service)}"
        )

    if level:
        lines.append(
            f"| where level = {ppl_string(level)}"
        )

    if trace_id:
        lines.append(
            f"| where traceId = {ppl_string(trace_id)}"
        )

    if phone:
        message_value = str(phone).replace("'", "''")
        lines.append(
            f"| where LIKE(message, '%{message_value}%')"
        )

    if account:
        value = str(account).replace("'", "''")
        lines.append(
            f"| where LIKE(message, '%{value}%')"
        )

    if message:
        value = str(message).replace("'", "''")
        lines.append(
            f"| where LIKE(message, '%{value}%')"
        )

    return "\n".join(lines)


def logs_url(
    query,
    time_from="now-2h",
    time_to="now"
):
    """
    Build the native OpenSearch Discover -> Logs URL.
    """

    global_state = (
        "("
        "filters:!(),"
        "refreshInterval:(pause:!t,value:0),"
        f"time:(from:{rq(time_from)},to:{rq(time_to)})"
        ")"
    )

    encoded_query = urllib.parse.quote(
        query,
        safe="*'@"
    )

    encoded_query = (
        encoded_query
        .replace("!", "!!")
        .replace("'", "!'")
    )

    query_state = (
        "("
        "dataset:("
        f"id:{rq(LOG_DV)},"
        "timeFieldName:time,"
        f"title:{rq(LOG_EXPLORE_SOURCE)},"
        "type:INDEX_PATTERN"
        "),"
        "language:PPL,"
        f"query:'{encoded_query}'"
        ")"
    )

    app_state = (
        "("
        "legacy:("
        "columns:!("
        "serviceName,"
        "level,"
        "message,"
        "traceId,"
        "kubernetes.pod_name,"
        "kubernetes.namespace_name"
        "),"
        "interval:auto,"
        "isDirty:!f,"
        "sort:!()"
        "),"
        "tab:("
        "logs:(),"
        "patterns:(usingRegexPatterns:!f)"
        "),"
        "ui:("
        "activeTabId:logs,"
        "showHistogram:!t"
        ")"
        ")"
    )

    safe = "()!,:$'"

    g = urllib.parse.quote(
        global_state,
        safe=safe
    )

    return (
        f"{DASHBOARDS_BASE}{workspace_prefix}/"
        "app/explore/logs/#/"
        f"?_g={g}"
        f"&_q={query_state}"
        f"&_a={app_state}"
    )


# ---------------------------------------------------------
# Trace waterfall
# ---------------------------------------------------------

TRACE_SPAN_LIMIT = 500

SERVICE_PALETTE = [
    "#1f5f9f", "#0e7c86", "#6a4c93", "#b3541e", "#2e7d32",
    "#8e24aa", "#c2185b", "#00838f", "#5d4037", "#3949ab",
    "#00796b", "#ef6c00", "#455a64", "#ad1457", "#33691e",
]


def parse_span_time(value):
    """Parse an OTel ISO-8601 timestamp (nanoseconds) -> epoch ms."""
    if not value:
        return None

    v = str(value).strip()

    if v.endswith("Z"):
        v = v[:-1] + "+00:00"

    # Python fromisoformat accepts max 6 fractional digits.
    m = re.match(r"^(.*\.\d{6})\d*(.*)$", v)
    if m:
        v = m.group(1) + m.group(2)

    try:
        dt = datetime.fromisoformat(v)
    except ValueError:
        return None

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    return dt.timestamp() * 1000.0


def get_trace_spans(trace_id):
    """Fetch every span belonging to a trace. Returns (spans, total)."""
    body = {
        "size": TRACE_SPAN_LIMIT,
        "track_total_hits": True,
        "sort": [
            {"startTime": {"order": "asc", "unmapped_type": "date"}}
        ],
        "query": {"term": {"traceId": trace_id}},
    }

    data = os_search_index(TRACE_INDEX, body)

    hits = data.get("hits", {})
    total = hits.get("total", {})

    if isinstance(total, dict):
        total_value = int(total.get("value", 0))
    else:
        total_value = int(total or 0)

    spans = [
        h.get("_source", {})
        for h in hits.get("hits", [])
    ]

    return spans, total_value


def find_transactions(trace_ids, time_from="now-2h", time_to="now"):
    """
    Summarize each matching trace: first/last span info,
    span count, error count, ordered by most recent.
    Returns list of dicts.
    """
    if not trace_ids:
        return []

    body = {
        "size": 0,
        "query": {
            "bool": {
                "filter": [
                    {"terms": {"traceId": trace_ids}},
                    {
                        "range": {
                            "startTime": {
                                "gte": time_from,
                                "lte": time_to,
                                "format": "strict_date_optional_time||epoch_millis",
                            }
                        }
                    },
                ]
            }
        },
        "aggs": {
            "traces": {
                "terms": {
                    "field": "traceId",
                    "size": 50,
                    "order": {"last_end": "desc"},
                },
                "aggs": {
                    "last_end": {"max": {"field": "endTime"}},
                    "first_span": {
                        "top_hits": {
                            "size": 1,
                            "sort": [{"startTime": {"order": "asc"}}],
                            "_source": [
                                "serviceName", "name", "startTime",
                            ],
                        }
                    },
                    "error_spans": {
                        "filter": {"term": {"status.code": 2}}
                    },
                },
            }
        },
    }

    data = os_search_index(TRACE_INDEX, body)

    out = []
    buckets = (
        data.get("aggregations", {})
        .get("traces", {})
        .get("buckets", [])
    )

    for b in buckets:
        first_hits = (
            b.get("first_span", {})
            .get("hits", {})
            .get("hits", [])
        )
        src = first_hits[0].get("_source", {}) if first_hits else {}

        out.append({
            "traceId": b.get("key"),
            "spans": int(b.get("doc_count", 0)),
            "errors": int(
                b.get("error_spans", {}).get("doc_count", 0)
            ),
            "service": str(src.get("serviceName") or ""),
            "name": str(src.get("name") or ""),
            "start": str(src.get("startTime") or ""),
            "last_end": b.get("last_end", {}).get("value"),
        })

    return out


def transactions_page(title_text, txns, journey_url=""):
    """Readable list of matching transactions, each linking to its waterfall."""
    def esc(v):
        return html.escape(str(v), quote=True)

    rows = []
    for t in txns:
        tid = str(t.get("traceId") or "")
        err = int(t.get("errors") or 0)
        err_badge = (
            f'<span class="terr">{err} err</span>' if err else ""
        )
        start_txt = fmt_log_time(t.get("start")) or "—"
        svc = str(t.get("service") or "")[:24]
        name = str(t.get("name") or "")[:42]
        rows.append(f"""
<a class="txrow" href="/trace/{esc(tid)}"
  data-time="{esc(start_txt)}"
  data-service="{esc(svc)}"
  data-name="{esc(name)}"
  data-spans="{int(t.get('spans') or 0)}"
  data-errors="{err}"
  data-trace="{esc(tid)}">
  <span class="ttime">{esc(start_txt)}</span>
  <span class="tsvc">{esc(svc)}</span>
  <span class="tname">{esc(name)}</span>
  <span class="tcount">{int(t.get('spans') or 0)} spans</span>
  {err_badge}
  <span class="tgo">Open →</span>
</a>""")

    body_rows = "".join(rows) if rows else (
        '<div class="empty">No transactions matched.</div>'
    )

    journey_link = ""
    if journey_url:
        journey_link = (
            '<div style="margin-bottom:14px">'
            '<a class="jopen" style="background:#1f5f9f;color:#fff;'
            'padding:8px 14px;border-radius:6px;text-decoration:none" '
            f'href="{esc(journey_url)}">'
            'Customer journey — see everything this customer did →</a>'
            '</div>'
        )

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Matching transactions</title>
<style>
  body {{ margin:0; background:#f3f5f7; color:#202a35;
    font-family:"Segoe UI",Arial,sans-serif; font-size:14px; }}
  .wrap {{ max-width:1100px; margin:0 auto; padding:24px; }}
  h1 {{ font-size:20px; margin:0 0 4px; }}
  .sub {{ color:#687584; font-size:13px; margin-bottom:16px; }}
  .txrow {{ display:grid; grid-template-columns:110px 170px minmax(0,1fr) 80px 70px 70px;
    gap:10px; align-items:center; background:#fff;
    border:1px solid #d7dde4; border-radius:8px; padding:10px 14px;
    margin-bottom:6px; text-decoration:none; color:inherit; }}
  .txrow:hover {{ background:#eef4fb; border-color:#1f5f9f; }}
  .ttime {{ font-family:Consolas,monospace; font-size:12px; color:#687584; }}
  .tsvc {{ font-size:12px; color:#1f5f9f; font-weight:600;
    overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
  .tname {{ font-size:12.5px; overflow:hidden; text-overflow:ellipsis;
    white-space:nowrap; }}
  .tcount {{ font-size:12px; color:#687584; }}
  .terr {{ background:#d64545; color:#fff; font-size:11px;
    font-weight:700; padding:2px 8px; border-radius:10px; }}
  .tgo {{ color:#1f5f9f; font-weight:600; font-size:13px; text-align:right; }}
  .empty {{ color:#687584; padding:20px; background:#fff;
    border:1px dashed #d7dde4; border-radius:8px; }}
  .txexport {{ margin-bottom:10px; }}
  .txexport button {{ background:none; border:0; color:#1f5f9f;
    font-size:12px; cursor:pointer; padding:2px 0;
    text-decoration:underline; }}
  .txexport button:hover {{ color:#174a7d; }}
  .txexportmsg {{ font-size:11.5px; color:#687584; margin-left:8px; }}
  .txnav {{ font-size:12.5px; margin-bottom:12px; }}
  .txnav a {{ color:#1f5f9f; font-weight:600; text-decoration:none;
    margin-right:14px; }}
</style></head><body><div class="wrap">
<h1>Matching transactions</h1>
<div class="sub">{esc(title_text)} — click a row to open its visual trace.</div>
<div class="txnav">
  <a href="/">&larr; Search</a>
  <a href="/journey">Customer journey</a>
  <a href="/help">Help</a>
</div>
{journey_link}
<div class="txexport">
  <button id="txexportBtn" onclick="exportTxns()">&#8681; Export CSV</button>
  <span id="txexportMsg" class="txexportmsg"></span>
</div>
{body_rows}
</div>
<script>
function exportTxns() {{
  var rows = document.querySelectorAll('.txrow');
  if (!rows.length) {{
    document.getElementById('txexportMsg').textContent =
      'Nothing to export.';
    return;
  }}
  var out = [['time','service','operation','spans','errors',
              'traceId']];
  rows.forEach(function(r) {{
    out.push([r.dataset.time || '', r.dataset.service || '',
              r.dataset.name || '', r.dataset.spans || '',
              r.dataset.errors || '', r.dataset.trace || '']);
  }});
  var csv = out.map(function(r) {{
    return r.map(function(v) {{
      v = String(v);
      return /[",\\n]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v;
    }}).join(',');
  }}).join('\\n');
  var blob = new Blob(['\\ufeff' + csv], {{type:'text/csv'}});
  var a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'transactions.csv';
  a.click();
  URL.revokeObjectURL(a.href);
  document.getElementById('txexportMsg').textContent =
    rows.length + ' transactions exported.';
}}
</script>
<div style="text-align:center;margin:26px 0 10px;font-size:12px"><a href="/history" style="color:var(--muted,#687584);text-decoration:none">Recent searches</a></div>
</body></html>"""


def get_spans_for_traces(trace_ids, time_from, time_to,
                         size=4000):
    """
    Fetch spans for many traces in one query.
    Returns {traceId: [span, ...]} sorted by startTime.
    """
    if not trace_ids:
        return {}

    body = {
        "size": size,
        "track_total_hits": False,
        "sort": [
            {"startTime": {"order": "asc",
                           "unmapped_type": "date"}}
        ],
        "query": {
            "bool": {
                "filter": [
                    {"terms": {"traceId": trace_ids}},
                    {
                        "range": {
                            "startTime": {
                                "gte": time_from,
                                "lte": time_to,
                                "format":
                                    "strict_date_optional_time"
                                    "||epoch_millis",
                            }
                        }
                    },
                ]
            }
        },
        "_source": [
            "traceId", "spanId", "parentSpanId", "serviceName",
            "name", "kind", "status.code", "status.message",
            "startTime", "endTime", "durationInNanos",
            "span.attributes.amount",
            "span.attributes.tx@channel",
            "span.attributes.account",
            "span.attributes.account@from",
            "span.attributes.account@to",
            "span.attributes.account@operation",
            "span.attributes.http@response@status_code",
            "events.name",
            "events.attributes.exception@message",
            "events.attributes.exception@type",
        ],
    }

    data = os_search_index(TRACE_INDEX, body)

    grouped = {}
    for h in data.get("hits", {}).get("hits", []):
        s = h.get("_source", {})
        tid = str(s.get("traceId") or "")
        if not tid:
            continue
        st = parse_span_time(s.get("startTime"))
        en = parse_span_time(s.get("endTime"))
        s["_start_ms"] = st
        s["_end_ms"] = en
        grouped.setdefault(tid, []).append(s)

    return grouped


# ---------------------------------------------------------
# Business-language mapping for the customer journey
# ---------------------------------------------------------

BUSINESS_RULES = [
    (r"account[-_ /]?phone|phone.*check|phone-check", "Phone/account verified"),
    (r"signature", "Signature verified"),
    (r"\botp\b|\bnid\b|nid verification", "OTP / NID verification"),
    (r"login|/api/auth/login|authenticate|authorize|security filter|bearertoken|token.*refresh|refresh.*token", "Login / security check"),
    (r"balance[-_ ]?inquiry|wallet/balance|wallet-balance|balance/cache", "Balance check"),
    (r"mini[-_ ]?statement|ministatement", "Mini statement"),
    (r"wallet[-_ /]?history", "Wallet history"),
    (r"account[-_ ]?list", "Account list"),
    (r"charge.*calculat|calculat.*charge", "Charge calculation"),
    (r"taf\.decision|risk.*decision|fraud", "Risk / fraud decision"),
    (r"internal[-_ /]?transfer|/transfers/", "Internal transfer"),
    (r"transfer\.request|transfer request", "Transfer initiated"),
    (r"^transferhub$", "Transfer processing"),
    (r"tx\.exec|execute.*transfer|transfer.*exec|transferhub\.svc", "Transfer executed"),
    (r"scheduled.*transfer|scheduled-transfer|ips-wired", "Scheduled / batch transfer"),
    (r"pending.*transaction|checkpending|pending_transactions", "Pending transaction check"),
    (r"inquiry", "Account inquiry"),
    (r"notification|sms|outbox", "SMS / notification"),
    (r"metadata", "App metadata"),
    (r"ads|advertisement", "Ads / promotions"),
    (r"reconcil", "Reconciliation"),
    (r"topup|top-up|airtime|data.*bundle", "Airtime / data top-up"),
    (r"donation", "Donation"),
    (r"bill.*pay|thirdparty|third-party|unicash|mpesa|flygate|guzogo|telecom", "Third-party payment"),
    (r"^ussd$|/api/ussd|ussd session|ussd-", "USSD session"),
]

_NOISE_NAME_RE = re.compile(
    r"^(select|insert|update|delete|exists|set|pexists?|get|post|put|"
    r"patch|head|options|client|hello|cluster|info|subscribe|publish)\b",
    re.I,
)


def is_noise_span(name):
    """True for DB/internal plumbing spans hidden from business view."""
    n = str(name or "").strip()
    nl = n.lower()
    if not nl:
        return True
    if nl in {
        "get", "post", "put", "delete", "patch", "head", "options",
        "exists", "set", "client", "hello", "cluster", "info",
    }:
        return True
    if _NOISE_NAME_RE.match(nl) and (
        " " not in nl or re.match(
            r"^(select|insert|update|delete|exists)\s", nl
        )
    ):
        # bare verbs, or SQL statements (SELECT x.y ...)
        if re.match(r"^(select|insert|update|delete|exists)\s", nl):
            return True
        core = re.sub(
            r"^(get|post|put|delete|patch|head|options)\s+", "", nl
        ).strip()
        if not core:
            return True
    if re.search(
        r"repository\.|outboxrelay|flagrefresher|healthcheck|"
        r"heartbeat|health\.|flyway|pg_namespace|pg_roles",
        nl,
    ):
        return True
    return False


def humanize_business_step(service, name):
    """Map a raw span name to a plain-English business step."""
    n = str(name or "")
    nl = n.lower()
    svc = str(service or "").lower()

    for rx, label in BUSINESS_RULES:
        if re.search(rx, nl):
            return label

    if svc.startswith("ussd"):
        return "USSD session"

    if nl in (
        "get", "post", "put", "delete", "patch",
        "head", "options"
    ):
        return "API request"

    core = re.sub(
        r"^(get|post|put|delete|patch|head|options)\s+", "", nl
    )
    core = re.sub(r"^task\s+", "", core)
    core = re.sub(r"[-_.]+", " ", core)
    core = re.sub(r"\s+", " ", core).strip()

    if not core:
        return str(name or "Step")

    return core[:1].upper() + core[1:]


def trace_business_info(spans):
    """
    Derive business summary for one trace:
    action label + channel/amount/accounts/operation details.
    """
    info = {
        "action": "Transaction",
        "channel": "", "amount": "", "frm": "",
        "to": "", "op": "",
    }

    for s in spans:
        def attr(k):
            return str(
                s.get("span.attributes." + k) or ""
            ).strip()

        if not info["channel"]:
            info["channel"] = attr("tx@channel")
        if not info["amount"]:
            info["amount"] = attr("amount")
        if not info["frm"]:
            info["frm"] = attr("account@from") or attr("account")
        if not info["to"]:
            info["to"] = attr("account@to")
        if not info["op"]:
            info["op"] = attr("account@operation")

    for s, _d in trace_tree_rows(spans):
        nm = str(s.get("name") or "")
        if is_noise_span(nm):
            continue
        info["action"] = humanize_business_step(
            s.get("serviceName"), nm
        )
        break

    details = []
    if info["channel"]:
        details.append(info["channel"])
    if info["amount"]:
        details.append("ETB " + info["amount"])
    if info["frm"] and info["to"]:
        details.append(info["frm"] + " → " + info["to"])
    elif info["frm"]:
        details.append(info["frm"])
    if info["op"]:
        details.append(info["op"])

    info["details"] = details
    return info


def journey_steps(spans, max_rows=20):
    """
    Compact 'what happened' step list for one trace:
    business-labelled, noise spans hidden, capped.
    """
    if not spans:
        return [], 0

    rows = trace_tree_rows(spans)

    steps = []
    total = 0
    for s, depth in rows:
        nm = str(s.get("name") or "")
        if is_noise_span(nm):
            continue
        total += 1
        if depth > 2 or len(steps) >= max_rows:
            continue
        dur = s.get("durationInNanos")
        try:
            dur_txt = fmt_duration_ns(int(dur)) if dur else ""
        except (TypeError, ValueError):
            dur_txt = ""
        if not dur_txt and s.get("_start_ms") is not None \
                and s.get("_end_ms") is not None:
            ms = s["_end_ms"] - s["_start_ms"]
            if ms > 0:
                dur_txt = f"{ms:.0f} ms" if ms >= 1 else f"{ms*1000:.0f} µs"
        svc = str(s.get("serviceName") or "?")
        if steps and steps[-1]["service"] == svc \
                and steps[-1]["name"] == nm:
            continue
        steps.append({
            "depth": depth,
            "service": svc,
            "name": nm,
            "biz": humanize_business_step(svc, nm),
            "time": fmt_log_time(s.get("_start_ms")),
            "dur": dur_txt,
            "error": int(s.get("status.code") or 0) == 2,
        })

    return steps, total


def journey_failure_reasons(spans, max_reasons=2):
    """
    Plain-English 'why it failed' for a trace, built silently from
    exception events on error spans. Returns list of
    (business_step, message) tuples, deduped, most relevant first.
    """
    reasons = []
    seen = set()

    # Route labels from sibling spans ("POST bank-statement-request")
    # so bare client spans ("POST") can show the real endpoint.
    route_labels = {}
    for s in spans or []:
        nm = str(s.get("name") or "")
        m = re.match(
            r"(?i)^(get|post|put|delete|patch|head|options)\s+(.+)$",
            nm.strip(),
        )
        if m:
            route_labels.setdefault(
                m.group(1).lower(),
                humanize_business_step(
                    s.get("serviceName"), nm
                ),
            )

    for s in spans or []:
        try:
            if int(s.get("status.code") or 0) != 2:
                continue
        except (TypeError, ValueError):
            continue

        msg = ""
        for ev in s.get("events") or []:
            if str(ev.get("name") or "") != "exception":
                continue
            attrs = ev.get("attributes") or {}
            msg = str(
                attrs.get("exception@message") or ""
            ).strip()
            if msg:
                break

        if not msg:
            msg = str(s.get("status.message") or "").strip()

        # HTTP client spans often carry only a status code
        if not msg:
            code = s.get("span.attributes.http@response@status_code")
            try:
                code = int(code)
            except (TypeError, ValueError):
                code = 0
            http_meaning = {
                400: "bad request",
                401: "unauthorized",
                403: "forbidden",
                404: "not found",
                408: "request timed out",
                409: "conflict",
                422: "validation failed",
                429: "too many requests",
                500: "internal server error",
                502: "bad gateway",
                503: "service unavailable",
                504: "gateway timed out",
            }.get(code, "")
            if http_meaning:
                msg = f"backend returned HTTP {code} ({http_meaning})"
            elif code:
                msg = f"backend returned HTTP {code}"

        if not msg:
            continue

        # Strip "com.foo.SomeException: " prefix when present
        if ":" in msg:
            head, _, tail = msg.partition(":")
            if tail.strip() and (
                "Exception" in head or "Error" in head
                or "." in head
            ):
                msg = tail.strip()

        # Truncate very long messages
        if len(msg) > 160:
            msg = msg[:157].rstrip() + "..."

        svc = str(s.get("serviceName") or "?")
        nm = str(s.get("name") or "")
        nl = nm.strip().lower()
        if nl in route_labels:
            biz = route_labels[nl]
        else:
            biz = humanize_business_step(svc, nm)
        key = (biz, msg)
        if key in seen:
            continue
        seen.add(key)
        reasons.append((biz, msg))
        if len(reasons) >= max_reasons:
            break

    return reasons


def simple_page(title, subtitle, content):
    """Shared shell for the Recent / Errors / Failed logs pages."""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  body {{ margin:0; background:#f3f5f7; color:#202a35;
    font-family:"Segoe UI",Arial,sans-serif; font-size:14px; }}
  .topbar {{ background:#fff; border-bottom:1px solid #d7dde4;
    padding:10px 24px; display:flex; align-items:center;
    gap:14px; }}
  .topbar .brand {{ font-size:12px; font-weight:700; color:#687584;
    letter-spacing:.6px; }}
  .topbar a {{ color:#1f5f9f; font-weight:600; font-size:13px;
    text-decoration:none; }}
  .wrap {{ max-width:1100px; margin:0 auto; padding:24px; }}
  h1 {{ font-size:20px; margin:0 0 4px; }}
  .sub {{ color:#687584; font-size:13px; margin-bottom:18px; }}
  .panel {{ background:#fff; border:1px solid #d7dde4;
    border-radius:10px; padding:18px 20px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th {{ text-align:left; font-size:11.5px; color:#687584;
    text-transform:uppercase; letter-spacing:.4px;
    border-bottom:2px solid #eef1f4; padding:6px 8px; }}
  td {{ border-bottom:1px solid #eef1f4; padding:8px;
    vertical-align:top; }}
  tr:hover td {{ background:#f8fafc; }}
  .mono {{ font-family:Consolas,monospace; font-size:11.5px; }}
  .dim {{ color:#687584; font-size:12px; }}
  .errsvc {{ color:#a12222; font-weight:600; }}
  .msg {{ max-width:520px; word-break:break-word; }}
  .empty {{ color:#687584; padding:26px; text-align:center; }}
  .filters {{ display:flex; gap:10px; align-items:end;
    flex-wrap:wrap; margin-bottom:14px; }}
  .filters label {{ font-size:12px; font-weight:600; color:#33414f;
    display:block; margin-bottom:3px; }}
  .filters select, .filters input {{ padding:7px 10px;
    font-size:13px; border:1px solid #c6cfd8; border-radius:6px; }}
  .btn {{ padding:8px 16px; font-size:13px; font-weight:600;
    color:#fff; background:#1f5f9f; border:0; border-radius:6px;
    cursor:pointer; }}
  .btn.ghost {{ background:#fff; color:#1f5f9f;
    border:1px solid #c6cfd8; }}
  a.tlink {{ color:#1f5f9f; font-weight:600; text-decoration:none; }}
</style></head><body>
<div class="topbar">
  <span class="brand">ACME BANK &middot; PRODUCTION &middot; OBSERVABILITY</span>
  <a href="/">&larr; Search</a>
  <a href="/help">Help</a>
</div>
<div class="wrap">
<h1>{html.escape(title)}</h1>
<div class="sub">{html.escape(subtitle)}</div>
{content}
</div>
<div style="text-align:center;margin:26px 0 10px;font-size:12px"><a href="/history" style="color:#687584;text-decoration:none">Recent searches</a></div>
</body></html>"""


def recent_page(items, cleared=False):
    """Last searches — stored in the acme_recent browser cookie."""
    if cleared:
        note = ('<div class="panel"><div class="empty">'
                'History cleared.</div></div>')
    elif not items:
        note = ('<div class="panel"><div class="empty">'
                'No recent searches yet. Run a search or open a '
                'customer journey — the last 8 are remembered in '
                'this browser.</div></div>')
    else:
        rows = []
        for it in items:
            if not isinstance(it, dict):
                continue
            label = html.escape(str(it.get("label") or ""))
            url = html.escape(str(it.get("url") or ""), quote=True)
            try:
                ts = datetime.fromtimestamp(
                    int(it.get("ts") or 0)
                ).strftime("%Y-%m-%d %H:%M")
            except (TypeError, ValueError, OSError):
                ts = ""
            rows.append(
                f'<tr><td class="dim mono">{ts}</td>'
                f'<td>{label}</td>'
                f'<td><a class="tlink" href="{url}">Open &rarr;</a></td>'
                '</tr>'
            )
        note = (
            '<div class="panel"><table><tr>'
            '<th>When</th><th>Search</th><th></th></tr>'
            + "".join(rows) + "</table></div>"
        )

    return simple_page(
        "Recent searches",
        "Last searches and journeys from this browser "
        "(stored in a cookie, kept 30 days).",
        note
        + '<p style="margin-top:14px"><a class="tlink" '
        'href="/history?clear=1">Clear history</a></p>',
    )


def errors_page():
    """Recent failed traces (error spans) — last 24 hours."""
    data = os_search_index(
        TRACE_INDEX,
        {
            "size": 0,
            "query": {
                "bool": {
                    "filter": [
                        {
                            "range": {
                                "startTime": {
                                    "gte": "now-24h",
                                    "lte": "now",
                                    "format":
                                        "strict_date_optional_time"
                                        "||epoch_millis",
                                }
                            }
                        },
                        {"term": {"status.code": 2}},
                    ]
                }
            },
            "aggs": {
                "traces": {
                    "terms": {
                        "field": "traceId",
                        "size": 60,
                        "order": {"last_start": "desc"},
                    },
                    "aggs": {
                        "last_start": {
                            "max": {"field": "startTime"}
                        },
                        "error_count": {
                            "filter": {"term": {"status.code": 2}}
                        },
                        "top": {
                            "top_hits": {
                                "size": 1,
                                "sort": [
                                    {"startTime": "desc"}
                                ],
                                "_source": [
                                    "serviceName", "name",
                                    "startTime",
                                    STATUS_FIELD,
                                ],
                            }
                        },
                    },
                }
            },
        },
    )

    buckets = (
        data.get("aggregations", {})
        .get("traces", {})
        .get("buckets", [])
    )

    if not buckets:
        body = ('<div class="panel"><div class="empty">'
                'No error spans in the last 24 hours.</div></div>')
    else:
        rows = []
        for b in buckets:
            tid = str(b.get("key") or "")
            if not tid or tid == "-":
                continue
            top = (
                b.get("top", {})
                .get("hits", {})
                .get("hits", [])
            )
            src = top[0].get("_source", {}) if top else {}
            svc = html.escape(str(src.get("serviceName") or "?"))
            nm = html.escape(str(src.get("name") or "?"))
            http_code = src.get(STATUS_FIELD)
            code_txt = (
                f' <span class="dim">HTTP {html.escape(str(http_code))}</span>'
                if http_code else ""
            )
            errs = int(
                b.get("error_count", {})
                .get("doc_count", 0)
            )
            when = fmt_log_time(src.get("startTime"))
            rows.append(
                f'<tr><td class="dim mono">{html.escape(when or "")}</td>'
                f'<td class="errsvc">{svc} &rsaquo; {nm}{code_txt}</td>'
                f'<td class="dim">{errs} error span(s)</td>'
                f'<td class="mono">{html.escape(tid[:16])}&hellip;</td>'
                f'<td><a class="tlink" href="/trace/{html.escape(tid)}">'
                'Trace &rarr;</a></td></tr>'
            )
        body = (
            '<div class="panel"><table><tr>'
            '<th>Last seen</th><th>Failing step</th>'
            '<th></th><th>traceId</th><th></th></tr>'
            + "".join(rows) + "</table></div>"
        )

    return simple_page(
        "Recent errors",
        "Traces containing error spans, last 24 hours — "
        "most recent first. Open a trace for the waterfall "
        "and verdict.",
        body,
    )


def failed_logs_page(service="", level="ERROR"):
    """Recent ERROR/WARN application logs — last 24 hours."""
    level = level if level in ("ERROR", "WARN") else "ERROR"

    filters = [
        {
            "range": {
                "time": {"gte": "now-24h", "lte": "now"}
            }
        },
        {"term": {"level.keyword": level}},
    ]
    if service:
        filters.append(
            {"term": {"serviceName.keyword": service}}
        )

    try:
        services = find_log_services("", "now-24h")
    except Exception:
        services = []

    data = os_search_index(
        LOG_INDEX,
        {
            "size": 100,
            "sort": [{"time": {"order": "desc"}}],
            "query": {"bool": {"filter": filters}},
            "_source": [
                "time", "serviceName", "level",
                "message", "traceId",
            ],
        },
    )

    hits = data.get("hits", {}).get("hits", [])

    svc_opts = ['<option value="">All services</option>']
    for row in services:
        key = str(row.get("key") or "")
        if not key:
            continue
        sel = " selected" if key == service else ""
        svc_opts.append(
            f'<option value="{html.escape(key, quote=True)}"{sel}>'
            f"{html.escape(key)} "
            f"({format(int(row.get('doc_count', 0)), ',')})"
            "</option>"
        )

    lvl_opts = "".join(
        f'<option value="{lv}"'
        + (" selected" if lv == level else "")
        + f">{lv}</option>"
        for lv in ("ERROR", "WARN")
    )

    filters_html = (
        '<form class="filters" method="GET" action="/failed-logs">'
        '<div><label>Service</label><select name="service">'
        + "".join(svc_opts)
        + '</select></div>'
        '<div><label>Level</label><select name="level">'
        + lvl_opts
        + "</select></div>"
        '<button class="btn" type="submit">Apply</button>'
        "</form>"
    )

    if not hits:
        rows_html = (
            '<div class="panel"><div class="empty">'
            "No matching log records in the last 24 hours."
            "</div></div>"
        )
    else:
        rows = []
        for h in hits:
            src = h.get("_source", {})
            msg = src.get("message")
            if isinstance(msg, list):
                msg = " ".join(str(m) for m in msg)
            msg = re.sub(r"\x1b\[[0-9;]*m", "", str(msg or ""))
            msg = re.sub(r"\s+", " ", msg).strip()
            if len(msg) > 240:
                msg = msg[:237].rstrip() + "..."
            svc = html.escape(str(src.get("serviceName") or "?"))
            lv = html.escape(str(src.get("level") or ""))
            when = fmt_log_time(src.get("time"))
            tid = str(src.get("traceId") or "").strip()
            trace_html = (
                f'<a class="tlink mono" href="/trace/{html.escape(tid)}">'
                f"{html.escape(tid[:12])}&hellip;</a>"
                if TRACE_RE.fullmatch(tid) else
                '<span class="dim">—</span>'
            )
            rows.append(
                f'<tr><td class="dim mono">{html.escape(when or "")}</td>'
                f'<td class="errsvc">{svc}</td>'
                f'<td class="dim">{lv}</td>'
                f'<td class="msg">{html.escape(msg)}</td>'
                f'<td>{trace_html}</td></tr>'
            )
        rows_html = (
            '<div class="panel"><table><tr>'
            '<th>Time</th><th>Service</th><th>Level</th>'
            '<th>Message</th><th>traceId</th></tr>'
            + "".join(rows) + "</table></div>"
            '<p class="dim" style="margin-top:10px">'
            "Latest 100 records, last 24 hours.</p>"
        )

    return simple_page(
        "Failed logs",
        "ERROR and WARN application logs, last 24 hours — "
        "newest first. Click a traceId to open the waterfall.",
        filters_html + rows_html,
    )


LOG_TIME_PRESETS = {
    "now-15m", "now-30m", "now-1h", "now-2h", "now-6h",
    "now-12h", "now-24h", "now-2d", "now-3d", "now-5d",
    "now-7d",
}


def logs_page(service="", level="", q="", phone="", account="",
              trace_id="", time_from="now-2h", time_to="now",
              custom_from="", custom_to=""):
    """
    In-app Log Search results — same filters as the search form,
    rendered as a readable table instead of redirecting to
    Dashboards. Latest 100 records, newest first.
    """
    # ---- resolve time range -------------------------------------
    cf = parse_custom_time(custom_from)
    ct = parse_custom_time(custom_to)
    if cf and ct and cf < ct:
        time_from, time_to = cf, ct
    else:
        if not re.fullmatch(
            r"now(-\d+[smhd])?", str(time_from or "")
        ):
            time_from = "now-2h"
        if not re.fullmatch(
            r"now(-\d+[smhd])?", str(time_to or "")
        ):
            time_to = "now"

    if phone:
        phone = normalize_msisdn(phone)

    trace_id = trace_id.strip()
    trace_ok = bool(trace_id) and TRACE_RE.fullmatch(trace_id)

    # ---- build query ---------------------------------------------
    filters = [
        {
            "range": {
                "time": {"gte": time_from, "lte": time_to}
            }
        }
    ]
    if level:
        filters.append({"term": {"level.keyword": level}})
    if service:
        filters.append(
            {"term": {"serviceName.keyword": service}}
        )
    if trace_ok:
        filters.append(
            {"term": {"traceId.keyword": trace_id.lower()}}
        )

    wildcards = []
    for value in (q, phone, account):
        value = str(value or "").strip()
        if value:
            wildcards.append(
                {
                    "wildcard": {
                        "message": {
                            "value": f"*{value}*",
                            "case_insensitive": True,
                        }
                    }
                }
            )
    filters.extend(wildcards)

    data = os_search_index(
        LOG_INDEX,
        {
            "size": 100,
            "track_total_hits": True,
            "sort": [{"time": {"order": "desc"}}],
            "query": {"bool": {"filter": filters}},
            "_source": [
                "time", "serviceName", "level",
                "message", "traceId",
            ],
        },
    )

    hits = data.get("hits", {}).get("hits", [])
    total = data.get("hits", {}).get("total", {})
    if isinstance(total, dict):
        total_n = int(total.get("value", 0))
    else:
        total_n = int(total or 0)

    # ---- filter controls ------------------------------------------
    try:
        services = find_log_services("", "now-7d")
    except Exception:
        services = []

    svc_opts = ['<option value="">Any service</option>']
    for row in services:
        key = str(row.get("key") or "")
        if not key:
            continue
        sel = " selected" if key == service else ""
        svc_opts.append(
            f'<option value="{html.escape(key, quote=True)}"{sel}>'
            f"{html.escape(key)} "
            f"({format(int(row.get('doc_count', 0)), ',')})"
            "</option>"
        )

    lvl_opts = ['<option value="">Any level</option>']
    for lv in ("ERROR", "WARN", "INFO", "DEBUG", "TRACE"):
        sel = " selected" if lv == level else ""
        lvl_opts.append(f'<option value="{lv}"{sel}>{lv}</option>')

    time_labels = {
        "now-15m": "Last 15 minutes", "now-30m": "Last 30 minutes",
        "now-1h": "Last 1 hour", "now-2h": "Last 2 hours",
        "now-6h": "Last 6 hours", "now-12h": "Last 12 hours",
        "now-24h": "Last 24 hours", "now-2d": "Last 2 days",
        "now-3d": "Last 3 days", "now-5d": "Last 5 days",
        "now-7d": "Last 7 days",
    }
    time_opts = "".join(
        f'<option value="{tp}"'
        + (" selected" if tp == time_from else "")
        + f">{time_labels[tp]}</option>"
        for tp in time_labels
    )

    filters_html = f"""
<form class="lfilters" method="GET" action="/logs">
  <div class="lf-row">
    <div><label>Service</label><select name="service">{''.join(svc_opts)}</select></div>
    <div><label>Level</label><select name="level">{''.join(lvl_opts)}</select></div>
    <div><label>Time range</label><select name="from">{time_opts}</select></div>
    <div><label>Trace ID</label><input name="trace" value="{html.escape(trace_id)}" placeholder="32-char trace ID" class="lf-trace"></div>
  </div>
  <div class="lf-row">
    <div class="lf-grow"><label>Message contains</label><input name="q" value="{html.escape(q)}" placeholder="timeout, exception, connection refused..."></div>
    <div><label>Phone</label><input name="phone" value="{html.escape(phone)}" placeholder="0911XXXXXXX"></div>
    <div><label>Account</label><input name="account" value="{html.escape(account)}" placeholder="account number"></div>
    <div class="lf-custom"><label>Custom from → to (EAT)</label>
      <span><input type="datetime-local" name="cf" value="{html.escape(custom_from)}"> →
      <input type="datetime-local" name="ct" value="{html.escape(custom_to)}"></span></div>
  </div>
  <div class="lf-row lf-actions">
    <button class="btn" type="submit">Search logs</button>
    <a class="tlink" href="/logs">Reset</a>
  </div>
</form>"""

    # ---- results ---------------------------------------------------
    if not hits:
        rows_html = (
            '<div class="panel"><div class="empty">'
            "No log records matched in the selected window.</div></div>"
        )
    else:
        rows = []
        for h in hits:
            src = h.get("_source", {})
            msg = src.get("message")
            if isinstance(msg, list):
                msg = " ".join(str(m) for m in msg)
            msg = re.sub(r"\x1b\[[0-9;]*m", "", str(msg or ""))
            msg = re.sub(r"\s+", " ", msg).strip()
            if len(msg) > 300:
                msg = msg[:297].rstrip() + "..."
            svc = html.escape(str(src.get("serviceName") or "?"))
            lv = str(src.get("level") or "")
            lv_cls = (
                "lerr" if lv.upper() == "ERROR"
                else "lwarn" if lv.upper() in ("WARN", "WARNING")
                else ""
            )
            when = fmt_log_time(src.get("time"))
            tid = str(src.get("traceId") or "").strip()
            trace_html = (
                f'<a class="tlink mono" href="/trace/{html.escape(tid.lower())}">'
                f"{html.escape(tid[:12])}&hellip;</a>"
                if TRACE_RE.fullmatch(tid) else
                '<span class="dim">—</span>'
            )
            rows.append(
                f'<tr><td class="dim mono nowrap">{html.escape(when or "")}</td>'
                f'<td class="errsvc nowrap">{svc}</td>'
                f'<td class="nowrap"><span class="lv {lv_cls}">'
                f'{html.escape(lv)}</span></td>'
                f'<td class="msg">{html.escape(msg)}</td>'
                f'<td class="nowrap">{trace_html}</td></tr>'
            )
        shown = min(len(hits), 100)
        rows_html = (
            '<div class="panel"><table class="lgrid"><tr>'
            '<th>Time</th><th>Service</th><th>Level</th>'
            '<th>Message</th><th>traceId</th></tr>'
            + "".join(rows) + "</table></div>"
            f'<p class="dim" style="margin-top:10px">'
            f"{total_n:,} matching records — showing latest "
            f"{shown}. Narrow the filters for older data.</p>"
        )

    # ---- active-filter chips --------------------------------------
    chips = []
    if service:
        chips.append("service: " + service)
    if level:
        chips.append("level: " + level)
    if q:
        chips.append('"' + q[:40] + '"')
    if phone:
        chips.append("phone: " + phone)
    if account:
        chips.append("account: " + account)
    if trace_ok:
        chips.append("trace: " + trace_id[:12] + "…")
    if cf and ct:
        chips.append("custom time range")

    chips_html = ""
    if chips:
        chips_html = (
            '<div class="lchips">'
            + "".join(
                f'<span class="lchip">{html.escape(c)}</span>'
                for c in chips
            )
            + "</div>"
        )

    # Collapse the filter form when arriving with active filters —
    # the search page already collected them; show results first.
    if chips:
        filters_html = (
            '<details class="lfold"><summary>'
            "Edit filters (" + str(len(chips)) + ")</summary>"
            + filters_html
            + "</details>"
        )

    # ---- Dashboards handoff (power users) ---------------------------
    dash_url = ""
    try:
        ppl = log_query(
            service=service, level=level, trace_id=trace_id,
            message=q, phone=phone, account=account,
        )
        dash_url = logs_url(ppl, time_from, time_to)
    except Exception:
        pass

    dash_link = (
        f'<a class="tlink" href="{html.escape(dash_url, quote=True)}" '
        'target="_blank" rel="noopener">Open in Dashboards '
        '&rarr;</a>'
        if dash_url else ""
    )

    subtitle = (
        f"{time_from} → {time_to} · "
        + (f"{total_n:,} record(s)" if hits else "no records")
        + " · newest first"
    )

    return simple_page(
        "Log search",
        subtitle,
        chips_html
        + _LOGS_EXTRA_CSS
        + filters_html
        + f'<div style="margin:0 0 10px;font-size:12.5px">'
        + dash_link + "</div>"
        + rows_html,
    )


_LOGS_EXTRA_CSS = """
<style>
.lfilters { background:#fff; border:1px solid #d7dde4;
  border-radius:10px; padding:14px 16px; margin-bottom:14px; }
.lf-row { display:flex; gap:12px; flex-wrap:wrap;
  align-items:flex-end; margin-bottom:10px; }
.lf-row:last-child { margin-bottom:0; }
.lf-row label { font-size:11.5px; font-weight:600; color:#33414f;
  display:block; margin-bottom:3px; }
.lf-row input, .lf-row select { padding:7px 10px; font-size:13px;
  border:1px solid #c6cfd8; border-radius:6px; }
.lf-grow { flex:1; min-width:220px; }
.lf-grow input { width:100%; box-sizing:border-box; }
.lf-trace { width:230px; }
.lf-custom span { display:flex; gap:6px; }
.lf-custom input { width:190px; font-size:12px; }
.lf-actions { align-items:center; }
.lchips { display:flex; gap:6px; flex-wrap:wrap;
  margin-bottom:12px; }
.lchip { background:#eef4fb; border:1px solid #c9dcf0;
  color:#2c5282; font-size:11.5px; font-weight:600;
  padding:2px 10px; border-radius:11px; }
.lfold { margin-bottom:14px; }
.lfold summary { font-size:12.5px; color:#1f5f9f;
  font-weight:600; cursor:pointer; user-select:none;
  padding:6px 0; }
.lfold .lfilters { margin-top:8px; }
.lgrid td.msg { max-width:560px; }
.lgrid td.nowrap, .lgrid th { white-space:nowrap; }
.lv { font-size:11px; font-weight:700; padding:1px 7px;
  border-radius:9px; background:#eef1f4; color:#33414f; }
.lv.lerr { background:#fdecec; color:#a12222; }
.lv.lwarn { background:#fff4e0; color:#8a5a00; }
</style>"""


def journey_form_page():
    """Standalone entry form for the customer journey view."""
    return """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Customer journey</title>
<style>
  body { margin:0; background:#f3f5f7; color:#202a35;
    font-family:"Segoe UI",Arial,sans-serif; font-size:14px; }
  .wrap { max-width:560px; margin:60px auto; padding:24px; }
  .card { background:#fff; border:1px solid #d7dde4; border-radius:10px;
    padding:26px; }
  h1 { font-size:19px; margin:0 0 6px; }
  .sub { color:#687584; font-size:13px; margin-bottom:18px; }
  label { display:block; font-size:12.5px; font-weight:600;
    color:#33414f; margin:12px 0 4px; }
  input, select { width:100%; padding:9px 11px; font-size:14px;
    border:1px solid #c6cfd8; border-radius:6px; box-sizing:border-box; }
  button { margin-top:18px; width:100%; padding:11px; font-size:14px;
    font-weight:600; color:#fff; background:#1f5f9f; border:0;
    border-radius:6px; cursor:pointer; }
  button:hover { background:#1a4f80; }
  .hint { font-size:12px; color:#9aa7b4; margin-top:14px; }
</style></head><body><div class="wrap"><div class="card">
<h1>Customer journey</h1>
<div class="sub">See everything one customer did — every transaction,
in order, with the steps inside each.</div>
<form method="GET" action="/journey">
  <label>Phone / MSISDN</label>
  <input name="phone" placeholder="09XXXXXXX or 2519XXXXXXX">
  <label>— or — Account number</label>
  <input name="account" placeholder="Account number">
  <label>Time range</label>
  <select name="time">
    <option value="now-2h">Last 2 hours</option>
    <option value="now-24h" selected>Last 24 hours</option>
    <option value="now-48h">Last 48 hours</option>
    <option value="now-7d">Last 7 days</option>
  </select>
  <button type="submit">Show journey</button>
</form>
<div class="hint">Traces are kept 14 days — older transactions are
not available.</div>
<div style="margin-top:16px;font-size:12.5px">
  <a href="/" style="color:#1f5f9f;font-weight:600;text-decoration:none;margin-right:12px">&larr; Search</a>
  <a href="/help" style="color:#1f5f9f;font-weight:600;text-decoration:none">Help</a>
</div>
</div>
<div style="text-align:center;margin:26px 0 10px;font-size:12px"><a href="/history" style="color:#687584;text-decoration:none">Recent searches</a></div>
</div></body></html>"""


def help_page():
    """In-app help guide for support staff — matches app theme."""
    return """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Help — Observability Search</title>
<style>
:root {
    --bg:#f3f5f7; --surface:#ffffff; --surface-soft:#f8f9fb;
    --border:#d7dde4; --border-strong:#bbc4ce;
    --text:#202a35; --muted:#687584; --label:#374554;
    --primary:#1f5f9f; --primary-hover:#194e82;
    --focus:rgba(31,95,159,.15);
    --ok:#1e7e34; --ok-bg:#e6f4ea;
    --bad:#d64545; --bad-bg:#fdecec;
}
body.dark {
    --bg:#11161c; --surface:#181e25; --surface-soft:#141a20;
    --border:#303944; --border-strong:#46515e;
    --text:#e3e8ee; --muted:#9ca7b3; --label:#cbd3dc;
    --primary:#72aef0; --primary-hover:#5e9bdf;
    --ok:#7fd69a; --ok-bg:#14261c;
    --bad:#ff9d9d; --bad-bg:#2b1719;
}
* { box-sizing:border-box; }
html { background:var(--bg); }
body {
    margin:0; min-height:100vh; background:var(--bg);
    color:var(--text);
    font-family:"Segoe UI",Arial,Helvetica,sans-serif;
    font-size:14px; line-height:1.5;
}
.topbar {
    display:flex; justify-content:space-between; align-items:flex-start;
    gap:28px; padding:24px 28px 21px;
    border-bottom:1px solid var(--border);
    background:var(--surface);
}
.eyebrow {
    display:flex; align-items:center; gap:10px; margin-bottom:7px;
    font-size:11px; font-weight:700; letter-spacing:.09em;
    color:var(--muted); text-transform:uppercase;
}
.env {
    display:inline-flex; align-items:center; justify-content:center;
    height:21px; padding:0 7px;
    border:1px solid #b99c36; background:#fff9df; color:#6f5908;
    font-size:10px; font-weight:700; letter-spacing:.06em;
    border-radius:3px;
}
body.dark .env { border-color:#756c36; background:#2b291b; color:#dfd078; }
h1 { margin:0; font-size:23px; line-height:1.25; font-weight:650; letter-spacing:-.02em; }
.subtitle { margin-top:6px; color:var(--muted); font-size:13px; max-width:720px; }
.top-actions { display:flex; align-items:center; gap:8px; flex-shrink:0; }
.top-actions a, .top-actions button {
    font-family:inherit; font-size:12.5px; font-weight:600;
    color:var(--primary); background:var(--surface);
    border:1px solid var(--border-strong); border-radius:7px;
    padding:7px 13px; cursor:pointer; text-decoration:none;
    transition:background .15s;
}
.top-actions a:hover, .top-actions button:hover {
    background:var(--surface-soft); color:var(--primary-hover);
}
.actdrop { position:relative; }
.actdrop summary {
    list-style:none; cursor:pointer; font-family:inherit;
    font-size:12.5px; font-weight:600; color:var(--primary);
    background:var(--surface); border:1px solid var(--border-strong);
    border-radius:7px; padding:7px 13px; user-select:none;
}
.actdrop summary::-webkit-details-marker { display:none; }
.actdrop summary:hover {
    background:var(--surface-soft); color:var(--primary-hover);
}
.actpanel {
    position:absolute; right:0; top:calc(100% + 6px); z-index:60;
    min-width:170px; background:var(--surface);
    border:1px solid var(--border); border-radius:8px;
    box-shadow:0 8px 24px rgba(0,0,0,.14); padding:6px 0;
}
.actpanel a {
    display:block; padding:8px 16px; font-size:13px;
    font-weight:600; color:var(--text); text-decoration:none;
}
.actpanel a:hover { background:var(--surface-soft); }
.wrap { width:min(980px,calc(100% - 40px)); margin:0 auto; padding:26px 0 60px; }
.card {
    background:var(--surface); border:1px solid var(--border);
    border-radius:10px; padding:18px 22px; margin:14px 0;
}
section h2 {
    font-size:15px; font-weight:700; color:var(--label);
    margin:0 0 10px; display:flex; align-items:center; gap:10px;
}
section h2 .num {
    display:inline-flex; align-items:center; justify-content:center;
    width:24px; height:24px; border-radius:50%;
    background:var(--primary); color:#fff;
    font-size:12px; font-weight:700; flex-shrink:0;
}
body.dark section h2 .num { color:#0e1822; }
p { margin:6px 0; }
code, .mono {
    font-family:Consolas,"Courier New",monospace; font-size:12.5px;
    background:var(--surface-soft); border:1px solid var(--border);
    padding:1px 6px; border-radius:4px; color:var(--label);
}
a { color:var(--primary); }
ul { margin:6px 0; padding-left:22px; }
li { margin:5px 0; }
.mock {
    background:var(--surface-soft); border:1px solid var(--border);
    border-radius:8px; padding:14px 16px; margin:12px 0;
    font-family:Consolas,monospace; font-size:12.5px;
    line-height:1.7; overflow-x:auto; white-space:pre;
}
.mock .g { color:var(--primary); font-weight:600; }
.mock .ok { color:var(--ok); font-weight:700; }
.mock .bad { color:var(--bad); font-weight:700; }
.mock .dim { color:var(--muted); }
table { border-collapse:collapse; width:100%; font-size:13px; margin:8px 0; }
th, td { border:1px solid var(--border); padding:8px 12px;
    text-align:left; vertical-align:top; }
th { background:var(--surface-soft); color:var(--label);
    font-weight:600; font-size:12px; text-transform:uppercase;
    letter-spacing:.04em; }
.callout {
    border-left:4px solid var(--primary); background:var(--surface-soft);
    border-radius:0 8px 8px 0; padding:12px 16px; margin:12px 0;
    font-size:13px;
}
.callout.warn { border-left-color:#b99c36; }
.callout.bad { border-left-color:var(--bad); }
.steps { counter-reset:step; list-style:none; padding:0; margin:8px 0; }
.steps li {
    counter-increment:step; position:relative;
    padding:8px 0 8px 40px; border-bottom:1px solid var(--border);
}
.steps li:last-child { border-bottom:0; }
.steps li::before {
    content:counter(step); position:absolute; left:0; top:8px;
    width:26px; height:26px; border-radius:50%;
    background:var(--primary); color:#fff;
    font-size:12px; font-weight:700;
    display:flex; align-items:center; justify-content:center;
}
body.dark .steps li::before { color:#0e1822; }
.grid2 { display:grid; grid-template-columns:1fr 1fr; gap:14px; }
@media (max-width:760px) { .grid2 { grid-template-columns:1fr; } }
.footer {
    text-align:center; color:var(--muted); font-size:11px;
    padding:18px 0 4px; letter-spacing:.01em;
}
</style></head><body>

<div class="topbar">
  <div>
    <div class="eyebrow">Acme Bank <span class="env">PRODUCTION</span>
      <span style="letter-spacing:.09em">Observability</span></div>
    <h1>Help — Reading Transaction Investigations</h1>
    <div class="subtitle">For support &amp; operations. Answer
      "what did this customer do, and where did it fail?"
      in under 2 minutes — no tracing knowledge needed.</div>
  </div>
  <div class="top-actions">
    <button type="button" id="themeToggle">Dark mode</button>
    <a href="/">&larr; Search</a>
  </div>
</div>

<div class="wrap">

<section><h2><span class="num">1</span>The one link</h2>
<div class="card">
<p>Everything lives at <code>https://192.0.2.10</code> — one bookmark
for the whole team.</p>
<table>
<tr><th>Tool</th><th>Address</th><th>Use it for</th></tr>
<tr><td><b>Search</b></td><td><a href="/">192.0.2.10/</a></td>
    <td>Start here — find a customer or transaction</td></tr>
<tr><td><b>Customer journey</b></td><td><a href="/journey">192.0.2.10/journey</a></td>
    <td>Everything one customer did, in order</td></tr>
<tr><td><b>Trace waterfall</b></td><td><code>/trace/&lt;traceId&gt;</code></td>
    <td>Inside one transaction — where it broke</td></tr>
<tr><td><b>Dashboards</b></td><td><a href="/app/dashboards">192.0.2.10/app/dashboards</a></td>
    <td>Charts, metrics, saved reports</td></tr>
</table>
</div></section>

<section><h2><span class="num">2</span>Find the customer</h2>
<div class="card">
<p>You usually have <b>one</b> of these from the complaint:</p>
<table>
<tr><th>You have</th><th>Do this</th></tr>
<tr><td><b>Phone number</b> <span class="dim">(most common)</span></td>
<td>Search page &rarr; <b>Endpoint Search</b> &rarr; enter phone in
<b>Phone Number / MSISDN</b> &rarr; Search.<br>
<span class="dim">Enter local format <code>09XXXXXXXX</code> — the
system converts it automatically.</span></td></tr>
<tr><td><b>traceId</b> <span class="dim">(from an error report or log)</span></td>
<td>Search page &rarr; <b>Trace Search</b> &rarr; paste the
32-character ID &rarr; Search.</td></tr>
<tr><td><b>Account number</b></td>
<td>Same Endpoint Search &rarr; <b>Account Number</b> field.
<span class="dim">Note: accounts are masked in trace data — if it finds
nothing, use the customer's phone number instead.</span></td></tr>
<tr><td><b>Nothing specific</b></td>
<td>Endpoint Search &rarr; filter by <b>Service</b> or
<b>Endpoint / Route</b>.</td></tr>
</table>
</div></section>

<section><h2><span class="num">3</span>Read the result</h2>
<div class="grid2">
<div class="card">
<h3 style="margin-top:0">Many transactions</h3>
<p>You get the <b>Matching transactions</b> list — newest first:</p>
<div class="mock"><span class="dim">16:28:40</span>  mobile-gateway  POST balance-inquiry   12 spans        Open &rarr;
<span class="dim">16:12:11</span>  payment-svc    POST /charge            42 spans  <span class="bad">2 err</span>  Open &rarr;</div>
<div class="callout"><b>Red "err" badge = that transaction had
failures.</b> Click <b>"Customer journey"</b> at the top for the full
story, or a row for one transaction.</div>
</div>
<div class="card">
<h3 style="margin-top:0">One transaction</h3>
<p>You go straight to the <b>waterfall</b>:</p>
<div class="mock"><span class="ok">&#10003; TRANSACTION OK</span>                        <span class="dim">(or &#10007; PROBLEM FOUND)</span>
Completed in 262.9 ms across 2 services.

<span class="g">mobile-gateway</span>   POST /pay    &#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;  262 ms
  <span class="g">payment-svc</span>    charge       &#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;  200 ms
  <span class="g">ledger</span>         SELECT       &#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;&#9608;                 30 ms</div>
</div>
</div>

<h3 style="font-size:14px;color:var(--label);margin:18px 0 6px">
How to read the waterfall — 4 rules</h3>
<div class="card">
<ul>
<li>Each row = <b>one step</b> the request took inside the system.</li>
<li>Indented rows = <b>sub-steps</b> (e.g. a database call inside a service).</li>
<li>Bar position = <b>when</b> it happened; width = <b>how long</b> it took.
Long bar = slow step.</li>
<li><b>Red = something failed.</b></li>
</ul>
<div class="callout"><b>You never need to interpret the bars.</b> Read the
verdict box at the top:
<ul style="margin-bottom:0">
<li><span class="ok" style="color:var(--ok);font-weight:700">&#10003;
TRANSACTION OK</span> &rarr; it worked; "Slowest step" shows what took
longest.</li>
<li><span style="color:var(--bad);font-weight:700">&#10007; PROBLEM FOUND —
Failed at: service › step (X ms)</span> &rarr; <b>that is your
answer.</b></li>
</ul></div>
<p style="margin-bottom:0">Click any row to expand raw details (IDs,
attributes, error messages). Below the waterfall:
<b>LOGS FOR THIS TRANSACTION</b> — the app's own messages.
<b style="color:var(--bad)">Red log lines = the actual error text</b> —
copy it into the ticket.</p>
<p style="margin-bottom:0"><b>Export buttons</b> (top-right):
<code>Spans CSV</code> = every step as a spreadsheet row,
<code>Logs CSV</code> = all log lines, <code>JSON</code> = complete raw
data. Use these when a ticket needs evidence attached.</p>
</div></section>

<section><h2><span class="num">4</span>The customer journey</h2>
<div class="card">
<p><b>Oldest &rarr; newest</b> = the customer's actual timeline.
Open it from the transactions list button, or directly at
<a href="/journey">/journey</a> and type the phone number.</p>
<div class="mock"><span class="dim">10:00:01</span>  <b>Balance check</b>            <span class="dim">mobile-gateway › POST balance-inquiry</span>   <span class="ok">OK</span>      &#9656;
<span class="dim">10:00:30</span>  <b>Transfer initiated</b> [IB] [ETB 5,012.00]  <span class="dim">thub › transfer.request</span>           <span class="ok">OK</span>      &#9656;
<span class="dim">10:00:35</span>  <b>SMS / notification</b>       <span class="dim">notification › sendSMS</span>                    <span class="bad">FAILED</span>  &#9656;</div>
<ul>
<li>The bold word is the <b>business step</b> in plain language; chips
show channel, amount and accounts when recorded.</li>
<li><span style="color:var(--ok);font-weight:700">OK</span> = worked ·
<span style="color:var(--bad);font-weight:700">FAILED</span> + red border
= broke.</li>
<li>Click <code>&#9656; What happened (N business steps)</code> for the
steps within that transaction — business label plus the technical
<code>service › span</code> name in small grey text.</li>
<li><code>Full trace &rarr;</code> opens the detailed waterfall.</li>
<li>Failed cards show a red <b>"Why it failed"</b> box with the actual
reason — e.g. <i>"Transfer processing — insufficient balance"</i> or
<i>"Bank statement request — backend returned HTTP 503"</i>.</li>
</ul>
<div class="callout"><b>Reading a journey:</b> find the FAILED card
&rarr; read the "Why it failed" box &rarr; expand it &rarr; the red
step is where it broke &rarr; open Full trace &rarr; read the red log
line. That is the complete story for the ticket.</div>
</div></section>

<section><h2><span class="num">5</span>Quick decision guide</h2>
<div class="card">
<ol class="steps">
<li><b>Customer complains</b> &rarr; search their phone number
(Endpoint Search).</li>
<li><b>Many results?</b> &rarr; open <b>Customer journey</b>.
<b>One result?</b> &rarr; you land on the waterfall directly.</li>
<li><b>Find the FAILED card / red verdict</b> &rarr; expand its steps.</li>
<li><b>The red step + red log line = your answer.</b> Put both in the
ticket.</li>
</ol>
</div></section>

<section><h2><span class="num">6</span>Common questions</h2>
<div class="card">
<table>
<tr><th style="width:32%">Situation</th><th>What it means / what to do</th></tr>
<tr><td>"No trace correlation found"</td>
<td>Nothing traceable in that window — widen the time range
(24h / 48h) or try <b>Log Search</b> mode.</td></tr>
<tr><td>"Traces only go back 14 days"</td>
<td>Older transactions are archived but can't be traced end-to-end.
Logs may still exist (~30 days) — use Log Search.</td></tr>
<tr><td>"Spans but no/few logs"</td>
<td>Not all services write traceId into their logs — the waterfall
still shows the full technical path.</td></tr>
<tr><td>"Account number finds nothing"</td>
<td>Accounts are masked inside traces, but search also checks logs
where the raw number appears — try a wider time range, or use the
customer's <b>phone number</b>.</td></tr>
<tr><td>"Transaction is OK but customer complains"</td>
<td>Likely a business-logic issue, not a technical failure — attach
the journey timeline as evidence and escalate.</td></tr>
</table>
</div></section>

<section><h2><span class="num">7</span>Golden rules for tickets</h2>
<div class="card">
<ul>
<li>Always include the <b>traceId</b> — it's at the top of the
waterfall page.</li>
<li>Copy the <b>red log line</b> — it's the app's own error
message.</li>
<li>Note <b>which service › step failed</b> — devs find it
instantly.</li>
<li>Attach the <b>journey timeline</b> when the issue is
"it didn't work" but no error shows.</li>
</ul>
</div></section>

<section><h2><span class="num">8</span>Keywords explained</h2>
<div class="card">
<table>
<tr><th style="width:30%">Word you see</th><th>What it means</th></tr>
<tr><td><b>Transaction / trace</b></td>
<td>One customer action end-to-end (balance check, transfer, login).
The <b>traceId</b> is its 32-character ID — copy it into tickets.</td></tr>
<tr><td><b>Span</b></td>
<td>One step inside a transaction — a service call or database query.
The waterfall draws one bar per span.</td></tr>
<tr><td><b>Waterfall</b></td>
<td>The visual page for one trace: bars = steps, left = when, width =
how long, red = failed.</td></tr>
<tr><td><b>Journey</b></td>
<td>The customer timeline — every transaction a phone/account made,
oldest first, in business language.</td></tr>
<tr><td><b>Business step</b></td>
<td>Plain-English label for a span ("Balance check", "Transfer
initiated", "OTP verified").</td></tr>
<tr><td><b>Phone / MSISDN</b></td>
<td>Customer mobile number — enter local format <code>09XXXXXXXX</code>.</td></tr>
<tr><td><b>Account number</b></td>
<td>Bank account number. Stored <b>masked</b> in traces
(<code>************3001</code>) — search still works via logs.</td></tr>
<tr><td><b>CIF</b></td>
<td>Customer Information File — the bank's internal customer ID.</td></tr>
<tr><td><b>Channel chip</b></td>
<td>Where it came from: <code>MB</code> = mobile app,
<code>IB</code> = internet banking, <code>USSD</code> = dial codes.</td></tr>
<tr><td><b>OK / FAILED</b></td>
<td>Transaction result. FAILED cards have a red border; red steps
inside show where it broke.</td></tr>
<tr><td><b>Error step(s)</b></td>
<td>Count of failed spans inside the transaction.</td></tr>
<tr><td><b>Retention</b></td>
<td>How long data is kept: <b>traces 14 days</b>, <b>logs ~30
days</b>.</td></tr>
<tr><td><b>Correlation</b></td>
<td>How phone/account links to a transaction: log carries the phone
&rarr; log has traceId &rarr; traceId finds the spans.</td></tr>
<tr><td><b>Export CSV / JSON</b></td>
<td>Download buttons — spreadsheet for tickets, JSON for
developers.</td></tr>
</table>
</div></section>

<div class="footer">Acme Bank · Production Observability ·
Developed by nhxttx</div>
</div>

<script>
(function() {
    var key = "acme-dev-search-theme";
    var btn = document.getElementById("themeToggle");
    function apply(theme) {
        var dark = theme === "dark";
        document.body.classList.toggle("dark", dark);
        btn.textContent = dark ? "Light mode" : "Dark mode";
    }
    var saved = null;
    try { saved = localStorage.getItem(key); } catch (e) {}
    apply(saved || (window.matchMedia &&
        window.matchMedia("(prefers-color-scheme: dark)").matches
        ? "dark" : "light"));
    btn.addEventListener("click", function() {
        var dark = document.body.classList.contains("dark");
        var next = dark ? "light" : "dark";
        try { localStorage.setItem(key, next); } catch (e) {}
        apply(next);
    });
})();
</script>
<div style="text-align:center;margin:26px 0 10px;font-size:12px"><a href="/history" style="color:var(--muted,#687584);text-decoration:none">Recent searches</a></div>
</body></html>"""


def journey_page(title_text, time_label, txns, spans_by_trace):
    """
    End-to-end customer journey: every transaction in order,
    each expandable to show the steps inside it.
    """
    def esc(v):
        return html.escape(str(v), quote=True)

    cards = []
    err_tx = 0

    for t in txns:
        tid = str(t.get("traceId") or "")
        errs = int(t.get("errors") or 0)
        if errs:
            err_tx += 1

        st_ms = parse_span_time(t.get("start"))
        le = t.get("last_end")
        try:
            en_ms = float(le)
        except (TypeError, ValueError):
            en_ms = parse_span_time(le)
        if st_ms is not None and en_ms is not None \
                and en_ms > st_ms:
            dur_ms = en_ms - st_ms
            dur_txt = (f"{dur_ms/1000:.1f} s" if dur_ms >= 1000
                       else f"{dur_ms:.0f} ms")
        else:
            dur_txt = "—"

        biz = trace_business_info(
            spans_by_trace.get(tid, [])
        )
        steps, total_steps = journey_steps(
            spans_by_trace.get(tid, [])
        )
        hidden = max(0, total_steps - len(steps))

        status_badge = (
            '<span class="jok">&#10003; OK</span>' if not errs
            else '<span class="jerr">&#10007; FAILED</span>'
        )
        err_note = (
            f'<span class="jerrn">{errs} error step(s)</span>'
            if errs else ""
        )

        why_html = ""
        if errs:
            reasons = journey_failure_reasons(
                spans_by_trace.get(tid, [])
            )
            if reasons:
                why_items = "".join(
                    f'<div class="jwhy-item">'
                    f'<b>{esc(b)}</b> — {esc(m)}</div>'
                    for b, m in reasons
                )
                why_html = (
                    '<div class="jwhy">'
                    '<span class="jwhy-tag">Why it failed</span>'
                    + why_items
                    + "</div>"
                )
            else:
                why_html = (
                    '<div class="jwhy">'
                    '<span class="jwhy-tag">Why it failed</span>'
                    '<div class="jwhy-item">A step failed — '
                    'expand "What happened" to see which one.'
                    '</div></div>'
                )

        chips = "".join(
            f'<span class="jchip">{esc(d)}</span>'
            for d in biz["details"]
        )

        step_rows = []
        for st in steps:
            indent = "&nbsp;" * (st["depth"] * 4 + 1)
            cls = ' class="jstep err"' if st["error"] else ' class="jstep"'
            step_rows.append(
                f'<div{cls}>{indent}'
                + (f'<span class="jtime2">{esc(st["time"])}</span> '
                   if st.get("time") else "")
                + f'<span class="jname">{esc(st["biz"])}</span>'
                f'<span class="jraw">{esc(st["service"])} › '
                f'{esc(st["name"])}</span>'
                f'<span class="jdur">{esc(st["dur"])}</span></div>'
            )
        if hidden:
            step_rows.append(
                '<div class="jmore">'
                f'+{hidden} more steps — open full trace</div>'
            )
        if not step_rows:
            step_rows.append(
                '<div class="jmore">No business steps '
                'recorded for this transaction.</div>'
            )

        jstatus = "FAILED" if errs else "OK"
        jdetail = "; ".join(biz["details"])
        cards.append(f"""
<div class="jcard{' errcard' if errs else ''}"
  data-time="{esc(fmt_log_time(t.get('start')) or '')}"
  data-action="{esc(biz['action'])}"
  data-detail="{esc(jdetail)}"
  data-status="{jstatus}"
  data-trace="{esc(tid)}"
  data-spans="{int(t.get('spans') or 0)}"
  data-dur="{esc(dur_txt)}">
  <div class="jhead">
    <span class="jtime">{esc(fmt_log_time(t.get('start')) or '—')}</span>
    <span class="jop"><b>{esc(biz['action'])}</b>{chips}</span>
    <span class="jmeta">{int(t.get('spans') or 0)} steps · {esc(dur_txt)}</span>
    {status_badge}{err_note}
    <a class="jopen" href="/trace/{esc(tid)}">Full trace →</a>
  </div>
  {why_html}
  <details class="jsteps">
    <summary>What happened ({total_steps} business steps)</summary>
    <div class="jstepbox">{''.join(step_rows)}</div>
  </details>
</div>""")

    total = len(txns)
    subtitle = (
        f"{esc(title_text)} · {esc(time_label)} · "
        f"{total} transaction(s) · {err_tx} with errors · "
        "oldest first"
    )

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Customer journey</title>
<style>
  body {{ margin:0; background:#f3f5f7; color:#202a35;
    font-family:"Segoe UI",Arial,sans-serif; font-size:14px; }}
  .wrap {{ max-width:1000px; margin:0 auto; padding:24px; }}
  h1 {{ font-size:20px; margin:0 0 4px; }}
  .sub {{ color:#687584; font-size:13px; margin-bottom:18px; }}
  .jcard {{ background:#fff; border:1px solid #d7dde4;
    border-radius:8px; margin-bottom:10px; overflow:hidden; }}
  .jcard.errcard {{ border-left:4px solid #d64545; }}
  .jhead {{ display:flex; align-items:center; gap:12px;
    padding:11px 14px; flex-wrap:wrap; }}
  .jtime {{ font-family:Consolas,monospace; font-size:12.5px;
    color:#687584; min-width:95px; }}
  .jop {{ font-size:13px; flex:1; min-width:200px;
    overflow:hidden; }}
  .jop b {{ color:#1f5f9f; }}
  .jchip {{ display:inline-block; background:#eef4fb;
    border:1px solid #c9dcf0; color:#2c5282; font-size:11px;
    font-weight:600; padding:1px 8px; border-radius:10px;
    margin-left:6px; vertical-align:1px; }}
  .jmeta {{ font-size:12px; color:#687584; }}
  .jok {{ background:#e6f4ea; color:#1e7e34; font-size:11px;
    font-weight:700; padding:2px 9px; border-radius:10px; }}
  .jerr {{ background:#d64545; color:#fff; font-size:11px;
    font-weight:700; padding:2px 9px; border-radius:10px; }}
  .jerrn {{ color:#d64545; font-size:11.5px; font-weight:600; }}
  .jwhy {{ background:#fdf3f3; border-top:1px solid #f3d9d9;
    padding:8px 14px 10px 46px; font-size:12.5px; color:#5c2b2b; }}
  .jwhy-tag {{ display:inline-block; background:#d64545; color:#fff;
    font-size:10.5px; font-weight:700; letter-spacing:.4px;
    padding:1px 8px; border-radius:9px; margin-bottom:4px; }}
  .jwhy-item {{ padding:1px 0; }}
  .jwhy-item b {{ color:#a12222; }}
  .jopen {{ color:#1f5f9f; font-weight:600; font-size:12.5px;
    text-decoration:none; white-space:nowrap; }}
  .jsteps {{ border-top:1px solid #eef1f4; }}
  .jsteps summary {{ padding:8px 14px; font-size:12.5px;
    color:#1f5f9f; cursor:pointer; user-select:none; }}
  .jstepbox {{ padding:4px 14px 12px 26px; }}
  .jstep {{ font-size:12.5px; padding:3px 0; color:#33414f; }}
  .jstep.err {{ color:#a12222; font-weight:600; }}
  .jtime2 {{ font-family:Consolas,monospace; font-size:11px;
    color:#9aa7b4; margin-right:6px; }}
  .jname {{ color:#202a35; font-weight:600; }}
  .jraw {{ color:#9aa7b4; font-size:11px; margin-left:8px;
    font-family:Consolas,monospace; }}
  .jdur {{ float:right; color:#687584; font-size:11.5px; }}
  .jmore {{ color:#9aa7b4; font-size:11.5px; padding-top:4px; }}
  .empty {{ color:#687584; padding:20px; background:#fff;
    border:1px dashed #d7dde4; border-radius:8px; }}
  .legend {{ font-size:12px; color:#687584; margin-bottom:14px; }}
  .jexport {{ margin-bottom:10px; }}
  .jexport button {{ background:none; border:0; color:#1f5f9f;
    font-size:12px; cursor:pointer; padding:2px 0;
    text-decoration:underline; }}
  .jexport button:hover {{ color:#174a7d; }}
  .jexportmsg {{ font-size:11.5px; color:#687584; margin-left:8px; }}
  .jnav {{ font-size:12.5px; margin-bottom:12px; }}
  .jnav a {{ color:#1f5f9f; font-weight:600; text-decoration:none;
    margin-right:14px; }}
</style></head><body><div class="wrap">
<h1>Customer journey</h1>
<div class="sub">{subtitle}</div>
<div class="jnav">
  <a href="/">&larr; Search</a>
  <a href="/help">Help</a>
</div>
<div class="legend">Every transaction this customer made, oldest first —
in business language. Expand a card for the steps; red = failed.
Technical names shown small alongside.</div>
<div class="jexport">
  <button id="jexportBtn" onclick="exportJourney()">&#8681; Export CSV</button>
  <span id="jexportMsg" class="jexportmsg"></span>
</div>
{''.join(cards) if cards else '<div class="empty">No transactions found for this customer in the selected window.</div>'}
</div>
<script>
function exportJourney() {{
  var cards = document.querySelectorAll('.jcard');
  if (!cards.length) {{
    document.getElementById('jexportMsg').textContent =
      'Nothing to export.';
    return;
  }}
  var rows = [['time','action','details','status','traceId',
               'spans','duration']];
  cards.forEach(function(c) {{
    rows.push([
      c.dataset.time || '', c.dataset.action || '',
      c.dataset.detail || '', c.dataset.status || '',
      c.dataset.trace || '', c.dataset.spans || '',
      c.dataset.dur || ''
    ]);
  }});
  var csv = rows.map(function(r) {{
    return r.map(function(v) {{
      v = String(v);
      return /[",\\n]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v;
    }}).join(',');
  }}).join('\\n');
  var blob = new Blob(['\\ufeff' + csv], {{type:'text/csv'}});
  var a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'customer-journey.csv';
  a.click();
  URL.revokeObjectURL(a.href);
  document.getElementById('jexportMsg').textContent =
    rows.length - 1 + ' transactions exported.';
}}
</script>
<div style="text-align:center;margin:26px 0 10px;font-size:12px"><a href="/history" style="color:var(--muted,#687584);text-decoration:none">Recent searches</a></div>
</body></html>"""


def get_trace_logs(trace_id):
    """Fetch application log lines correlated to a trace."""
    body = {
        "size": TRACE_SPAN_LIMIT,
        "track_total_hits": True,
        "sort": [
            {"timestamp": {"order": "asc", "unmapped_type": "date"}}
        ],
        "query": {"term": {"traceId": trace_id}},
    }

    data = os_search_index(LOG_INDEX, body)

    hits = data.get("hits", {})
    total = hits.get("total", {})

    if isinstance(total, dict):
        total_value = int(total.get("value", 0))
    else:
        total_value = int(total or 0)

    logs = [
        h.get("_source", {})
        for h in hits.get("hits", [])
    ]

    return logs, total_value


def trace_export(trace_id, spans, logs, fmt):
    """
    Build a downloadable export for one trace.
    fmt: spans.csv | spans.json | logs.csv | all.json
    Returns (filename, body, content_type) or None.
    """
    safe_id = re.sub(r"[^0-9a-fA-F]", "", str(trace_id))[:32]

    if fmt == "spans.csv":
        import csv, io
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow([
            "traceId", "spanId", "parentSpanId", "service",
            "name", "kind", "startTime", "endTime",
            "durationMs", "status", "error",
        ])
        for s in spans:
            dur = s.get("durationInNanos")
            try:
                dur_ms = round(int(dur) / 1_000_000.0, 3) \
                    if dur is not None else ""
            except (TypeError, ValueError):
                dur_ms = ""
            st = s.get("status.code")
            try:
                st = int(st)
            except (TypeError, ValueError):
                st = 0
            w.writerow([
                s.get("traceId") or safe_id,
                s.get("spanId") or "",
                s.get("parentSpanId") or "",
                s.get("serviceName") or "",
                s.get("name") or "",
                span_kind_label(s.get("kind")),
                s.get("startTime") or "",
                s.get("endTime") or "",
                dur_ms,
                "ERROR" if st == 2 else "OK",
                s.get("status.message") or "",
            ])
        return (
            f"trace-{safe_id}-spans.csv",
            buf.getvalue(),
            "text/csv; charset=utf-8",
        )

    if fmt == "logs.csv":
        import csv, io
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow([
            "time", "level", "service", "traceId",
            "spanId", "message",
        ])
        for e in logs or []:
            msg = e.get("message") or ""
            if isinstance(msg, list):
                msg = " | ".join(str(x) for x in msg)
            w.writerow([
                e.get("time") or e.get("timestamp") or "",
                log_level_of(e),
                e.get("serviceName") or "",
                e.get("traceId") or safe_id,
                e.get("spanId") or "",
                str(msg),
            ])
        return (
            f"trace-{safe_id}-logs.csv",
            buf.getvalue(),
            "text/csv; charset=utf-8",
        )

    if fmt == "spans.json":
        return (
            f"trace-{safe_id}-spans.json",
            json.dumps(
                {"traceId": safe_id, "spans": spans},
                indent=2, default=str,
            ),
            "application/json; charset=utf-8",
        )

    if fmt == "all.json":
        return (
            f"trace-{safe_id}-all.json",
            json.dumps(
                {
                    "traceId": safe_id,
                    "spans": spans,
                    "logs": logs or [],
                    "spanCount": len(spans or []),
                    "logCount": len(logs or []),
                },
                indent=2, default=str,
            ),
            "application/json; charset=utf-8",
        )

    return None


def log_level_of(entry):
    """Best-effort level: field first, then parse 'level=X' in message."""
    lvl = str(entry.get("level") or "").strip().upper()
    if lvl:
        return lvl

    msg = str(entry.get("message") or "")
    m = re.search(r"level=([A-Za-z]+)", msg)
    if m:
        return m.group(1).upper()

    return "INFO"


def trace_tree_rows(spans):
    """
    Order spans depth-first (parents before children) using
    parentSpanId -> spanId links. Orphaned spans become roots.
    Returns list of (span, depth).
    """
    id_to_idx = {}

    for i, s in enumerate(spans):
        sid = str(s.get("spanId") or "")
        if sid and sid not in id_to_idx:
            id_to_idx[sid] = i

    children = {}
    roots = []

    for i, s in enumerate(spans):
        pid = str(s.get("parentSpanId") or "")
        if pid and pid in id_to_idx and id_to_idx[pid] != i:
            children.setdefault(pid, []).append(i)
        else:
            roots.append(i)

    for k in children:
        children[k].sort(
            key=lambda i: spans[i].get("_start_ms") or 0
        )
    roots.sort(
        key=lambda i: spans[i].get("_start_ms") or 0
    )

    rows = []
    visited = set()

    def walk(idx, depth):
        if idx in visited or depth > 40:
            return
        visited.add(idx)
        rows.append((spans[idx], depth))
        sid = str(spans[idx].get("spanId") or "")
        for c in children.get(sid, []):
            walk(c, depth + 1)

    for r in roots:
        walk(r, 0)

    for i, s in enumerate(spans):
        if i not in visited:
            rows.append((s, 0))

    return rows


def fmt_duration_ns(ns):
    try:
        ns = int(ns or 0)
    except (TypeError, ValueError):
        ns = 0

    if ns >= 1_000_000_000:
        return f"{ns / 1_000_000_000:.2f} s"
    if ns >= 1_000_000:
        return f"{ns / 1_000_000:.1f} ms"
    if ns >= 1_000:
        return f"{ns / 1_000:.1f} µs"
    return f"{ns} ns"


def service_color(service_name):
    idx = (
        sum(ord(c) for c in str(service_name))
        % len(SERVICE_PALETTE)
    )
    return SERVICE_PALETTE[idx]


def span_kind_label(kind):
    return str(kind or "").replace("SPAN_KIND_", "").lower()


LEVEL_COLORS = {
    "ERROR": "#d64545", "ERR": "#d64545", "FATAL": "#a12222",
    "SEVERE": "#a12222", "CRITICAL": "#a12222",
    "WARN": "#e0a030", "WARNING": "#e0a030",
    "INFO": "#1f5f9f", "DEBUG": "#687584", "TRACE": "#687584",
}


def fmt_log_time(value):
    ms = parse_span_time(value)
    if ms is None:
        return ""
    dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
    return dt.strftime("%H:%M:%S.") + f"{int(ms % 1000):03d}"


def waterfall_page(trace_id, spans, total_count,
                   logs=None, logs_total=0):
    """Render a visual waterfall of one trace + its logs."""
    # ---- timing -------------------------------------------------
    timed = []
    for s in spans:
        st = parse_span_time(s.get("startTime"))
        en = parse_span_time(s.get("endTime"))
        dur = s.get("durationInNanos")
        try:
            dur_ms = int(dur) / 1_000_000.0 if dur is not None else None
        except (TypeError, ValueError):
            dur_ms = None
        s["_start_ms"] = st
        s["_end_ms"] = en
        timed.append(s)

    starts = [s["_start_ms"] for s in timed if s["_start_ms"] is not None]
    ends = [
        s["_end_ms"] if s["_end_ms"] is not None else s["_start_ms"]
        for s in timed if s["_start_ms"] is not None
    ]

    if not starts:
        min_start = 0.0
        max_end = 1.0
    else:
        min_start = min(starts)
        max_end = max(e for e in ends if e is not None) if ends else min_start + 1
        if max_end <= min_start:
            max_end = min_start + 1.0

    total_ms = max_end - min_start

    rows = trace_tree_rows(timed)

    services = sorted({
        str(s.get("serviceName") or "unknown")
        for s, _ in rows
    })
    error_count = sum(
        1 for s, _ in rows if int(s.get("status.code") or 0) == 2
    )

    # ---- links ---------------------------------------------------
    try:
        t_from = iso_z(datetime.fromtimestamp(min_start / 1000.0, tz=timezone.utc))
        t_to = iso_z(datetime.fromtimestamp(max_end / 1000.0, tz=timezone.utc))
        dash_url = traces_url(trace_filters(trace_id), t_from, t_to)
        log_url = logs_url(
            log_query(trace_id=trace_id), t_from, t_to
        )
    except Exception:
        dash_url = ""
        log_url = ""

    # ---- rows html ----------------------------------------------
    def esc(v):
        return html.escape(str(v), quote=True)

    row_html = []

    for s, depth in rows:
        service = str(s.get("serviceName") or "unknown")
        name = str(s.get("name") or "(unnamed span)")
        kind = span_kind_label(s.get("kind"))
        status_code = int(s.get("status.code") or 0)
        is_error = status_code == 2
        color = "#d64545" if is_error else service_color(service)

        st = s.get("_start_ms")
        en = s.get("_end_ms")
        if st is None:
            left = 0.0
            width = 0.4
        else:
            left = max(0.0, (st - min_start) / total_ms * 100.0)
            end_ref = en if en is not None else st
            dur_ms = max(end_ref - st, 0.4)
            width = max(dur_ms / total_ms * 100.0, 0.35)
            left = min(left, 99.6)
            width = min(width, 100.0 - left)

        dur_txt = fmt_duration_ns(s.get("durationInNanos"))
        span_id = str(s.get("spanId") or "")
        parent_id = str(s.get("parentSpanId") or "")

        # attribute table for details
        attr_rows = []
        for k, v in sorted(s.items()):
            if k.startswith("_") or k in (
                "traceId", "spanId", "parentSpanId", "traceState",
                "events", "links", "droppedAttributesCount",
                "droppedEventsCount", "droppedLinksCount",
            ):
                continue
            if isinstance(v, (dict, list)):
                continue
            if v in (None, ""):
                continue
            attr_rows.append((k, v))
            if len(attr_rows) >= 40:
                break

        attr_html = "".join(
            f'<tr><td class="ak">{esc(k)}</td>'
            f'<td class="av">{esc(v)}</td></tr>'
            for k, v in attr_rows
        )

        status_txt = {
            0: "unset", 1: "ok", 2: "error",
        }.get(status_code, str(status_code))

        events = s.get("events") or []
        event_names = [
            str(e.get("name") or "") for e in events
            if isinstance(e, dict)
        ]
        events_html = ""
        if event_names:
            events_html = (
                '<div class="events">events: '
                + esc(", ".join(event_names[:8]))
                + "</div>"
            )

        detail_html = f"""
<div class="detail">
  <div class="dgrid">
    <div><b>Service</b><br>{esc(service)}</div>
    <div><b>Kind</b><br>{esc(kind)}</div>
    <div><b>Status</b><br>{esc(status_txt)}</div>
    <div><b>Duration</b><br>{esc(dur_txt)}</div>
    <div><b>Span ID</b><br><code>{esc(span_id)}</code></div>
    <div><b>Parent ID</b><br><code>{esc(parent_id or "—")}</code></div>
  </div>
  {events_html}
  <table class="attrs">{attr_html}</table>
</div>"""

        indent = min(depth, 12) * 14
        err_cls = " err" if is_error else ""
        err_attr = ' data-error="1"' if is_error else ""

        row_html.append(f"""
<details class="trow{err_cls}" data-text="{esc((service + ' ' + name + ' ' + kind).lower())}"{err_attr}>
  <summary>
    <span class="sname" style="padding-left:{indent}px">
      <span class="svc" style="background:{color}">{esc(service[:22])}</span>
      <span class="spname">{esc(name[:60])}</span>
      <span class="skind">{esc(kind)}</span>
    </span>
    <span class="track">
      <span class="bar" style="left:{left:.3f}%;width:{width:.3f}%;background:{color}"></span>
    </span>
    <span class="dur">{esc(dur_txt)}</span>
  </summary>
  {detail_html}
</details>""")

    # ---- correlated log lines ------------------------------------
    log_rows_html = []
    error_log_count = 0

    for entry in (logs or []):
        lvl = log_level_of(entry)
        is_err = lvl in (
            "ERROR", "ERR", "FATAL", "SEVERE", "CRITICAL"
        )
        if is_err:
            error_log_count += 1

        service = str(
            entry.get("serviceName")
            or entry.get("service")
            or "unknown"
        )
        message = str(entry.get("message") or "")
        span_id = str(entry.get("spanId") or "")
        ts = fmt_log_time(
            entry.get("timestamp") or entry.get("time")
        )
        color = LEVEL_COLORS.get(lvl, "#687584")
        err_attr = ' data-error="1"' if is_err else ""
        err_cls = " lerr" if is_err else ""

        log_rows_html.append(f"""
<div class="lrow{err_cls}" data-text="{esc((service + ' ' + lvl + ' ' + message).lower())}"{err_attr}>
  <span class="ltime">{esc(ts)}</span>
  <span class="lsvc">{esc(service[:20])}</span>
  <span class="llvl" style="background:{color}">{esc(lvl)}</span>
  <span class="lmsg">{esc(message)}</span>
  <span class="lspan">{esc(span_id[:8])}</span>
</div>""")

    log_trunc_note = ""
    if logs_total > len(logs or []):
        log_trunc_note = (
            '<div class="notice">Showing first '
            + str(len(logs or []))
            + " of "
            + str(logs_total)
            + " log lines.</div>"
        )

    # ---- plain-language verdict ----------------------------------
    err_spans = []
    for s, _d in rows:
        if int(s.get("status.code") or 0) == 2:
            err_spans.append(s)
    err_spans.sort(
        key=lambda s: -(s.get("durationInNanos") or 0)
    )

    slowest = sorted(
        rows,
        key=lambda rd: -(rd[0].get("durationInNanos") or 0),
    )[:3]

    if err_spans or error_log_count:
        verdict_cls = "bad"
        verdict_title = "PROBLEM FOUND"
        bits = []
        for s in err_spans[:3]:
            bits.append(
                f"{s.get('serviceName') or '?'} › "
                f"{s.get('name') or '?'} "
                f"({fmt_duration_ns(s.get('durationInNanos'))})"
            )
        if error_log_count and not err_spans:
            bits.append(
                f"{error_log_count} error-level log line(s)"
            )
        verdict_body = (
            "Failed at: " + " · ".join(bits)
            if bits else "See error logs below."
        )
    else:
        verdict_cls = "ok"
        verdict_title = "TRANSACTION OK"
        top = slowest[0][0] if slowest else {}
        verdict_body = (
            f"Completed in {fmt_duration_ns(int(total_ms * 1_000_000))} "
            f"across {len(services)} service(s). "
            f"Slowest step: {top.get('serviceName') or '?'} › "
            f"{top.get('name') or '?'} "
            f"({fmt_duration_ns(top.get('durationInNanos'))})."
        )

    # Plain-English reason(s) for the failure, when present.
    reason_html = ""
    if verdict_cls == "bad":
        reasons = journey_failure_reasons(spans, max_reasons=3)
        if reasons:
            reason_html = '<div class="vr">' + "".join(
                '<div class="vr-item"><b>' + esc(b) + "</b> — "
                + esc(m) + "</div>"
                for b, m in reasons
            ) + "</div>"

    # ---- page ----------------------------------------------------
    legend = "".join(
        f'<span class="lg"><i style="background:{service_color(s)}"></i>{esc(s[:24])}</span>'
        for s in services[:14]
    )

    trunc_note = ""
    if total_count > len(spans):
        trunc_note = (
            f'<div class="notice">Showing first {len(spans)} of '
            f'{total_count} spans — narrow the time range for the rest.</div>'
        )

    tick_positions = [0, 25, 50, 75, 100]
    axis = "".join(
        f'<span class="tick" style="left:{p}%">'
        f'{(total_ms * p / 100):.0f} ms</span>'
        for p in tick_positions
    )

    dash_link = (
        f'<a class="btn" href="{html.escape(dash_url, quote=True)}" target="_blank">'
        "Open in Dashboards</a>"
        if dash_url else ""
    )
    log_link = (
        f'<a class="btn" href="{html.escape(log_url, quote=True)}" target="_blank">'
        "Related logs</a>"
        if log_url else ""
    )
    tid_safe = urllib.parse.quote(str(trace_id), safe="")
    export_links = f"""
      <span class="exportwrap">
        <button class="btn ghost" onclick="document.getElementById('exportMenu').classList.toggle('open')">Export &#9662;</button>
        <span class="exportmenu" id="exportMenu">
          <a href="/trace/{tid_safe}?export=spans.csv">Spans CSV</a>
          <a href="/trace/{tid_safe}?export=logs.csv">Logs CSV</a>
          <a href="/trace/{tid_safe}?export=all.json">All data (JSON)</a>
        </span>
      </span>"""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Trace {esc(trace_id[:12])}… — Observability</title>
<style>
  :root {{
    --bg:#f3f5f7; --surface:#fff; --border:#d7dde4;
    --text:#202a35; --muted:#687584; --primary:#1f5f9f;
    --err:#d64545;
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--text);
    font-family:"Segoe UI",Arial,Helvetica,sans-serif; font-size:14px; }}
  .wrap {{ max-width:1500px; margin:0 auto; padding:20px 24px 60px; }}
  .topbar {{ display:flex; align-items:center; gap:14px; flex-wrap:wrap;
    margin-bottom:14px; }}
  h1 {{ font-size:20px; margin:0; }}
  .tid {{ font-family:Consolas,monospace; font-size:12px; color:var(--muted);
    word-break:break-all; }}
  .stats {{ display:flex; gap:10px; flex-wrap:wrap; margin:10px 0 14px; }}
  .stat {{ background:var(--surface); border:1px solid var(--border);
    border-radius:8px; padding:8px 14px; text-align:center; min-width:96px; }}
  .stat b {{ display:block; font-size:17px; color:var(--primary); }}
  .stat span {{ font-size:11px; color:var(--muted); text-transform:uppercase;
    letter-spacing:.4px; }}
  .stat.errstat b {{ color:var(--err); }}
  .links {{ margin-left:auto; display:flex; gap:8px; }}
  .btn {{ background:var(--primary); color:#fff; text-decoration:none;
    padding:8px 14px; border-radius:7px; font-size:13px; }}
  .btn.ghost {{ background:#fff; color:var(--primary); border:1px solid var(--primary); }}
  .exportwrap {{ position:relative; }}
  .exportmenu {{ display:none; position:absolute; right:0; top:calc(100% + 4px);
    background:#fff; border:1px solid var(--border); border-radius:7px;
    box-shadow:0 4px 12px rgba(0,0,0,.12); min-width:150px; z-index:50; }}
  .exportmenu.open {{ display:block; }}
  .exportmenu a {{ display:block; padding:8px 14px; font-size:13px;
    color:var(--text); text-decoration:none; }}
  .exportmenu a:hover {{ background:#eef4fb; }}
  .toolbar {{ display:flex; gap:10px; align-items:center; margin-bottom:10px;
    flex-wrap:wrap; }}
  .toolbar input[type=text] {{ flex:1; min-width:220px; padding:8px 12px;
    border:1px solid var(--border); border-radius:7px; font-size:13px; }}
  .toolbar label {{ font-size:13px; color:var(--muted); display:flex;
    gap:6px; align-items:center; }}
  .axis {{ position:relative; height:22px; margin:0 0 4px 330px;
    border-bottom:1px solid var(--border); font-size:10px; color:var(--muted); }}
  .axis .tick {{ position:absolute; transform:translateX(-50%); white-space:nowrap; }}
  .axis .tick::before {{ content:""; position:absolute; left:50%; top:-4px;
    width:1px; height:6px; background:var(--border); }}
  .trow {{ background:var(--surface); border:1px solid var(--border);
    border-radius:8px; margin-bottom:4px; overflow:hidden; }}
  .trow summary {{ display:grid;
    grid-template-columns:330px minmax(0,1fr) 76px;
    align-items:center; gap:8px; padding:6px 10px; cursor:pointer;
    list-style:none; }}
  .trow summary::-webkit-details-marker {{ display:none; }}
  .trow summary:hover {{ background:#f0f4f9; }}
  .trow[open] summary {{ border-bottom:1px solid var(--border); }}
  .trow.err {{ border-color:#e5b8b8; }}
  .trow.err summary {{ background:#fdf3f3; }}
  .sname {{ display:flex; align-items:center; gap:8px; min-width:0;
    font-size:12.5px; }}
  .svc {{ color:#fff; font-size:10px; font-weight:600; padding:2px 7px;
    border-radius:4px; white-space:nowrap; overflow:hidden;
    text-overflow:ellipsis; max-width:130px; }}
  .spname {{ overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
  .skind {{ font-size:10px; color:var(--muted); text-transform:uppercase; }}
  .track {{ position:relative; height:18px; background:#eef1f5;
    border-radius:4px; overflow:hidden; }}
  .bar {{ position:absolute; top:2px; bottom:2px; border-radius:3px;
    min-width:2px; }}
  .dur {{ font-family:Consolas,monospace; font-size:11.5px; color:var(--muted);
    text-align:right; }}
  .detail {{ padding:12px 16px; background:#fafbfd; }}
  .dgrid {{ display:grid; grid-template-columns:repeat(3,minmax(0,1fr));
    gap:10px; font-size:12px; margin-bottom:8px; }}
  .dgrid b {{ color:var(--muted); font-weight:600; font-size:10px;
    text-transform:uppercase; letter-spacing:.4px; }}
  .events {{ font-size:12px; color:var(--err); margin-bottom:8px; }}
  table.attrs {{ border-collapse:collapse; width:100%; font-size:11.5px; }}
  table.attrs td {{ border:1px solid var(--border); padding:4px 8px;
    vertical-align:top; word-break:break-word; }}
  .ak {{ color:var(--muted); width:38%; background:#f6f8fa; }}
  .av {{ font-family:Consolas,monospace; font-size:11px; }}
  .legend {{ display:flex; gap:12px; flex-wrap:wrap; margin:8px 0 12px;
    font-size:11px; color:var(--muted); }}
  .lg i {{ display:inline-block; width:10px; height:10px;
    border-radius:2px; margin-right:4px; }}
  .notice {{ background:#fff9df; border:1px solid #e8d9a0; color:#6f5908;
    padding:8px 12px; border-radius:7px; margin-bottom:10px; font-size:13px; }}
  .hidden {{ display:none !important; }}
  h2 {{ font-size:16px; margin:26px 0 10px; color:var(--text); }}
  .lrow {{ display:grid; grid-template-columns:110px 130px 70px minmax(0,1fr) 70px;
    gap:8px; align-items:start; background:var(--surface);
    border:1px solid var(--border); border-radius:7px;
    padding:6px 10px; margin-bottom:3px; font-size:12.5px; }}
  .lrow:hover {{ background:#f0f4f9; }}
  .lrow.lerr {{ border-color:#e5b8b8; background:#fdf6f6; }}
  .ltime {{ font-family:Consolas,monospace; font-size:11px; color:var(--muted);
    padding-top:2px; }}
  .lsvc {{ font-size:11px; color:var(--primary); overflow:hidden;
    text-overflow:ellipsis; white-space:nowrap; padding-top:2px; }}
  .llvl {{ color:#fff; font-size:10px; font-weight:700; text-align:center;
    border-radius:4px; padding:2px 4px; }}
  .lmsg {{ font-family:Consolas,monospace; font-size:11.5px;
    word-break:break-word; white-space:pre-wrap; }}
  .lspan {{ font-family:Consolas,monospace; font-size:10px; color:var(--muted);
    text-align:right; padding-top:2px; }}
  .empty {{ color:var(--muted); font-size:13px; padding:14px;
    background:var(--surface); border:1px dashed var(--border);
    border-radius:8px; }}
  .verdict {{ border-radius:10px; padding:14px 18px; margin:0 0 14px;
    border:1px solid; }}
  .verdict.bad {{ background:#fdf0f0; border-color:#e5b8b8; }}
  .verdict.ok {{ background:#eef7f0; border-color:#bfe0c8; }}
  .verdict .vt {{ font-size:13px; font-weight:800; letter-spacing:.6px;
    margin-bottom:4px; }}
  .verdict.bad .vt {{ color:var(--err); }}
  .verdict.ok .vt {{ color:#2e7d32; }}
  .verdict .vb {{ font-size:13.5px; color:var(--text); }}
  .verdict .vr {{ margin-top:8px; }}
  .verdict .vr-item {{ font-size:13px; padding:3px 0;
    color:#5c2b2b; }}
  .verdict.bad .vr-item b {{ color:var(--err); }}
  .howto {{ font-size:12px; color:var(--muted); margin:-6px 0 12px; }}
  @media (max-width:1000px) {{
    .axis {{ display:none; }}
    .trow summary {{ grid-template-columns:200px minmax(0,1fr) 60px; }}
  }}
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <h1>Trace view</h1>
    <span class="tid">{esc(trace_id)}</span>
    <div class="links">
      <a class="btn ghost" href="/">← New search</a>
      {dash_link}
      {log_link}
      {export_links}
    </div>
  </div>

  <div class="stats">
    <div class="stat"><b>{fmt_duration_ns(int(total_ms * 1_000_000))}</b><span>total duration</span></div>
    <div class="stat"><b>{len(spans)}</b><span>spans</span></div>
    <div class="stat"><b>{len(services)}</b><span>services</span></div>
    <div class="stat"><b>{len(logs or [])}</b><span>log lines</span></div>
    <div class="stat{' errstat' if (error_count or error_log_count) else ''}"><b>{error_count + error_log_count}</b><span>errors</span></div>
  </div>

  <div class="verdict {verdict_cls}">
    <div class="vt">{verdict_title}</div>
    <div class="vb">{esc(verdict_body)}</div>
    {reason_html}
  </div>
  <div class="howto">How to read: each bar is one step — left edge = when it started, width = how long it took. Red = error. Click any row for details. Logs below are the app's own messages for this transaction.</div>

  {trunc_note}

  <div class="toolbar">
    <input type="text" id="q" placeholder="Filter spans by service, name or attribute…">
    <label><input type="checkbox" id="errOnly"> Errors only</label>
  </div>

  <div class="legend">{legend}</div>

  <div class="axis">{axis}</div>
  <div id="rows">
    {''.join(row_html)}
  </div>

  <h2>Logs for this transaction ({len(logs or [])})</h2>
  {log_trunc_note}
  <div id="logs">
    {''.join(log_rows_html) if log_rows_html else
     '<div class="empty">No application logs carry this traceId.</div>'}
  </div>
</div>
<script>
(function () {{
  var q = document.getElementById('q');
  var errOnly = document.getElementById('errOnly');
  var rows = document.querySelectorAll('.trow, .lrow');
  function apply() {{
    var needle = q.value.trim().toLowerCase();
    var eo = errOnly.checked;
    rows.forEach(function (r) {{
      var ok = (!needle || r.dataset.text.indexOf(needle) !== -1)
        && (!eo || r.dataset.error === '1');
      r.classList.toggle('hidden', !ok);
    }});
  }}
  q.addEventListener('input', apply);
  errOnly.addEventListener('change', apply);
  document.querySelectorAll('.exportwrap').forEach(function(w) {{
    document.addEventListener('click', function (e) {{
      if (!e.target.closest('.exportwrap')) {{
        w.querySelectorAll('.exportmenu').forEach(function(m) {{
          m.classList.remove('open');
        }});
      }}
    }});
  }});
}})();
</script>
<div style="text-align:center;margin:26px 0 10px;font-size:12px"><a href="/history" style="color:#687584;text-decoration:none">Recent searches</a></div>
</body>
</html>"""


# ---------------------------------------------------------
# HTML
# ---------------------------------------------------------

def page(content="", values=None):
    values = values or {}

    def v(name, default=""):
        return html.escape(
            str(values.get(name, default)),
            quote=True
        )

    mode = values.get("mode", "endpoint")
    selected_time = values.get(
        "time",
        "now-2h"
    )
    selected_duration = str(
        values.get("duration", "0")
    )
    # ------------------------------------------------------
    # Live suggestions
    #
    # These are NOT hard-coded. Every page load reads the
    # current trace data from OpenSearch.
    # ------------------------------------------------------

    try:
        live_services = find_services(
            "",
            "now-7d"
        )
    except Exception:
        live_services = []

    try:
        live_routes = find_routes(
            "",
            "",
            "",
            "",
            "now-7d",
            0
        )
    except Exception:
        live_routes = []

    try:
        live_log_services = find_log_services(
            "",
            "now-7d"
        )
    except Exception:
        live_log_services = []

    try:
        live_http_statuses = find_http_statuses(
            "now-7d"
        )
    except Exception:
        live_http_statuses = []

    service_options_html = "".join(
        '<button type="button" class="suggestion-item" '
        'data-value="'
        + html.escape(str(row.get("key", "")), quote=True)
        + '">'
        '<span class="suggestion-value">'
        + html.escape(str(row.get("key", "")))
        + '</span>'
        '<span class="suggestion-count">'
        + format(int(row.get("doc_count", 0)), ",")
        + ' requests</span>'
        '</button>'
        for row in live_services
        if row.get("key")
    )

    log_service_options_html = "".join(
        '<button type="button" class="suggestion-item" '
        'data-value="'
        + html.escape(str(row.get("key", "")), quote=True)
        + '">'
        '<span class="suggestion-value">'
        + html.escape(str(row.get("key", "")))
        + '</span>'
        '<span class="suggestion-count">'
        + format(int(row.get("doc_count", 0)), ",")
        + ' logs</span>'
        '</button>'
        for row in live_log_services
        if row.get("key")
    )

    status_options_html = "".join(
        '<button type="button" class="suggestion-item" '
        'data-value="'
        + html.escape(str(row.get("key", "")), quote=True)
        + '">'
        '<span class="suggestion-value">'
        + html.escape(str(row.get("key", "")))
        + '</span>'
        '<span class="suggestion-count">'
        + format(int(row.get("doc_count", 0)), ",")
        + ' requests</span>'
        '</button>'
        for row in live_http_statuses
        if row.get("key") is not None
    )

    endpoint_options_html = "".join(
        '<button type="button" class="suggestion-item" '
        'data-value="'
        + html.escape(str(row.get("key", "")), quote=True)
        + '">'
        '<span class="suggestion-value">'
        + html.escape(str(row.get("key", "")))
        + '</span>'
        '<span class="suggestion-count">'
        + format(int(row.get("doc_count", 0)), ",")
        + ' requests</span>'
        '</button>'
        for row in live_routes
        if row.get("key")
    )

    def opt(current, value, text):
        sel = (
            " selected"
            if str(current) == str(value)
            else ""
        )

        return (
            f'<option value="{value}"{sel}>'
            f'{text}</option>'
        )

    return f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>{html.escape(ENVIRONMENT_LABEL)} Developer Observability Search</title>
<meta name="viewport" content="width=device-width,initial-scale=1">

<style>
:root {{
    --bg:#f3f5f7;
    --surface:#ffffff;
    --surface-soft:#f8f9fb;
    --border:#d7dde4;
    --border-strong:#bbc4ce;
    --text:#202a35;
    --muted:#687584;
    --label:#374554;
    --primary:#1f5f9f;
    --primary-hover:#194e82;
    --focus:rgba(31,95,159,.15);
    --danger-bg:#fff5f5;
    --danger-border:#dcb9b9;
    --danger-text:#842828;
}}

* {{
    box-sizing:border-box;
}}

html {{
    background:var(--bg);
}}

body {{
    margin:0;
    min-height:100vh;
    background:var(--bg);
    color:var(--text);
    font-family:"Segoe UI",Arial,Helvetica,sans-serif;
    font-size:14px;
    line-height:1.45;
}}

.wrap {{
    width:min(1180px,calc(100% - 40px));
    margin:0 auto;
    padding:32px 0;
}}

.card {{
    background:var(--surface);
    border:1px solid var(--border);
}}

.topbar {{
    display:flex;
    justify-content:space-between;
    align-items:flex-start;
    gap:28px;
    padding:24px 28px 21px;
    border-bottom:1px solid var(--border);
}}

.identity {{
    min-width:0;
}}

.eyebrow {{
    display:flex;
    align-items:center;
    gap:10px;
    margin-bottom:7px;
    font-size:11px;
    font-weight:700;
    letter-spacing:.09em;
}}

.brand {{
    color:var(--muted);
}}

.env {{
    display:inline-flex;
    align-items:center;
    justify-content:center;
    height:21px;
    padding:0 7px;
    border:1px solid #b99c36;
    background:#fff9df;
    color:#6f5908;
    font-size:10px;
    font-weight:700;
    letter-spacing:.06em;
}}

h1 {{
    margin:0;
    font-size:23px;
    line-height:1.25;
    font-weight:650;
    letter-spacing:-.02em;
}}

.subtitle {{
    max-width:760px;
    margin-top:6px;
    color:var(--muted);
    font-size:13px;
}}

.top-actions {{
    display:flex;
    align-items:center;
    gap:8px;
}}

.refreshIcon {{
    display:inline-flex;
    align-items:center;
    justify-content:center;
    width:36px;
    height:36px;
    padding:0;
    border:1px solid var(--border-strong);
    border-radius:3px;
    background:var(--surface);
    color:var(--text);
    cursor:pointer;
}}

.refreshIcon:hover {{
    background:var(--surface-soft);
    color:var(--primary);
}}

.refreshIcon:active svg {{
    transform:rotate(45deg);
}}

.refreshIcon svg {{
    transition:transform .12s ease;
}}

.theme {{
    flex:none;
    min-height:36px;
    padding:7px 12px;
    border:1px solid var(--border-strong);
    border-radius:3px;
    background:var(--surface);
    color:var(--text);
    font:inherit;
    font-weight:600;
    cursor:pointer;
}}

.theme:hover {{
    background:var(--surface-soft);
}}

.actwrap {{ position:relative; flex:none; }}
.actbtn {{
    display:inline-flex; align-items:center; gap:6px;
}}
.actmenu {{
    display:none; position:absolute; right:0; top:calc(100% + 6px);
    min-width:170px; background:var(--surface);
    border:1px solid var(--border-strong); border-radius:6px;
    box-shadow:0 6px 20px rgba(16,24,32,.14); z-index:60;
    padding:5px 0;
}}
.actmenu.open {{ display:block; }}
.actmenu a {{
    display:block; padding:8px 16px; font-size:13px; font-weight:600;
    color:var(--text); text-decoration:none;
}}
.actmenu a:hover {{ background:var(--surface-soft); }}
.actmenu .actlabel {{
    display:block; padding:7px 16px 3px; font-size:10.5px;
    font-weight:700; letter-spacing:.6px; color:var(--muted);
    text-transform:uppercase;
}}

.modebar {{
    display:flex;
    align-items:flex-end;
    gap:2px;
    padding:0 28px;
    border-bottom:1px solid var(--border);
    background:var(--surface-soft);
}}

.modebtn {{
    appearance:none;
    min-width:145px;
    margin-bottom:-1px;
    padding:14px 16px 12px;
    border:0;
    border-bottom:2px solid transparent;
    border-radius:0;
    background:transparent;
    color:var(--muted);
    font:inherit;
    font-weight:600;
    cursor:pointer;
}}

.modebtn:hover {{
    background:transparent;
    color:var(--text);
}}

.modebtn.active {{
    background:transparent;
    color:var(--primary);
    border-bottom-color:var(--primary);
}}

form {{
    padding:27px 28px 28px;
}}

label {{
    display:block;
    margin-bottom:6px;
    color:var(--label);
    font-size:12px;
    font-weight:650;
}}

input,
select {{
    width:100%;
    height:40px;
    padding:8px 10px;
    border:1px solid var(--border-strong);
    border-radius:3px;
    background:var(--surface);
    color:var(--text);
    font:inherit;
    outline:none;
}}

input:hover,
select:hover {{
    border-color:#a7b2bd;
}}

input:focus,
select:focus {{
    border-color:var(--primary);
    box-shadow:0 0 0 3px var(--focus);
}}

input::placeholder {{
    color:#929da8;
}}

.input-shell {{
    position:relative;
    width:100%;
    min-width:0;
}}

.phone-input .input-shell {{
    flex:1;
}}

.input-shell input {{
    padding-right:32px;
}}

.field-clear {{
    position:absolute;
    top:50%;
    right:7px;
    transform:translateY(-50%);
    display:none;
    align-items:center;
    justify-content:center;
    width:23px;
    height:23px;
    padding:0;
    border:0;
    border-radius:50%;
    background:transparent;
    color:var(--muted);
    font-family:Arial,sans-serif;
    font-size:18px;
    line-height:1;
    cursor:pointer;
}}

.field-clear.visible {{
    display:flex;
}}

.field-clear:hover {{
    background:var(--surface-soft);
    color:var(--text);
}}

.phone-input {{
    display:flex;
    width:100%;
}}

.phone-prefix {{
    display:flex;
    align-items:center;
    justify-content:center;
    min-width:54px;
    height:40px;
    padding:0 10px;
    border:1px solid var(--border-strong);
    border-right:0;
    border-radius:3px 0 0 3px;
    background:var(--surface-soft);
    color:var(--muted);
    font-weight:650;
}}

.phone-input input {{
    border-radius:0 3px 3px 0;
}}

.phone-input input:focus {{
    position:relative;
    z-index:1;
}}

.endpoint-input {{
    height:43px;
    font-family:Consolas,"Liberation Mono",monospace;
    font-size:13px;
}}

.grid {{
    display:grid;
    grid-template-columns:repeat(3,minmax(0,1fr));
    gap:18px 20px;
    margin-top:20px;
}}

.simple {{
    max-width:none;
}}

.simple > label,
.simple > input {{
    max-width:760px;
}}

.simple input {{
    font-family:inherit;
    font-size:14px;
}}

.levelrow {{
    max-width:none;
    margin-top:20px;
}}

.custom-time {{
    grid-template-columns:repeat(2,minmax(0,1fr));
    gap:18px 20px;
    margin-top:20px;
    padding:16px;
    border:1px solid var(--border);
    background:var(--surface-soft);
}}

.custom-time input {{
    font-variant-numeric:tabular-nums;
}}

.hint {{
    margin-top:6px;
    color:var(--muted);
    font-size:12px;
}}

.actions {{
    display:flex;
    justify-content:flex-end;
    gap:9px;
    margin-top:28px;
    padding-top:20px;
    border-top:1px solid var(--border);
}}

.actions button {{
    min-width:104px;
    min-height:40px;
    padding:8px 17px;
    border-radius:3px;
    font:inherit;
    font-weight:650;
    cursor:pointer;
}}

.actions button[type="submit"] {{
    border:1px solid var(--primary);
    background:var(--primary);
    color:#fff;
}}

.actions button[type="submit"]:hover {{
    background:var(--primary-hover);
    border-color:var(--primary-hover);
}}

.resetButton {{
    border:1px solid var(--border-strong);
    background:var(--surface);
    color:var(--text);
}}

.resetButton:hover {{
    background:var(--surface-soft);
}}

.suggest-wrap {{
    position:relative;
}}

.suggestion-panel {{
    position:absolute;
    top:calc(100% + 4px);
    left:0;
    right:0;
    z-index:5000;
    max-height:280px;
    overflow-y:auto;
    overflow-x:hidden;
    border:1px solid var(--border-strong);
    background:var(--surface);
    box-shadow:0 5px 14px rgba(24,33,43,.12);
}}

.suggestion-item {{
    width:100%;
    display:flex;
    align-items:center;
    justify-content:space-between;
    gap:16px;
    padding:9px 11px;
    border:0;
    border-bottom:1px solid var(--border);
    border-radius:0;
    background:var(--surface);
    color:var(--text);
    text-align:left;
    cursor:pointer;
}}

.suggestion-item:last-child {{
    border-bottom:0;
}}

.suggestion-item:hover {{
    background:var(--surface-soft);
}}

.suggestion-value {{
    min-width:0;
    overflow:hidden;
    text-overflow:ellipsis;
    white-space:nowrap;
    font-family:Consolas,"Liberation Mono",monospace;
    font-size:12px;
}}

.suggestion-count {{
    flex:none;
    color:var(--muted);
    font-size:11px;
}}

.result {{
    margin:0 28px 28px;
    padding-top:20px;
    border-top:1px solid var(--border);
}}

.route {{
    display:grid;
    grid-template-columns:minmax(0,1fr) auto auto;
    gap:14px;
    align-items:center;
    margin-top:8px;
    padding:10px 12px;
    border:1px solid var(--border);
}}

.route code {{
    min-width:0;
    overflow:hidden;
    text-overflow:ellipsis;
    white-space:nowrap;
}}

.route .button {{
    display:inline-flex;
    align-items:center;
    justify-content:center;
    min-height:34px;
    padding:6px 12px;
    border:1px solid var(--primary);
    border-radius:3px;
    background:var(--primary);
    color:#fff;
    font-size:13px;
    font-weight:600;
    text-decoration:none;
}}

.error {{
    margin:0 28px 28px;
    padding:11px 13px;
    border:1px solid var(--danger-border);
    border-radius:3px;
    background:var(--danger-bg);
    color:var(--danger-text);
}}

.hidden {{
    display:none !important;
}}

.footer {{
    padding:14px 0 4px;
    color:var(--muted);
    font-size:11px;
    text-align:center;
    letter-spacing:.01em;
}}


/* Dark mode */

body.dark {{
    --bg:#11161c;
    --surface:#181e25;
    --surface-soft:#141a20;
    --border:#303944;
    --border-strong:#46515e;
    --text:#e3e8ee;
    --muted:#9ca7b3;
    --label:#cbd3dc;
    --primary:#72aef0;
    --primary-hover:#5e9bdf;
    --focus:rgba(114,174,240,.15);
    --danger-bg:#29191b;
    --danger-border:#704046;
    --danger-text:#efb8bd;
}}

body.dark .env {{
    border-color:#756c36;
    background:#2b291b;
    color:#dfd078;
}}

body.dark .actions button[type="submit"] {{
    color:#0e1822;
}}


@media(max-width:850px) {{
    .wrap {{
        width:min(100% - 20px,1180px);
        margin:0 auto;
        padding:10px 0;
    }}

    .topbar {{
        flex-direction:column;
        gap:15px;
        padding:20px;
    }}

    .modebar {{
        padding:0 10px;
        overflow-x:auto;
    }}

    .modebtn {{
        min-width:max-content;
        white-space:nowrap;
    }}

    form {{
        padding:20px;
    }}

    .grid {{
        grid-template-columns:1fr;
    }}

    .actions {{
        flex-direction:column-reverse;
    }}

    .actions button {{
        width:100%;
    }}

    .route {{
        grid-template-columns:1fr;
    }}

    .result,
    .error {{
        margin-left:20px;
        margin-right:20px;
    }}
}}

/* ---- visual polish 2026-11-30 ---- 
.card {{
    box-shadow:0 1px 2px rgba(16,24,32,.05),0 8px 28px rgba(16,24,32,.06);
    border-radius:6px;
    overflow:hidden;
}}

.wrap {{
    padding:36px 0 48px;
}}

.topbar {{
    padding:26px 30px 22px;
}}

h1 {{
    letter-spacing:-.01em;
}}

.subtitle {{
    margin-top:5px;
}}

.modebtn {{
    transition:color .15s ease, background .15s ease;
}}

.modebtn.active {{
    font-weight:700;
}}

input,
select {{
    transition:border-color .15s ease, box-shadow .15s ease;
}}

.actions button {{
    transition:background .15s ease, border-color .15s ease, box-shadow .15s ease, transform .05s ease;
}}

.actions button[type="submit"] {{
    box-shadow:0 1px 2px rgba(16,24,32,.18);
}}

.actions button[type="submit"]:hover {{
    box-shadow:0 2px 6px rgba(16,24,32,.22);
}}

.actions button[type="submit"]:active {{
    transform:translateY(1px);
    box-shadow:none;
}}

.resetButton:hover {{
    border-color:var(--border-strong);
}}

.footer {{
    padding:18px 0 10px;
}}

/* dark-mode shadow softening 
body.dark .card {{
    box-shadow:0 1px 2px rgba(0,0,0,.3),0 8px 28px rgba(0,0,0,.35);
}}

body.dark .actions button[type="submit"] {{
    box-shadow:0 1px 2px rgba(0,0,0,.4);
}}

</style>
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'><circle cx='10.5' cy='10.5' r='6.5' fill='none' stroke='%231f5f9f' stroke-width='2'/><line x1='15.5' y1='15.5' x2='21' y2='21' stroke='%231f5f9f' stroke-width='2' stroke-linecap='round'/></svg>">
</head>

<body>

<div class="wrap">
<div class="card">

<div class="topbar">

<div class="identity">
<div class="eyebrow">
<span class="brand">ENVIRONMENT</span>
<span class="env">{html.escape(ENVIRONMENT_LABEL)}</span>
</div>

<h1>Developer Observability Search</h1>

<div class="subtitle">
Search application traces and centralized logs using
operational and transaction identifiers.
</div>
</div>

<div class="top-actions">

<button
    type="button"
    class="refreshIcon"
    id="pageRefresh"
    title="Refresh live data"
    aria-label="Refresh live data">
<svg
    viewBox="0 0 24 24"
    width="17"
    height="17"
    aria-hidden="true">
<path
    d="M20 6v5h-5M4 18v-5h5M6.1 9A7 7 0 0 1 18 6.5L20 11M4 13l2 4.5A7 7 0 0 0 17.9 15"
    fill="none"
    stroke="currentColor"
    stroke-width="1.8"
    stroke-linecap="round"
    stroke-linejoin="round"/>
</svg>
</button>

<button
    type="button"
    class="theme"
    id="themeToggle">
Dark mode
</button>

<a
    class="theme"
    href="/help"
    style="text-decoration:none">
Help
</a>

<a
    class="theme"
    href="/app/dashboards"
    style="text-decoration:none">
Dashboards →
</a>

</div>

</div>

<div class="modebar">

<button
    type="button"
    class="modebtn"
    data-mode="endpoint">
Endpoint Search
</button>

<button
    type="button"
    class="modebtn"
    data-mode="trace">
Trace Search
</button>

<button
    type="button"
    class="modebtn"
    data-mode="log">
Log Search
</button>

</div>

<form
    method="GET"
    action="/search"
    id="searchForm">

<input
    type="hidden"
    name="mode"
    id="modeInput"
    value="{html.escape(mode)}">

<div id="endpointMode">

<label>Endpoint / Route</label>

<div class="suggest-wrap">

<input
    id="endpointInput"
    class="endpoint-input"
    name="endpoint"
    value="{v("endpoint")}"
    placeholder="/api/v1/transferhub/internal"
    autocomplete="off"
    spellcheck="false">

<div
    id="endpointSuggestions"
    class="suggestion-panel hidden">
{endpoint_options_html}
</div>

</div>

<div class="hint">
Start typing a partial route such as /internal.
Suggestions come from real {html.escape(ENVIRONMENT_LABEL)} trace data.
</div>

<div class="grid">

<div>
<label>Service</label>

<div class="suggest-wrap">

<input
    id="serviceInput"
    name="service"
    value="{v("service")}"
    placeholder="Any service"
    autocomplete="off">

<div
    id="serviceSuggestions"
    class="suggestion-panel hidden">
{service_options_html}
</div>

</div>

</div>

<div>
<label>Method</label>
<select
    id="methodInput"
    name="method">

{opt(values.get("method",""), "", "Any")}
{opt(values.get("method",""), "GET", "GET")}
{opt(values.get("method",""), "POST", "POST")}
{opt(values.get("method",""), "PUT", "PUT")}
{opt(values.get("method",""), "PATCH", "PATCH")}
{opt(values.get("method",""), "DELETE", "DELETE")}

</select>
</div>

<div>
<label>HTTP Status</label>

<div class="suggest-wrap">

<input
    id="statusInput"
    name="status"
    value="{v("status")}"
    placeholder="Any"
    inputmode="numeric"
    maxlength="3"
    pattern="[0-9]{{3}}"
    autocomplete="off">

<div
    id="statusSuggestions"
    class="suggestion-panel hidden">
{status_options_html}
</div>

</div>

</div>

<div>
<label>Time Range</label>
<select
    id="timeInput"
    name="time">

{opt(selected_time,"now-15m","Last 15 minutes")}
{opt(selected_time,"now-30m","Last 30 minutes")}
{opt(selected_time,"now-1h","Last 1 hour")}
{opt(selected_time,"now-2h","Last 2 hours")}
{opt(selected_time,"now-6h","Last 6 hours")}
{opt(selected_time,"now-12h","Last 12 hours")}
{opt(selected_time,"now-24h","Last 24 hours")}
{opt(selected_time,"now-2d","Last 2 days")}
{opt(selected_time,"now-3d","Last 3 days")}
{opt(selected_time,"now-5d","Last 5 days")}
{opt(selected_time,"now-7d","Last 7 days")}
{opt(selected_time,"custom","Custom range")}

</select>
</div>

<div>
<label>Minimum Duration</label>
<select
    id="durationInput"
    name="duration">

{opt(selected_duration,"0","Any")}
{opt(selected_duration,"500000000","> 500 ms")}
{opt(selected_duration,"XXXXXXXXXX","> 1 s")}
{opt(selected_duration,"XXXXXXXXXX","> 3 s")}
{opt(selected_duration,"XXXXXXXXXX","> 5 s")}
{opt(selected_duration,"XXXXXXXXXX","> 10 s")}
{opt(selected_duration,"XXXXXXXXXX","> 30 s")}

</select>
</div>

<div>
<label>Account Number</label>
<input
    name="account"
    value="{v("account")}"
    placeholder="Account number"
    inputmode="numeric"
    pattern="[0-9]*"
    autocomplete="off"
    spellcheck="false">
</div>

<div>
<label>Phone Number / MSISDN</label>
<div class="phone-input">
<span class="phone-prefix">251</span>
<input
    name="phone"
    value="{v("phone")}"
    placeholder="912345678 or 2519XXXXXXX"
    inputmode="numeric"
    maxlength="15"
    pattern="[0-9+]{{9,15}}"
    autocomplete="off"
    spellcheck="false">
</div>
</div>

</div>

<div
    id="endpointCustomTime"
    class="custom-time"
    style="display:none;">

<div>
<label>From</label>
<input
    type="datetime-local"
    name="time_custom_from"
    value="{v("time_custom_from")}"
    step="60">
</div>

<div>
<label>To</label>
<input
    type="datetime-local"
    name="time_custom_to"
    value="{v("time_custom_to")}"
    step="60">
</div>

</div>

</div>


<div
    id="traceMode"
    class="hidden simple">

<label>Trace ID</label>

<input
    name="trace"
    value="{v("trace")}"
    maxlength="32"
    pattern="[0-9a-fA-F]{{32}}"
    placeholder="32-character Trace ID"
    autocomplete="off"
    spellcheck="false">

<div class="hint">
The trace time window is selected automatically
from the trace timestamp.
</div>

</div>


<div
    id="logMode"
    class="hidden simple">

<div class="grid">

<div>
<label>Service</label>

<div class="suggest-wrap">

<input
    id="logServiceInput"
    name="log_service"
    value="{v("log_service")}"
    placeholder="Any service"
    autocomplete="off">

<div
    id="logServiceSuggestions"
    class="suggestion-panel hidden">
{log_service_options_html}
</div>

</div>

</div>

<div>
<label>Log Level</label>
<select name="log_level">

{opt(values.get("log_level",""),"","Any")}
{opt(values.get("log_level",""),"ERROR","ERROR")}
{opt(values.get("log_level",""),"WARN","WARN")}
{opt(values.get("log_level",""),"INFO","INFO")}
{opt(values.get("log_level",""),"DEBUG","DEBUG")}
{opt(values.get("log_level",""),"TRACE","TRACE")}

</select>
</div>

<div>
<label>Trace ID</label>
<input
    name="log_trace"
    value="{v("log_trace")}"
    maxlength="32"
    pattern="[0-9a-fA-F]{{32}}"
    placeholder="Optional Trace ID"
    autocomplete="off"
    spellcheck="false">
</div>

<div>
<label>Phone Number / MSISDN</label>
<div class="phone-input">
<span class="phone-prefix">251</span>
<input
    name="log_phone"
    value="{v("log_phone")}"
    placeholder="912345678 or 2519XXXXXXX"
    inputmode="numeric"
    maxlength="15"
    pattern="[0-9+]{{9,15}}"
    autocomplete="off"
    spellcheck="false">
</div>
</div>

<div>
<label>Account Number</label>
<input
    name="log_account"
    value="{v("log_account")}"
    placeholder="Account number"
    inputmode="numeric"
    pattern="[0-9]*"
    autocomplete="off"
    spellcheck="false">
</div>

<div>
<label>Time Range</label>
<select
    id="logTimeInput"
    name="log_time">

{opt(values.get("log_time","now-2h"),"now-15m","Last 15 minutes")}
{opt(values.get("log_time","now-2h"),"now-30m","Last 30 minutes")}
{opt(values.get("log_time","now-2h"),"now-1h","Last 1 hour")}
{opt(values.get("log_time","now-2h"),"now-2h","Last 2 hours")}
{opt(values.get("log_time","now-2h"),"now-6h","Last 6 hours")}
{opt(values.get("log_time","now-2h"),"now-12h","Last 12 hours")}
{opt(values.get("log_time","now-2h"),"now-24h","Last 24 hours")}
{opt(values.get("log_time","now-2h"),"now-2d","Last 2 days")}
{opt(values.get("log_time","now-2h"),"now-3d","Last 3 days")}
{opt(values.get("log_time","now-2h"),"now-5d","Last 5 days")}
{opt(values.get("log_time","now-2h"),"now-7d","Last 7 days")}
{opt(values.get("log_time","now-2h"),"custom","Custom range")}

</select>
</div>

</div>

<div
    id="logCustomTime"
    class="custom-time"
    style="display:none;">

<div>
<label>From</label>
<input
    type="datetime-local"
    name="log_time_custom_from"
    value="{v("log_time_custom_from")}"
    step="60">
</div>

<div>
<label>To</label>
<input
    type="datetime-local"
    name="log_time_custom_to"
    value="{v("log_time_custom_to")}"
    step="60">
</div>

</div>

<div class="levelrow">
<label>Message contains</label>
<input
    name="log_message"
    value="{v("log_message")}"
    placeholder="timeout, exception, connection refused...">
</div>

<div class="hint">
All fields are optional. Results open in this app — use
"Open in Dashboards" on the results page for the raw explorer.
</div>

</div>


<div class="actions">

<button type="submit">
Search
</button>

<button
    type="button"
    id="resetButton"
    class="resetButton">
Reset
</button>

</div>

</form>

<div id="searchMessage">
{content}
</div>

</div>

<div class="footer">
© {CURRENT_YEAR} · {html.escape(ENVIRONMENT_LABEL)} Developer Observability Search · Developed by nhxttx
</div>

</div>


<script>
(function() {{

    const modeInput =
        document.getElementById("modeInput");

    const sections = {{
        endpoint:
            document.getElementById("endpointMode"),
        trace:
            document.getElementById("traceMode"),
        log:
            document.getElementById("logMode")
    }};

    const buttons =
        document.querySelectorAll(".modebtn");

    function setMode(mode) {{

        if (!sections[mode]) {{
            mode = "endpoint";
        }}

        modeInput.value = mode;

        Object.keys(sections).forEach(function(k) {{

            const inactive =
                k !== mode;

            sections[k].classList.toggle(
                "hidden",
                inactive
            );

            sections[k]
                .querySelectorAll(
                    "input, select, textarea"
                )
                .forEach(function(field) {{
                    field.disabled =
                        inactive;
                }});

        }});

        buttons.forEach(function(btn) {{
            btn.classList.toggle(
                "active",
                btn.dataset.mode === mode
            );
        }});
    }}

    buttons.forEach(function(btn) {{
        btn.addEventListener(
            "click",
            function() {{
                setMode(btn.dataset.mode);
            }}
        );
    }});

    setMode(modeInput.value);

    const resetButton =
        document.getElementById("resetButton");

    if (resetButton) {{
        resetButton.addEventListener(
            "click",
            function() {{

                const form =
                    document.getElementById("searchForm");

                if (!form) return;

                /*
                 * Clear text inputs without reloading.
                 * Keep the currently selected search tab.
                 */
                form
                    .querySelectorAll(
                        'input:not([type="hidden"])'
                    )
                    .forEach(function(input) {{
                        input.value = "";

                        input.dispatchEvent(
                            new Event(
                                "input",
                                {{ bubbles:true }}
                            )
                        );
                    }});

                /*
                 * Restore useful defaults.
                 */
                const defaults = {{
                    method:"",
                    status:"",
                    time:"now-2h",
                    duration:"0",
                    log_level:"",
                    log_time:"now-2h"
                }};

                Object.keys(defaults)
                    .forEach(function(name) {{

                        const field =
                            form.elements[name];

                        if (field) {{
                            field.value =
                                defaults[name];
                        }}
                    }});

                /*
                 * Close all open suggestion panels.
                 */
                document
                    .querySelectorAll(
                        ".suggestion-panel"
                    )
                    .forEach(function(panel) {{
                        panel.classList.add(
                            "hidden"
                        );
                    }});

                /*
                 * Remove any inline error/result message.
                 */
                const message =
                    document.getElementById(
                        "searchMessage"
                    );

                if (message) {{
                    message.innerHTML = "";
                }}

                /*
                 * Return focus to the most relevant field
                 * for the active search mode.
                 */
                const currentMode =
                    modeInput.value;

                const focusTargets = {{
                    endpoint:"endpointInput",
                    trace:null,
                    log:"logServiceInput"
                }};

                const targetId =
                    focusTargets[currentMode];

                if (targetId) {{
                    const target =
                        document.getElementById(
                            targetId
                        );

                    if (target) {{
                        target.focus();
                    }}
                }}
            }}
        );
    }}


    /*
     * Header refresh:
     * actually reload the page so the live endpoint,
     * service and HTTP-status suggestions are refreshed
     * from OpenSearch.
     */
    const pageRefresh =
        document.getElementById("pageRefresh");

    if (pageRefresh) {{
        pageRefresh.addEventListener(
            "click",
            function() {{
                window.location.reload();
            }}
        );
    }}



    /*
     * Add an individual clear button to every editable
     * text input. No HTML duplication is needed.
     */
    const form =
        document.getElementById("searchForm");

    if (form) {{

        form
            .querySelectorAll(
                'input:not([type="hidden"])'
            )
            .forEach(function(input) {{

                /*
                 * Avoid wrapping anything twice.
                 */
                if (
                    input.parentElement
                    && input.parentElement
                        .classList
                        .contains("input-shell")
                ) {{
                    return;
                }}

                const shell =
                    document.createElement("div");

                shell.className =
                    "input-shell";

                input.parentNode.insertBefore(
                    shell,
                    input
                );

                shell.appendChild(input);

                const clear =
                    document.createElement(
                        "button"
                    );

                clear.type = "button";
                clear.className = "field-clear";
                clear.title = "Clear field";
                clear.setAttribute(
                    "aria-label",
                    "Clear field"
                );
                clear.textContent = "×";

                shell.appendChild(clear);

                function syncClear() {{
                    clear.classList.toggle(
                        "visible",
                        input.value.length > 0
                    );
                }}

                clear.addEventListener(
                    "click",
                    function() {{
                        input.value = "";

                        input.dispatchEvent(
                            new Event(
                                "input",
                                {{ bubbles:true }}
                            )
                        );

                        input.focus();
                        syncClear();
                    }}
                );

                input.addEventListener(
                    "input",
                    syncClear
                );

                syncClear();
            }});
    }}

}})();
</script>


<script>
(function() {{

    const endpoint =
        document.getElementById("endpointInput");

    const service =
        document.getElementById("serviceInput");

    const endpointPanel =
        document.getElementById("endpointSuggestions");

    const servicePanel =
        document.getElementById("serviceSuggestions");


    function filterPanel(input, panel, minChars) {{

        const text =
            input.value
            .trim()
            .toLowerCase();

        if (text.length < minChars) {{
            panel.classList.add("hidden");
            return;
        }}

        let visible = 0;

        panel
            .querySelectorAll(".suggestion-item")
            .forEach(function(item) {{

                const value =
                    item.dataset.value
                    .toLowerCase();

                const match =
                    value.includes(text);

                item.style.display =
                    match && visible < 12
                    ? "flex"
                    : "none";

                if (match) {{
                    visible++;
                }}

            }});

        panel.classList.toggle(
            "hidden",
            visible === 0
        );
    }}


    function choose(panel, input) {{

        panel.addEventListener(
            "click",
            function(e) {{

                const item =
                    e.target.closest(
                        ".suggestion-item"
                    );

                if (!item) return;

                input.value =
                    item.dataset.value;

                panel.classList.add(
                    "hidden"
                );

            }}
        );

    }}


    endpoint.addEventListener(
        "input",
        function() {{
            filterPanel(
                endpoint,
                endpointPanel,
                2
            );
        }}
    );


    endpoint.addEventListener(
        "focus",
        function() {{
            filterPanel(
                endpoint,
                endpointPanel,
                2
            );
        }}
    );


    service.addEventListener(
        "input",
        function() {{
            filterPanel(
                service,
                servicePanel,
                1
            );
        }}
    );


    service.addEventListener(
        "focus",
        function() {{

            /*
             * Empty service field shows the first
             * few current services.
             */
            if (
                service.value.trim().length === 0
            ) {{

                let shown = 0;

                servicePanel
                    .querySelectorAll(
                        ".suggestion-item"
                    )
                    .forEach(function(item) {{

                        item.style.display =
                            shown < 12
                            ? "flex"
                            : "none";

                        shown++;

                    }});

                servicePanel.classList.remove(
                    "hidden"
                );

            }} else {{

                filterPanel(
                    service,
                    servicePanel,
                    1
                );

            }}

        }}
    );


    choose(
        endpointPanel,
        endpoint
    );

    choose(
        servicePanel,
        service
    );


    document.addEventListener(
        "click",
        function(e) {{

            if (
                e.target !== endpoint
                &&
                !endpointPanel.contains(e.target)
            ) {{
                endpointPanel.classList.add(
                    "hidden"
                );
            }}

            if (
                e.target !== service
                &&
                !servicePanel.contains(e.target)
            ) {{
                servicePanel.classList.add(
                    "hidden"
                );
            }}

        }}
    );


    document.addEventListener(
        "keydown",
        function(e) {{

            if (e.key === "Escape") {{
                endpointPanel.classList.add(
                    "hidden"
                );

                servicePanel.classList.add(
                    "hidden"
                );
            }}

        }}
    );

}})();
</script>


<script>
(function() {{

    const form =
        document.getElementById("searchForm");

    const messageBox =
        document.getElementById("searchMessage");

    if (!form || !messageBox) return;

    let errorTimer = null;


    function clearMessage() {{

        if (errorTimer) {{
            clearTimeout(errorTimer);
            errorTimer = null;
        }}

        messageBox.innerHTML = "";

    }}


    function showError(message) {{

        clearMessage();

        const box =
            document.createElement("div");

        box.className = "error";
        box.textContent = message;

        messageBox.appendChild(box);

        /*
         * Do not leave stale errors sitting on the page.
         */
        errorTimer =
            setTimeout(
                clearMessage,
                5000
            );

    }}


    /*
     * Any change means the user has started a new search.
     * Remove the previous error immediately.
     */
    form.querySelectorAll(
        "input, select"
    ).forEach(function(field) {{

        field.addEventListener(
            "input",
            clearMessage
        );

        field.addEventListener(
            "change",
            clearMessage
        );

    }});


    document.querySelectorAll(
        ".modebtn"
    ).forEach(function(button) {{

        button.addEventListener(
            "click",
            clearMessage
        );

    }});


    form.addEventListener(
        "submit",
        async function(e) {{

            e.preventDefault();

            clearMessage();

            const submitButton =
                form.querySelector(
                    'button[type="submit"]'
                );

            const originalText =
                submitButton.textContent;

            /*
             * Open/reuse the result tab while we are still
             * inside the actual user click event.
             *
             * This avoids browser popup blocking after await().
             *
             * The fixed name means repeated searches reuse
             * ONE result tab instead of creating endless tabs.
             */
            const resultWindow =
                window.open(
                    "about:blank",
                    "acmeDeveloperSearchResult"
                );

            if (!resultWindow) {{

                showError(
                    "The browser blocked the OpenSearch tab. "
                    + "Allow pop-ups for localhost:8088."
                );

                return;

            }}

            try {{

                resultWindow.document.title =
                    "Searching...";

                resultWindow.document.body.innerHTML =
                    '<div style="font-family:Arial,sans-serif;'
                    + 'padding:40px">'
                    + '<h3>Searching...</h3>'
                    + '<p>Preparing OpenSearch investigation view.</p>'
                    + '</div>';

            }} catch (ignore) {{
            }}


            submitButton.disabled = true;
            submitButton.textContent =
                "Searching...";


            try {{

                const params =
                    new URLSearchParams(
                        new FormData(form)
                    );

                const response =
                    await fetch(
                        "/search?"
                        + params.toString(),
                        {{
                            method: "GET",
                            headers: {{
                                "X-Requested-With":
                                    "DeveloperSearch"
                            }},
                            cache: "no-store"
                        }}
                    );

                let data;

                try {{

                    data =
                        await response.json();

                }} catch (err) {{

                    throw new Error(
                        "Invalid response from search service."
                    );

                }}


                if (
                    response.ok
                    && data.ok
                    && data.url
                ) {{

                    /*
                     * Successful search:
                     * send the reusable tab to Dashboards.
                     */
                    resultWindow.location.replace(
                        data.url
                    );

                    clearMessage();

                }} else {{

                    /*
                     * Search error:
                     * do NOT leave another tab behind.
                     */
                    try {{
                        resultWindow.close();
                    }} catch (ignore) {{
                    }}

                    showError(
                        data.error
                        || "No matching results were found."
                    );

                }}


            }} catch (err) {{

                try {{
                    resultWindow.close();
                }} catch (ignore) {{
                }}

                showError(
                    err.message
                    || "Search failed."
                );


            }} finally {{

                submitButton.disabled = false;
                submitButton.textContent =
                    originalText;

            }}

        }}
    );

}})();
</script>


<script>
(function() {{

    const key =
        "acme-dev-search-theme";

    const btn =
        document.getElementById(
            "themeToggle"
        );

    function apply(theme) {{

        const dark =
            theme === "dark";

        document.body.classList.toggle(
            "dark",
            dark
        );

        btn.textContent =
            dark
            ? "Light mode"
            : "Dark mode";
    }}

    let theme =
        localStorage.getItem(key);

    if (!theme) {{

        theme =
            window.matchMedia(
                "(prefers-color-scheme: dark)"
            ).matches
            ? "dark"
            : "light";

    }}

    apply(theme);

    btn.addEventListener(
        "click",
        function() {{

            theme =
                document.body.classList
                .contains("dark")
                ? "light"
                : "dark";

            localStorage.setItem(
                key,
                theme
            );

            apply(theme);

        }}
    );

}})();
</script>


<script>
(function() {{

    const input =
        document.getElementById("logServiceInput");

    const panel =
        document.getElementById("logServiceSuggestions");

    if (!input || !panel) {{
        return;
    }}


    function filterLogServices(showEmpty) {{

        const text =
            input.value
            .trim()
            .toLowerCase();

        if (!showEmpty && text.length < 1) {{
            panel.classList.add("hidden");
            return;
        }}

        let visible = 0;

        panel
            .querySelectorAll(".suggestion-item")
            .forEach(function(item) {{

                const value =
                    item.dataset.value
                    .toLowerCase();

                const match =
                    text.length === 0
                    || value.includes(text);

                const show =
                    match && visible < 12;

                item.style.display =
                    show ? "flex" : "none";

                if (show) {{
                    visible++;
                }}
            }});

        panel.classList.toggle(
            "hidden",
            visible === 0
        );
    }}


    input.addEventListener(
        "input",
        function() {{
            filterLogServices(false);
        }}
    );


    input.addEventListener(
        "focus",
        function() {{
            filterLogServices(true);
        }}
    );


    panel.addEventListener(
        "click",
        function(e) {{

            const item =
                e.target.closest(
                    ".suggestion-item"
                );

            if (!item) {{
                return;
            }}

            input.value =
                item.dataset.value;

            panel.classList.add(
                "hidden"
            );
        }}
    );


    document.addEventListener(
        "click",
        function(e) {{

            if (
                e.target !== input
                && !panel.contains(e.target)
            ) {{
                panel.classList.add(
                    "hidden"
                );
            }}
        }}
    );

}})();
</script>


<script>
(function() {{

    const input =
        document.getElementById("statusInput");

    const panel =
        document.getElementById("statusSuggestions");

    if (!input || !panel) {{
        return;
    }}


    function filterStatuses(showEmpty) {{

        const text =
            input.value
            .trim();

        if (!showEmpty && text.length < 1) {{
            panel.classList.add("hidden");
            return;
        }}

        let visible = 0;

        panel
            .querySelectorAll(".suggestion-item")
            .forEach(function(item) {{

                const value =
                    item.dataset.value;

                const match =
                    text.length === 0
                    || value.startsWith(text);

                const show =
                    match && visible < 12;

                item.style.display =
                    show ? "flex" : "none";

                if (show) {{
                    visible++;
                }}
            }});

        panel.classList.toggle(
            "hidden",
            visible === 0
        );
    }}


    input.addEventListener(
        "input",
        function() {{
            filterStatuses(false);
        }}
    );


    input.addEventListener(
        "focus",
        function() {{
            filterStatuses(true);
        }}
    );


    panel.addEventListener(
        "click",
        function(e) {{

            const item =
                e.target.closest(
                    ".suggestion-item"
                );

            if (!item) {{
                return;
            }}

            input.value =
                item.dataset.value;

            panel.classList.add(
                "hidden"
            );
        }}
    );


    document.addEventListener(
        "click",
        function(e) {{

            if (
                e.target !== input
                && !panel.contains(e.target)
            ) {{
                panel.classList.add(
                    "hidden"
                );
            }}
        }}
    );

}})();
</script>


<script>
(function() {{

    const form =
        document.getElementById("searchForm");

    if (!form) {{
        return;
    }}


    function digitsOnly(field) {{

        if (!field) {{
            return;
        }}

        field.addEventListener(
            "input",
            function() {{

                const cleaned =
                    field.value.replace(/\\D/g, "");

                if (field.value !== cleaned) {{
                    field.value = cleaned;

                    field.dispatchEvent(
                        new Event(
                            "input",
                            {{ bubbles:false }}
                        )
                    );
                }}
            }}
        );
    }}


    function hexOnly(field) {{

        if (!field) {{
            return;
        }}

        field.addEventListener(
            "input",
            function() {{

                const cleaned =
                    field.value
                    .replace(/[^0-9a-fA-F]/g, "")
                    .slice(0, 32);

                if (field.value !== cleaned) {{
                    field.value = cleaned;
                }}
            }}
        );
    }}


    const numericFields = [
        form.elements["status"],
        form.elements["account"],
        form.elements["phone"],
        form.elements["log_account"],
        form.elements["log_phone"]
    ];

    numericFields.forEach(digitsOnly);

    hexOnly(
        form.elements["trace"]
    );

    hexOnly(
        form.elements["log_trace"]
    );


    function validationError(field, message) {{

        field.focus();

        field.setCustomValidity(
            message
        );

        field.reportValidity();

        setTimeout(
            function() {{
                field.setCustomValidity("");
            }},
            100
        );

        return false;
    }}


    form.addEventListener(
        "submit",
        function(event) {{

            const status =
                form.elements["status"];

            if (
                status
                && status.value
            ) {{

                const code =
                    Number(status.value);

                if (
                    !/^\\d{{3}}$/.test(status.value)
                    || code < 100
                    || code > 599
                ) {{
                    event.preventDefault();

                    validationError(
                        status,
                        "Enter a valid HTTP status code between 100 and 599."
                    );

                    return;
                }}
            }}


            const phone =
                form.elements["phone"];

            if (
                phone
                && !phone.disabled
                && phone.value
                && !/^\\+?\\d{{9,15}}$/.test(phone.value)
            ) {{
                event.preventDefault();

                validationError(
                    phone,
                    "Enter MSISDN: 9 digits, or with 0 / 251 / +251 prefix."
                );

                return;
            }}


            const logPhone =
                form.elements["log_phone"];

            if (
                logPhone
                && !logPhone.disabled
                && logPhone.value
                && !/^\\+?\\d{{9,15}}$/.test(logPhone.value)
            ) {{
                event.preventDefault();

                validationError(
                    logPhone,
                    "Enter MSISDN: 9 digits, or with 0 / 251 / +251 prefix."
                );

                return;
            }}


            const trace =
                form.elements["trace"];

            if (
                trace
                && !trace.disabled
                && trace.value
                && !/^[0-9a-fA-F]{{32}}$/.test(trace.value)
            ) {{
                event.preventDefault();

                validationError(
                    trace,
                    "Trace ID must contain exactly 32 hexadecimal characters."
                );

                return;
            }}


            const logTrace =
                form.elements["log_trace"];

            if (
                logTrace
                && !logTrace.disabled
                && logTrace.value
                && !/^[0-9a-fA-F]{{32}}$/.test(logTrace.value)
            ) {{
                event.preventDefault();

                validationError(
                    logTrace,
                    "Trace ID must contain exactly 32 hexadecimal characters."
                );

                return;
            }}
        }}
    );

}})();
</script>


<script>
(function() {{

    const endpointSelect =
        document.getElementById("timeInput");

    const endpointPanel =
        document.getElementById("endpointCustomTime");

    const logSelect =
        document.getElementById("logTimeInput");

    const logPanel =
        document.getElementById("logCustomTime");


    function syncCustomRanges() {{

        if (endpointSelect && endpointPanel) {{

            const show =
                endpointSelect.value === "custom";

            endpointPanel.style.display =
                show ? "grid" : "none";

            endpointPanel
                .querySelectorAll("input")
                .forEach(function(input) {{
                    input.disabled = !show;
                }});
        }}


        if (logSelect && logPanel) {{

            const show =
                logSelect.value === "custom";

            logPanel.style.display =
                show ? "grid" : "none";

            logPanel
                .querySelectorAll("input")
                .forEach(function(input) {{
                    input.disabled = !show;
                }});
        }}
    }}


    if (endpointSelect) {{
        endpointSelect.addEventListener(
            "change",
            syncCustomRanges
        );
    }}


    if (logSelect) {{
        logSelect.addEventListener(
            "change",
            syncCustomRanges
        );
    }}


    const resetButton =
        document.getElementById("resetButton");

    if (resetButton) {{
        resetButton.addEventListener(
            "click",
            function() {{
                setTimeout(
                    syncCustomRanges,
                    0
                );
            }}
        );
    }}


    syncCustomRanges();

}})();
</script>

<div style="text-align:center;margin:26px 0 10px;font-size:12px"><a href="/history" style="color:var(--muted,#687584);text-decoration:none">Recent searches</a></div>
</body>
</html>"""


# ---------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------

class Handler(BaseHTTPRequestHandler):

    def send_html(
        self,
        text,
        status=200
    ):
        if self.headers.get("X-Requested-With") == "DeveloperSearch":
            # Extract a concise error from our known error block.
            import re as _re

            m = _re.search(
                r'<div class="error">(.*?)</div>',
                text,
                _re.S
            )

            if m:

                message = _re.sub(
                    r"<[^>]+>", "", m.group(1)
                ).strip()

                self.send_json(
                    {
                        "ok": False,
                        "error": html.unescape(message)
                    },
                    status
                )
                return

            if status < 400:

                # Successful HTML result page (e.g. the
                # transactions list): let the result tab
                # load this same URL without the AJAX header.
                self.send_json(
                    {
                        "ok": True,
                        "url": self.path
                    },
                    extra_headers=(
                        [("Set-Cookie", self._hist_cookie)]
                        if getattr(self, "_hist_cookie", None)
                        else None
                    ),
                )
                return

            self.send_json(
                {
                    "ok": False,
                    "error": "Search failed."
                },
                status
            )
            return

        raw = text.encode("utf-8")

        self.send_response(status)
        self.send_header(
            "Content-Type",
            "text/html; charset=utf-8"
        )
        self.send_header(
            "Content-Length",
            str(len(raw))
        )
        self.send_header(
            "Cache-Control",
            "no-store"
        )
        if status == 200 and getattr(
            self, "_hist_cookie", None
        ):
            self.send_header(
                "Set-Cookie", self._hist_cookie
            )
        self.end_headers()

        self.wfile.write(raw)


    def send_json(
        self,
        obj,
        status=200,
        extra_headers=None
    ):
        raw = json.dumps(
            obj
        ).encode("utf-8")

        self.send_response(status)
        self.send_header(
            "Content-Type",
            "application/json; charset=utf-8"
        )
        self.send_header(
            "Content-Length",
            str(len(raw))
        )
        self.send_header(
            "Cache-Control",
            "no-store"
        )
        for hk, hv in (extra_headers or []):
            self.send_header(hk, hv)
        self.end_headers()

        self.wfile.write(raw)


    def send_download(
        self,
        filename,
        body,
        content_type
    ):
        if isinstance(body, str):
            raw = body.encode("utf-8")
        else:
            raw = body

        self.send_response(200)
        self.send_header(
            "Content-Type", content_type
        )
        self.send_header(
            "Content-Length", str(len(raw))
        )
        self.send_header(
            "Content-Disposition",
            f'attachment; filename="{filename}"'
        )
        self.end_headers()

        self.wfile.write(raw)


    def redirect(
        self,
        location
    ):
        parsed_self = urllib.parse.urlparse(self.path)
        hist_cookie = history_set_cookie(
            parsed_self.path,
            parsed_self.query,
            self.headers.get("Cookie"),
        )

        if self.headers.get("X-Requested-With") == "DeveloperSearch":
            self.send_json({
                "ok": True,
                "url": location
            }, extra_headers=(
                [("Set-Cookie", hist_cookie)]
                if hist_cookie else None
            ))
            return

        self.send_response(302)
        self.send_header(
            "Location",
            location
        )
        self.send_header(
            "Cache-Control",
            "no-store"
        )
        if hist_cookie:
            self.send_header("Set-Cookie", hist_cookie)
        self.end_headers()


    # -------------------------------------------------
    # Reverse proxy (Dashboards etc.)
    # -------------------------------------------------

    def proxy_upstream(self):
        path = urllib.parse.urlparse(self.path).path
        if path in APP_EXACT_PATHS:
            return None
        for prefix in APP_PREFIX_PATHS:
            if path.startswith(prefix):
                return None
        return DASHBOARDS_UPSTREAM

    def _read_chunked(self):
        data = b""
        while True:
            line = self.rfile.readline().strip()
            try:
                size = int(line.split(b";")[0], 16)
            except ValueError:
                break
            if size == 0:
                while True:
                    t = self.rfile.readline()
                    if t in (b"\r\n", b"\n", b""):
                        break
                break
            data += self.rfile.read(size)
            self.rfile.read(2)
        return data

    def do_proxy(self, method):
        upstream = self.proxy_upstream()
        if not upstream:
            return False

        # Legacy convenience: /dashboards/* maps onto Dashboards'
        # own root paths (e.g. /dashboards/app/x -> /app/x).
        up = urllib.parse.urlparse(self.path)
        fwd_path = up.path
        fwd_query = up.query
        if fwd_path == "/dashboards":
            fwd_path = "/app/dashboards"
        elif fwd_path.startswith("/dashboards/"):
            fwd_path = fwd_path[len("/dashboards"):]
        target = fwd_path + ("?" + fwd_query if fwd_query else "")

        try:
            u = urllib.parse.urlparse(upstream)

            hdrs = {}
            for k, v in self.headers.items():
                if k.lower() not in PROXY_HOP_HEADERS:
                    hdrs[k] = v
            hdrs["Host"] = u.netloc

            body = None
            cl = self.headers.get("Content-Length")
            if cl:
                body = self.rfile.read(int(cl))
            elif "chunked" in self.headers.get(
                    "Transfer-Encoding", "").lower():
                body = self._read_chunked()

            conn = http.client.HTTPSConnection(
                u.hostname, u.port or 443,
                context=_os_ssl_context(), timeout=60
            )
            conn.request(method, target,
                         body=body, headers=hdrs)
            resp = conn.getresponse()
            rbody = resp.read()
            reason = resp.reason
            status = resp.status
            rheaders = resp.getheaders()
            conn.close()

        except Exception as e:
            self.send_error(
                502, "Proxy error: " + html.escape(str(e))
            )
            return True

        self.send_response(status, reason)
        for k, v in rheaders:
            lk = k.lower()
            if lk in PROXY_HOP_HEADERS or lk == "content-length":
                continue
            if lk == "location":
                v = re.sub(
                    r"^https?://" + re.escape(u.netloc),
                    "", v
                )
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(rbody)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

        if method != "HEAD" and rbody:
            self.wfile.write(rbody)

        return True

    def do_GET(self):

        if self.do_proxy("GET"):
            return

        parsed = urllib.parse.urlparse(
            self.path
        )

        self._hist_cookie = history_set_cookie(
            parsed.path,
            parsed.query,
            self.headers.get("Cookie"),
        )

        if parsed.path == "/health":

            raw = b"OK\n"

            self.send_response(200)
            self.send_header(
                "Content-Type",
                "text/plain"
            )
            self.send_header(
                "Content-Length",
                str(len(raw))
            )
            self.end_headers()

            self.wfile.write(raw)
            return


        if parsed.path == "/":

            self.send_html(
                page()
            )
            return


        if parsed.path == "/suggest-service":

            q = urllib.parse.parse_qs(
                parsed.query
            )

            prefix = (
                q.get("q", [""])[0]
                .strip()[:100]
            )

            time_from = (
                q.get(
                    "time",
                    ["now-2h"]
                )[0]
                .strip()
            )

            try:

                services = find_services(
                    prefix,
                    time_from
                )

                self.send_json([
                    {
                        "service":
                            str(
                                row.get(
                                    "key",
                                    ""
                                )
                            ),
                        "count":
                            int(
                                row.get(
                                    "doc_count",
                                    0
                                )
                            )
                    }
                    for row in services[:12]
                    if row.get("key")
                ])

            except Exception as e:

                self.send_json(
                    {
                        "error":
                            str(e)
                    },
                    500
                )

            return


        if parsed.path == "/suggest":

            q = urllib.parse.parse_qs(
                parsed.query
            )

            endpoint = (
                q.get("q", [""])[0]
                .strip()[:200]
            )

            service = (
                q.get(
                    "service",
                    [""]
                )[0]
                .strip()[:100]
            )

            method = (
                q.get(
                    "method",
                    [""]
                )[0]
                .strip()
                .upper()[:20]
            )

            status = (
                q.get(
                    "status",
                    [""]
                )[0]
                .strip()[:10]
            )

            time_from = (
                q.get(
                    "time",
                    ["now-2h"]
                )[0]
                .strip()
            )

            try:
                duration = int(
                    q.get(
                        "duration",
                        ["0"]
                    )[0]
                    or "0"
                )
            except ValueError:
                duration = 0

            if len(endpoint) < 2:

                self.send_json([])
                return

            try:

                routes = find_routes(
                    endpoint,
                    service,
                    method,
                    status,
                    time_from,
                    duration
                )

                self.send_json([
                    {
                        "route":
                            str(
                                r.get(
                                    "key",
                                    ""
                                )
                            ),
                        "count":
                            int(
                                r.get(
                                    "doc_count",
                                    0
                                )
                            )
                    }
                    for r in routes[:12]
                    if r.get("key")
                ])

            except Exception as e:

                self.send_json(
                    {
                        "error":
                            str(e)
                    },
                    500
                )

            return


        # -------------------------------------------------
        # TRACE WATERFALL VIEW
        # -------------------------------------------------

        if parsed.path == "/help":

            self.send_html(help_page())
            return

        if parsed.path == "/history":

            q = urllib.parse.parse_qs(parsed.query)
            if q.get("clear", [""])[0]:
                self.send_response(302)
                self.send_header("Location", "/history")
                self.send_header(
                    "Set-Cookie",
                    f"{HISTORY_COOKIE}=; Path=/; Max-Age=0; "
                    "SameSite=Lax",
                )
                self.end_headers()
                return

            self.send_html(
                recent_page(
                    read_history_cookie(
                        self.headers.get("Cookie")
                    )
                )
            )
            return

        if parsed.path == "/errors":

            try:
                self.send_html(errors_page())
            except Exception as e:
                self.send_html(
                    simple_page(
                        "Recent errors",
                        "",
                        '<div class="panel"><div class="empty">'
                        + html.escape(str(e))
                        + "</div></div>",
                    ),
                    500,
                )
            return

        if parsed.path == "/logs":

            q = urllib.parse.parse_qs(parsed.query)

            def lg(k):
                return (q.get(k) or [""])[0].strip()

            try:
                self.send_html(
                    logs_page(
                        service=lg("service")[:200],
                        level=lg("level")[:20],
                        q=lg("q")[:300],
                        phone=lg("phone")[:30],
                        account=lg("account")[:60],
                        trace_id=lg("trace")[:64],
                        time_from=lg("from")[:20],
                        time_to=lg("to")[:20],
                        custom_from=lg("cf")[:30],
                        custom_to=lg("ct")[:30],
                    )
                )
            except Exception as e:
                self.send_html(
                    simple_page(
                        "Log search",
                        "",
                        '<div class="panel"><div class="empty">'
                        + html.escape(str(e))
                        + "</div></div>",
                    ),
                    500,
                )
            return

        if parsed.path == "/failed-logs":

            q = urllib.parse.parse_qs(parsed.query)
            service = (
                q.get("service", [""])[0].strip()[:200]
            )
            level = (
                q.get("level", ["ERROR"])[0].strip()
            )
            try:
                self.send_html(
                    failed_logs_page(service, level)
                )
            except Exception as e:
                self.send_html(
                    simple_page(
                        "Failed logs",
                        "",
                        '<div class="panel"><div class="empty">'
                        + html.escape(str(e))
                        + "</div></div>",
                    ),
                    500,
                )
            return

        if parsed.path == "/journey":

            q = urllib.parse.parse_qs(parsed.query)

            phone = (
                q.get("phone", [""])[0].strip()
            )
            account = (
                q.get("account", [""])[0].strip()
            )
            time_from = (
                q.get("time", ["now-48h"])[0].strip()
            )
            time_to = (
                q.get("time_to", ["now"])[0].strip() or "now"
            )

            if time_from == "custom":
                time_from = parse_custom_time(
                    q.get("time_custom_from", [""])[0]
                )
                time_to = parse_custom_time(
                    q.get("time_custom_to", [""])[0]
                )
                if not time_from or not time_to:
                    time_from, time_to = "now-48h", "now"

            if not phone and not account:
                self.send_html(journey_form_page())
                return

            if phone:
                phone = normalize_msisdn(phone)
                if not valid_msisdn(phone):
                    self.send_html(
                        page(
                            '<div class="error">Enter a valid '
                            'phone number (e.g. 0911XXXXXXX).</div>'
                        ),
                        400
                    )
                    return

            if account and not valid_account(account):
                self.send_html(
                    page(
                        '<div class="error">Enter a valid account '
                        'number.</div>'
                    ),
                    400
                )
                return

            try:
                if phone:
                    trace_ids = find_trace_ids_for_phone(
                        phone, time_from, time_to
                    )
                    cust_name = find_customer_name(
                        phone, time_from, time_to
                    )
                    label = (
                        f"{cust_name} ({phone})"
                        if cust_name else f"phone {phone}"
                    )
                elif account:
                    trace_ids = find_trace_ids_for_account(
                        account, time_from, time_to
                    )
                    label = f"account {account}"
                else:
                    trace_ids = []
                    label = ""
            except Exception as e:
                self.send_html(
                    page(
                        '<div class="error">'
                        + html.escape(str(e))
                        + '</div>'
                    ),
                    500
                )
                return

            if not trace_ids:
                self.send_html(
                    journey_page(
                        label or "customer",
                        f"{time_from} → {time_to}",
                        [], {}
                    )
                )
                return

            try:
                txns = find_transactions(
                    trace_ids, time_from, time_to
                )
                txns = list(reversed(txns))  # oldest first
                spans_by_trace = get_spans_for_traces(
                    [t["traceId"] for t in txns
                     if t.get("traceId")],
                    time_from, time_to
                )
            except Exception as e:
                self.send_html(
                    page(
                        '<div class="error">'
                        + html.escape(str(e))
                        + '</div>'
                    ),
                    500
                )
                return

            self.send_html(
                journey_page(
                    label or "customer",
                    f"{time_from} → {time_to}",
                    txns, spans_by_trace
                )
            )
            return

        if parsed.path.startswith("/trace/"):

            trace_id = (
                parsed.path[len("/trace/"):]
                .strip("/")
                .strip()
            )

            if not TRACE_RE.fullmatch(trace_id):

                self.send_html(
                    page(
                        '<div class="error">'
                        'Invalid trace ID — must be 32 '
                        'hexadecimal characters.'
                        '</div>'
                    ),
                    400
                )
                return

            try:
                spans, total = get_trace_spans(
                    trace_id
                )
                logs, logs_total = get_trace_logs(
                    trace_id
                )
            except Exception as e:
                self.send_html(
                    page(
                        '<div class="error">'
                        + html.escape(str(e))
                        + '</div>'
                    ),
                    500
                )
                return

            if not spans:
                self.send_html(
                    page(
                        '<div class="error">'
                        'No spans found for that trace ID.'
                        '</div>'
                    ),
                    404
                )
                return

            export_fmt = urllib.parse.parse_qs(
                parsed.query
            ).get("export", [""])[0].strip()

            if export_fmt:
                result = trace_export(
                    trace_id, spans, logs, export_fmt
                )
                if result:
                    fname, body, ctype = result
                    self.send_download(
                        fname, body, ctype
                    )
                else:
                    self.send_html(
                        page(
                            '<div class="error">'
                            'Unknown export format.'
                            '</div>'
                        ),
                        400
                    )
                return

            self.send_html(
                waterfall_page(
                    trace_id,
                    spans,
                    total,
                    logs,
                    logs_total
                )
            )
            return


        if parsed.path != "/search":

            self.send_html(
                page(
                    '<div class="error">'
                    'Page not found.'
                    '</div>'
                ),
                404
            )
            return


        q = urllib.parse.parse_qs(
            parsed.query
        )

        mode = (
            q.get(
                "mode",
                ["endpoint"]
            )[0]
            .strip()
        )

        values = {
            "mode":
                mode,
            "endpoint":
                q.get(
                    "endpoint",
                    [""]
                )[0].strip(),
            "service":
                q.get(
                    "service",
                    [""]
                )[0].strip(),
            "method":
                q.get(
                    "method",
                    [""]
                )[0].strip().upper(),
            "status":
                q.get(
                    "status",
                    [""]
                )[0].strip(),
            "time":
                q.get(
                    "time",
                    ["now-2h"]
                )[0].strip(),
            "duration":
                q.get(
                    "duration",
                    ["0"]
                )[0].strip(),
            "time_custom_from":
                q.get(
                    "time_custom_from",
                    [""]
                )[0].strip(),
            "time_custom_to":
                q.get(
                    "time_custom_to",
                    [""]
                )[0].strip(),
            "account":
                q.get(
                    "account",
                    [""]
                )[0].strip(),
            "phone":
                q.get(
                    "phone",
                    [""]
                )[0].strip(),
            "exact":
                q.get(
                    "exact",
                    [""]
                )[0].strip(),
            "trace":
                q.get(
                    "trace",
                    [""]
                )[0].strip().lower(),
            "log_service":
                q.get(
                    "log_service",
                    [""]
                )[0].strip(),
            "log_level":
                q.get(
                    "log_level",
                    [""]
                )[0].strip().upper(),
            "log_trace":
                q.get(
                    "log_trace",
                    [""]
                )[0].strip().lower(),
            "log_message":
                q.get(
                    "log_message",
                    [""]
                )[0].strip(),
            "log_phone":
                q.get(
                    "log_phone",
                    [""]
                )[0].strip(),
            "log_account":
                q.get(
                    "log_account",
                    [""]
                )[0].strip(),
            "log_time":
                q.get(
                    "log_time",
                    ["now-2h"]
                )[0].strip(),
            "log_time_custom_from":
                q.get(
                    "log_time_custom_from",
                    [""]
                )[0].strip(),
            "log_time_custom_to":
                q.get(
                    "log_time_custom_to",
                    [""]
                )[0].strip(),
        }

        try:

            # =====================================
            # ENDPOINT SEARCH
            # =====================================

            if mode == "endpoint":

                endpoint = values[
                    "endpoint"
                ]

                service = values[
                    "service"
                ]

                method = values[
                    "method"
                ]

                status = values[
                    "status"
                ]

                time_from = values[
                    "time"
                ]

                time_to = "now"

                if time_from == "custom":

                    time_from = parse_custom_time(
                        values["time_custom_from"]
                    )

                    time_to = parse_custom_time(
                        values["time_custom_to"]
                    )

                    if not time_from or not time_to:
                        self.send_html(
                            page(
                                '<div class="error">'
                                'Select both From and To '
                                'for the custom time range.'
                                '</div>',
                                values
                            ),
                            400
                        )
                        return

                    if time_from >= time_to:
                        self.send_html(
                            page(
                                '<div class="error">'
                                'From must be earlier than To.'
                                '</div>',
                                values
                            ),
                            400
                        )
                        return

                account = values[
                    "account"
                ]

                phone = values[
                    "phone"
                ]

                if account and not valid_account(account):
                    self.send_html(
                        page(
                            '<div class="error">Enter a valid '
                            'account number.</div>',
                            values
                        ),
                        400
                    )
                    return

                if account:
                    account_trace_ids = find_trace_ids_for_account(
                        account,
                        time_from,
                        time_to
                    )

                    if not account_trace_ids:
                        account_log_count = find_account_log_count(
                            account,
                            time_from,
                            time_to
                        )

                        if account_log_count > 0:
                            message = (
                                'Logs were found for that account number, '
                                'but no trace context is available. '
                                'Use Log Search to view those records.'
                            )
                        else:
                            message = (
                                'No trace correlation was found for '
                                'that account number in the selected '
                                'time range.'
                            )

                        self.send_html(
                            page(
                                '<div class="error">'
                                + message +
                                '</div>',
                                values
                            ),
                            404
                        )
                        return


                if phone:
                    phone = normalize_msisdn(phone)
                    if not valid_msisdn(phone):
                        self.send_html(
                            page(
                                '<div class="error">Enter a valid '
                                'phone number (e.g. 0911XXXXXXX).</div>',
                                values
                            ),
                            400
                        )
                        return

                trace_ids = list(account_trace_ids) if account else []

                if phone:
                    phone_trace_ids = find_trace_ids_for_phone(
                        phone,
                        time_from,
                        time_to
                    )

                    if not phone_trace_ids:
                        phone_log_count = find_phone_log_count(
                            phone,
                            time_from,
                            time_to
                        )

                        if phone_log_count > 0:
                            message = (
                                'Logs were found for that phone number, '
                                'but no trace context is available. '
                                'Use Log Search to view those records.'
                            )
                        else:
                            message = (
                                'No trace correlation was found for '
                                'that phone number in the selected '
                                'time range.'
                            )

                        self.send_html(
                            page(
                                '<div class="error">'
                                + message +
                                '</div>',
                                values
                            ),
                            404
                        )
                        return


                if phone:
                    if account:
                        trace_ids = sorted(
                            set(trace_ids).intersection(phone_trace_ids)
                        )

                        if not trace_ids:
                            self.send_html(
                                page(
                                    '<div class="error">'
                                    'No transaction trace matches both '
                                    'the account and phone number in the '
                                    'selected time range.'
                                    '</div>',
                                    values
                                ),
                                404
                            )
                            return
                    else:
                        trace_ids = phone_trace_ids

                try:
                    duration = int(
                        values[
                            "duration"
                        ]
                        or "0"
                    )
                except ValueError:
                    duration = 0

                if not endpoint:
                    # Trace-based searches get our own views:
                    # one transaction -> waterfall, many -> list.
                    if trace_ids and not service \
                            and not method and not status \
                            and not duration:
                        if len(trace_ids) == 1:
                            self.redirect(
                                "/trace/" + str(trace_ids[0])
                            )
                            return

                        try:
                            txns = find_transactions(
                                trace_ids,
                                time_from,
                                time_to
                            )
                        except Exception:
                            txns = []

                        desc_parts = []
                        if account:
                            desc_parts.append(
                                f"account {account}"
                            )
                        if phone:
                            desc_parts.append(
                                f"phone {phone}"
                            )

                        journey_q = []
                        if phone:
                            journey_q.append(
                                "phone=" + urllib.parse.quote(
                                    phone, safe=""
                                )
                            )
                        elif account:
                            journey_q.append(
                                "account=" + urllib.parse.quote(
                                    account, safe=""
                                )
                            )
                        journey_q.append(
                            "time=" + urllib.parse.quote(
                                time_from, safe=""
                            )
                        )
                        journey_q.append(
                            "time_to=" + urllib.parse.quote(
                                time_to, safe=""
                            )
                        )

                        self.send_html(
                            transactions_page(
                                "Search: "
                                + ", ".join(desc_parts),
                                txns,
                                "/journey?"
                                + "&".join(journey_q)
                            )
                        )
                        return

                    query = endpoint_filters(
                        "",
                        service,
                        method,
                        status,
                        duration,
                        account,
                        trace_ids
                    )

                    self.redirect(
                        traces_url(
                            query,
                            time_from,
                            time_to
                        )
                    )
                    return

                if values.get("exact") and endpoint:
                    routes = [{"key": endpoint, "doc_count": 0}]
                else:
                    routes = find_routes(
                        endpoint,
                        service,
                        method,
                        status,
                        time_from,
                        duration
                    )

                if not routes:

                    self.send_html(
                        page(
                            '<div class="error">'
                            'No matching endpoint '
                            'was found.'
                            '</div>',
                            values
                        ),
                        404
                    )
                    return


                if len(routes) == 1:

                    route = str(routes[0]["key"])

                    route_trace_ids = (
                        find_trace_ids_for_endpoint(
                            route,
                            service,
                            method,
                            status,
                            time_from,
                            time_to
                        )
                    )

                    if trace_ids:
                        wanted = set(trace_ids)
                        route_trace_ids = [
                            t for t in route_trace_ids
                            if t in wanted
                        ]

                    if not route_trace_ids:
                        self.send_html(
                            page(
                                '<div class="error">'
                                'No transactions found for that '
                                'endpoint in the selected time '
                                'range.'
                                '</div>',
                                values
                            ),
                            404
                        )
                        return

                    try:
                        txns = find_transactions(
                            route_trace_ids,
                            time_from,
                            time_to
                        )
                        txns = list(reversed(txns))
                    except Exception:
                        txns = []

                    desc_parts = [f"endpoint {route}"]
                    if service:
                        desc_parts.append(f"service {service}")
                    if method:
                        desc_parts.append(method)
                    if status:
                        desc_parts.append(f"status {status}")

                    journey_url = ""
                    if account or phone:
                        jq = []
                        if phone:
                            jq.append(
                                "phone=" + urllib.parse.quote(
                                    phone, safe=""
                                )
                            )
                        elif account:
                            jq.append(
                                "account=" + urllib.parse.quote(
                                    account, safe=""
                                )
                            )
                        jq.append(
                            "time=" + urllib.parse.quote(
                                time_from, safe=""
                            )
                        )
                        jq.append(
                            "time_to=" + urllib.parse.quote(
                                time_to, safe=""
                            )
                        )
                        journey_url = "/journey?" + "&".join(jq)

                    self.send_html(
                        transactions_page(
                            "Search: " + ", ".join(desc_parts),
                            txns,
                            journey_url
                        )
                    )
                    return


                rows = []

                for item in routes:

                    route = str(
                        item["key"]
                    )

                    count = int(
                        item.get(
                            "doc_count",
                            0
                        )
                    )

                    picker_q = {
                        "mode": "endpoint",
                        "endpoint": route,
                        "exact": "1",
                        "service": service,
                        "method": method,
                        "status": status,
                        "time": values.get("time", "now-2h"),
                        "duration": values.get("duration", "0"),
                    }
                    if account:
                        picker_q["account"] = account
                    if phone:
                        picker_q["phone"] = phone
                    url = "/search?" + urllib.parse.urlencode(
                        picker_q
                    )

                    rows.append(
                        '<div class="route">'
                        f'<code>{html.escape(route)}</code>'
                        f'<span>{count:,} requests</span>'
                        f'<a class="button" target="_blank" '
                        f'href="{html.escape(url, quote=True)}">'
                        'Open'
                        '</a>'
                        '</div>'
                    )

                result = (
                    '<div class="result">'
                    f'<strong>{len(routes)} matching endpoints</strong>'
                    '<div class="hint">'
                    'Choose the endpoint to investigate.'
                    '</div>'
                    + "".join(rows)
                    + '</div>'
                )

                self.send_html(
                    page(
                        result,
                        values
                    )
                )

                return


            # =====================================
            # TRACE SEARCH
            # =====================================

            if mode == "trace":

                trace_id = values[
                    "trace"
                ]

                if not TRACE_RE.fullmatch(
                    trace_id
                ):

                    self.send_html(
                        page(
                            '<div class="error">'
                            'Trace ID must be exactly '
                            '32 hexadecimal characters.'
                            '</div>',
                            values
                        ),
                        400
                    )
                    return

                span = resolve_trace(
                    trace_id
                )

                if not span:

                    self.send_html(
                        page(
                            '<div class="error">'
                            'Trace was not found.'
                            '</div>',
                            values
                        ),
                        404
                    )
                    return

                self.redirect(
                    "/trace/" + trace_id
                )

                return


            # =====================================
            # LOG SEARCH
            # =====================================

            if mode == "log":

                log_service = values["log_service"]
                log_level = values["log_level"]
                log_trace = values["log_trace"]
                log_message = values["log_message"]
                log_phone = values["log_phone"]

                if log_phone:
                    log_phone = normalize_msisdn(log_phone)

                log_account = values["log_account"]
                log_time = values["log_time"]
                log_time_to = "now"

                if log_time == "custom":

                    log_time = parse_custom_time(
                        values["log_time_custom_from"]
                    )

                    log_time_to = parse_custom_time(
                        values["log_time_custom_to"]
                    )

                    if not log_time or not log_time_to:
                        self.send_html(
                            page(
                                '<div class="error">'
                                'Select both From and To '
                                'for the custom time range.'
                                '</div>',
                                values
                            ),
                            400
                        )
                        return

                    if log_time >= log_time_to:
                        self.send_html(
                            page(
                                '<div class="error">'
                                'From must be earlier than To.'
                                '</div>',
                                values
                            ),
                            400
                        )
                        return

                if log_trace and not TRACE_RE.fullmatch(
                    log_trace
                ):
                    self.send_html(
                        page(
                            '<div class="error">'
                            'Log Trace ID must be exactly '
                            '32 hexadecimal characters.'
                            '</div>',
                            values
                        ),
                        400
                    )
                    return

                # In-app log results (/logs) — Dashboards remains
                # available via the "Open in Dashboards" link on
                # the results page.
                lp = []

                def ladd(k, v):
                    v = str(v or "").strip()
                    if v:
                        lp.append(
                            k + "=" + urllib.parse.quote(v)
                        )

                ladd("service", log_service)
                ladd("level", log_level)
                ladd("q", log_message)
                ladd("phone", log_phone)
                ladd("account", log_account)
                ladd("trace", log_trace)
                if log_time == "custom":
                    ladd("cf", values.get(
                        "log_time_custom_from", ""))
                    ladd("ct", values.get(
                        "log_time_custom_to", ""))
                else:
                    ladd("from", log_time)
                    ladd("to", log_time_to)

                self.redirect(
                    "/logs?" + "&".join(lp)
                    if lp else "/logs"
                )
                return



        except Exception as e:

            self.send_html(
                page(
                    '<div class="error">'
                    + html.escape(
                        str(e)
                    )
                    + '</div>',
                    values
                ),
                500
            )


    def do_POST(self):
        if not self.do_proxy("POST"):
            self.send_error(501, "Unsupported method")

    def do_PUT(self):
        if not self.do_proxy("PUT"):
            self.send_error(501, "Unsupported method")

    def do_DELETE(self):
        if not self.do_proxy("DELETE"):
            self.send_error(501, "Unsupported method")

    def do_PATCH(self):
        if not self.do_proxy("PATCH"):
            self.send_error(501, "Unsupported method")

    def do_HEAD(self):
        if not self.do_proxy("HEAD"):
            self.send_error(501, "Unsupported method")

    def do_OPTIONS(self):
        if not self.do_proxy("OPTIONS"):
            self.send_error(501, "Unsupported method")

    def log_message(
        self,
        fmt,
        *args
    ):
        print(
            f"{self.address_string()} - "
            f"{fmt % args}"
        )


if __name__ == "__main__":

    server = ThreadingHTTPServer(
        (BIND, PORT),
        Handler
    )

    ssl_cert = os.environ.get(
        "OBSERVABILITY_SSL_CERT", ""
    ).strip()
    ssl_key = os.environ.get(
        "OBSERVABILITY_SSL_KEY", ""
    ).strip()

    scheme = "http"

    if ssl_cert and ssl_key:
        ctx = ssl.create_default_context(
            ssl.Purpose.CLIENT_AUTH
        )
        ctx.load_cert_chain(
            ssl_cert,
            ssl_key
        )
        server.socket = ctx.wrap_socket(
            server.socket,
            server_side=True
        )
        scheme = "https"

    print(
        "Acme Developer Search listening on "
        f"{scheme}://{BIND}:{PORT}"
    )

    server.serve_forever()
