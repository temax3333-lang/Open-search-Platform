# OpenSearch health check -> Telegram alert
# Self-heals known-benign replica issue; throttles repeat alerts via /state on hostPath.
OS="$OS_URL"
B64=$(echo -n "admin:$OS_PASS" | base64)
AUTH="Authorization: Basic $B64"
WGET="wget -q --no-check-certificate"
STATE=/state/last_alert
ALERT=""
HOSTLABEL="192.0.2.10"
PROM="http://192.0.2.10:8183"

vmname() {
  case "$1" in
    192.0.2.21) echo "k8s-master-1";; 192.0.2.22) echo "k8s-master-2";; 192.0.2.23) echo "k8s-master-3";;
    192.0.2.24) echo "k8s-worker-1";; 192.0.2.25) echo "k8s-worker-2";; 192.0.2.26) echo "k8s-worker-3";;
    10.0.0.1) echo "db-yugabyte-1";; 10.0.0.1) echo "db-yugabyte-2";; 10.0.0.1) echo "db-yugabyte-3";;
    192.0.2.30) echo "middleware-1";; 10.0.0.1) echo "middleware-2";; 10.0.0.1) echo "middleware-3";;
    10.0.0.1) echo "analytics-1";; 10.0.0.1) echo "analytics-2";;
    10.0.0.1) echo "web-nginx";;
    192.0.2.12) echo "identity-keycloak-1";; 10.0.0.1) echo "identity-keycloak-2";;
    192.0.2.10) echo "observability";; 192.0.2.11) echo "storage-minio-seaweed";;
    *) echo "$1";;
  esac
}

# PromQL instant query -> "ip value" lines (deduped by ip, first wins)
qget() {
  $WGET -O- --timeout=15 "$PROM/api/v1/query?query=$1" 2>/dev/null \
    | sed 's/},{/}\n{/g' | grep '"value":\[' \
    | while read -r ln; do
        ip=$(printf '%s' "$ln" | grep -o '"instance":"[^"]*"' | head -1 | cut -d'"' -f4 | cut -d: -f1)
        val=$(printf '%s' "$ln" | grep -o '"value":\[[^]]*\]' | sed 's/.*, *"\([^"]*\)"\]/\1/')
        [ -n "$ip" ] && [ -n "$val" ] && printf '%s %s\n' "$ip" "$val"
      done | awk '!seen[$1]++'
}

# emit_hit <ip> <value> <warn_thr> <crit_thr> <label>  -> appends to /tmp/vm_warn or /tmp/vm_crit
emit_hit() {
  if awk -v v="$2" -v c="$4" 'BEGIN{exit !(v>=c)}'; then
    echo "$(vmname "$1")($1) $5=${2}" >> /tmp/vm_crit
  elif awk -v v="$2" -v w="$3" 'BEGIN{exit !(v>=w)}'; then
    echo "$(vmname "$1")($1) $5=${2}" >> /tmp/vm_warn
  fi
}

# M1: cluster reachable + green
H=$($WGET -O- --timeout=10 --header="$AUTH" "$OS/_cluster/health" 2>/dev/null | grep -o '"status":"[a-z]*"' | head -1 | sed 's/.*:"//;s/"$//')

if [ -z "$H" ]; then
  ALERT="[CRIT] OpenSearch UNREACHABLE at ${HOSTLABEL}\n"
else
  if [ "$H" != "green" ]; then
    UNASSIGN=$($WGET -O- --timeout=10 --header="$AUTH" "$OS/_cat/shards?h=index,prirep,state" 2>/dev/null | awk '$3=="UNASSIGNED" && $2=="r" {print $1}' | sort -u)
    HEALED=""
    for idx in $UNASSIGN; do
      case "$idx" in
        .opendistro-ism-managed-index-history-*)
          $WGET -O- --timeout=10 --method=PUT --header="$AUTH" --header="Content-Type: application/json" --body-data='{"index.number_of_replicas":0}' "$OS/$idx/_settings" >/dev/null 2>&1 && HEALED="${HEALED}${idx} "
          ;;
      esac
    done
    if [ -n "$HEALED" ]; then
      sleep 8
      H=$($WGET -O- --timeout=10 --header="$AUTH" "$OS/_cluster/health" 2>/dev/null | grep -o '"status":"[a-z]*"' | head -1 | sed 's/.*:"//;s/"$//')
      [ "$H" = "green" ] && ALERT="[INFO] Auto-healed replicas=0 on: ${HEALED}\n"
    fi
    [ "$H" != "green" ] && ALERT="${ALERT}[CRIT] OpenSearch cluster status: ${H}\n"
  fi
fi

if [ -n "$H" ]; then
  FS=$($WGET -O- --timeout=10 --header="$AUTH" "$OS/_nodes/stats/fs" 2>/dev/null)
  AVAIL=$(echo "$FS" | grep -o '"available_in_bytes":[0-9]*' | head -1 | grep -o '[0-9]*$')
  TOTAL=$(echo "$FS" | grep -o '"total_in_bytes":[0-9]*' | head -1 | grep -o '[0-9]*$')
  if [ -n "$AVAIL" ] && [ -n "$TOTAL" ] && [ "$TOTAL" -gt 0 ] 2>/dev/null; then
    PCT=$(( (TOTAL - AVAIL) * 100 / TOTAL ))
    [ "$PCT" -ge 90 ] && ALERT="${ALERT}[CRIT] OpenSearch disk ${PCT}% used\n"
    [ "$PCT" -ge 80 ] && [ "$PCT" -lt 90 ] && ALERT="${ALERT}[WARN] OpenSearch disk ${PCT}% used\n"
  fi

  SORTED=$($WGET -O- --timeout=15 --header="$AUTH" "$OS/otel-v1-apm-span-*/_search?size=1&sort=startTime:desc&filter_path=hits.hits.sort" 2>/dev/null)
  LATEST=$(echo "$SORTED" | sed -n 's/.*"sort":\[\([0-9]*\)\].*/\1/p' | head -1)
  NOWNS=$(awk "BEGIN{printf \"%d\", $(date +%s)*XXXXXXXXXX}")
  if [ -n "$LATEST" ] && [ "$LATEST" -gt 0 ] 2>/dev/null; then
    AGE_MIN=$(( (NOWNS - LATEST) / XXXXXXXXXX ))
    [ "$AGE_MIN" -gt 20 ] && ALERT="${ALERT}[CRIT] No spans for ${AGE_MIN}min - trace pipeline may be dead\n"
  fi

  # ISM health: prod-app-logs-* are NOT ISM-managed (retention = archive script);
  # only otel-* indices carry ISM policies. "failed":true in action/retry_info
  # means a transition (e.g. delete) failed - root-cause WARN, not emergency.
  ISM=$($WGET -O- --timeout=15 --header="$AUTH" "$OS/_plugins/_ism/explain/otel-*" 2>/dev/null)
  NFAIL=$(printf '%s' "$ISM" | grep -o '"failed":true' | wc -l)
  [ "$NFAIL" -gt 0 ] 2>/dev/null && ALERT="${ALERT}[WARN] ISM failures: ${NFAIL} failed action(s) on managed otel-* indices - check _plugins/_ism/explain\n"
fi

# VM/node monitoring via Prometheus: down targets + resource thresholds
: > /tmp/vm_warn; : > /tmp/vm_crit
PUP=$(qget 'up')
if [ -z "$PUP" ]; then
  ALERT="${ALERT}[WARN] Prometheus unreachable - VM/node monitoring blind\n"
else
  # --- down targets (value == 0) ---
  DOWNIPS=$(echo "$PUP" | awk '$2==0 {print $1}' | sort -u)
  DOWNNAMES=""
  for ip in $DOWNIPS; do
    DOWNNAMES="${DOWNNAMES}$(vmname "$ip")(${ip}) "
  done
  [ -n "$DOWNNAMES" ] && ALERT="${ALERT}[CRIT] VM/node DOWN: ${DOWNNAMES}\n"

  # --- memory %: WARN>=85 CRIT>=95 ---
  qget '100*%281-node_memory_MemAvailable_bytes%2Fnode_memory_MemTotal_bytes%29' | \
    while read -r ip val; do [ -n "$ip" ] && emit_hit "$ip" "$val" 85 95 "mem%"; done

  # --- disk % (worst real filesystem per VM): WARN>=80 CRIT>=90 ---
  qget 'max%20by%20%28instance%29%28100*%281-node_filesystem_avail_bytes%7Bfstype%3D~%22ext4%7Cxfs%7Cbtrfs%22%7D%2Fnode_filesystem_size_bytes%7Bfstype%3D~%22ext4%7Cxfs%7Cbtrfs%22%7D%29%29' | \
    while read -r ip val; do [ -n "$ip" ] && emit_hit "$ip" "$val" 80 90 "disk%"; done

  # --- load15 per cpu: WARN>=1.5 CRIT>=3 ---
  qget 'node_load15' > /tmp/vm_load
  qget 'count%20by%20%28instance%29%28node_cpu_seconds_total%7Bmode%3D%22idle%22%7D%29' > /tmp/vm_cpu
  while read -r ip lv; do
    [ -z "$ip" ] && continue
    cv=$(awk -v i="$ip" '$1==i{print $2; exit}' /tmp/vm_cpu)
    [ -n "$cv" ] && [ "$cv" != "0" ] || continue
    RATIO=$(awk -v l="$lv" -v c="$cv" 'BEGIN{printf "%.2f", l/c}')
    emit_hit "$ip" "$RATIO" 1.5 3 "loadx"
  done < /tmp/vm_load
  rm -f /tmp/vm_load /tmp/vm_cpu

  VMWARN=$(awk 'NF{printf "%s ", $0}' /tmp/vm_warn | sed 's/ *$//')
  VMCRIT=$(awk 'NF{printf "%s ", $0}' /tmp/vm_crit | sed 's/ *$//')
  rm -f /tmp/vm_warn /tmp/vm_crit
  [ -n "$VMWARN" ] && ALERT="${ALERT}[WARN] VM usage: ${VMWARN}\n"
  [ -n "$VMCRIT" ] && ALERT="${ALERT}[CRIT] VM usage: ${VMCRIT}\n"
fi

if [ -n "$ALERT" ]; then
  # Throttle key: strip volatile values (mem=87.3 -> mem=#) but preserve
  # VM names, IPs and alert types, so the same alert set hashes identically
  # across runs while live values change.
  HASH=$(printf '%b' "$ALERT" | sed 's/=[0-9][0-9.]*/=#/g; s/[0-9][0-9]*min/#min/g; s/[0-9][0-9]*%/#%/g' | md5sum | cut -d' ' -f1)
  NOW=$(date +%s)
  SKIP=0
  if [ -f "$STATE" ]; then
    LH=$(cut -d' ' -f1 "$STATE"); LT=$(cut -d' ' -f2 "$STATE")
    [ "$LH" = "$HASH" ] && [ $((NOW - LT)) -lt 14400 ] && SKIP=1
  fi
  if [ "$SKIP" = "0" ]; then
    MSG=$(printf 'OpenSearch Alert %s\n%bHost: %s | Cluster: acme-prod-logs' "$(date -u '+%Y-%m-%d %H:%M UTC')" "$ALERT" "$HOSTLABEL")
    ENC=$(printf '%s' "$MSG" | sed 's/%/%25/g;s/ /%20/g' | awk 'BEGIN{ORS=""} {gsub(/\n/,"%0A"); print}')
    wget -q --no-check-certificate --timeout=10 --post-data="chat_id=${TG_CHAT}&text=${ENC}" \
      "https://api.telegram.org/bot${TG_TOKEN}/sendMessage" >/dev/null 2>&1
    echo "$HASH $NOW" > "$STATE" 2>/dev/null || true
  fi
else
  rm -f "$STATE" 2>/dev/null || true
fi
exit 0
