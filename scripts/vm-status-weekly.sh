#!/bin/sh
# Weekly all-VM status report -> Telegram
# Queries Prometheus for per-VM up/mem/disk/load and sends a formatted summary.
PROM="http://192.0.2.10:8183"
WGET="wget -q --timeout=15"

qget() {
  $WGET -O- "$PROM/api/v1/query?query=$1" 2>/dev/null \
    | sed 's/},{/}\n{/g' | grep '"value":\[' \
    | while read -r ln; do
        ip=$(printf '%s' "$ln" | grep -o '"instance":"[^"]*"' | head -1 | cut -d'"' -f4 | cut -d: -f1)
        val=$(printf '%s' "$ln" | grep -o '"value":\[[^]]*\]' | sed 's/.*, *"\([^"]*\)"\]/\1/')
        [ -n "$ip" ] && [ -n "$val" ] && printf '%s %s\n' "$ip" "$val"
      done | awk '!seen[$1]++'
}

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

UPDATA=$(qget 'up')
[ -z "$UPDATA" ] && exit 0   # Prometheus unreachable - alert CronJob covers this
MEM=$(qget '100*%281-node_memory_MemAvailable_bytes%2Fnode_memory_MemTotal_bytes%29')
DSK=$(qget 'max%20by%20%28instance%29%28100*%281-node_filesystem_avail_bytes%7Bfstype%3D~%22ext4%7Cxfs%7Cbtrfs%22%7D%2Fnode_filesystem_size_bytes%7Bfstype%3D~%22ext4%7Cxfs%7Cbtrfs%22%7D%29%29')
LOD=$(qget 'node_load15')
CPU=$(qget 'count%20by%20%28instance%29%28node_cpu_seconds_total%7Bmode%3D%22idle%22%7D%29')

# per-ip up status: ip is UP only if ALL its targets are up
IPS=$(echo "$UPDATA" | awk '{print $1}' | sort -u)

MSG="observability: Weekly VM Status $(date -u '+%Y-%m-%d %H:%M UTC')"
ALLUP=1
TOTAL=0

emit_group() { # $1=title $2=ip-list
  MSG="${MSG}\n\n$1:"
  for ip in $2; do
    TOTAL=$((TOTAL+1))
    # up? all values for this ip must be 1
    st=$(echo "$UPDATA" | awk -v i="$ip" '$1==i{print $2}' | sort -u | tr '\n' ' ')
    if [ "$st" = "1 " ]; then U="UP"; else U="DOWN"; ALLUP=0; fi
    mv=$(echo "$MEM" | awk -v i="$ip" '$1==i{print $2; exit}')
    dv=$(echo "$DSK" | awk -v i="$ip" '$1==i{print $2; exit}')
    lv=$(echo "$LOD" | awk -v i="$ip" '$1==i{print $2; exit}')
    cv=$(echo "$CPU" | awk -v i="$ip" '$1==i{print $2; exit}')
    if [ -n "$mv" ] && [ -n "$dv" ]; then
      MP=$(awk -v v="$mv" 'BEGIN{printf "%.0f", v}')
      DP=$(awk -v v="$dv" 'BEGIN{printf "%.0f", v}')
    else MP="-"; DP="-"; fi
    if [ -n "$lv" ] && [ -n "$cv" ] && [ "$cv" != "0" ]; then
      LR=$(awk -v l="$lv" -v c="$cv" 'BEGIN{printf "%.1f", l/c}')
    else LR="-"; fi
    MSG="${MSG}\n- ${U} ${ip}  mem=${MP}% disk=${DP}% load=${LR}x"
  done
}

emit_group "Masters" "192.0.2.21 192.0.2.22 192.0.2.23"
emit_group "Workers (k8s)" "192.0.2.24 192.0.2.25 192.0.2.26"
emit_group "Database - YugabyteDB" "10.0.0.1 10.0.0.1 10.0.0.1"
emit_group "Middleware" "192.0.2.30 10.0.0.1 10.0.0.1"
emit_group "Analytics" "10.0.0.1 10.0.0.1"
emit_group "Web - NGINX" "10.0.0.1"
emit_group "Identity - Keycloak" "192.0.2.12 10.0.0.1"
emit_group "Observability - OpenSearch/Grafana/Prom" "192.0.2.10"
emit_group "Storage - MinIO/SeaweedFS" "192.0.2.11"

if [ "$ALLUP" = "1" ]; then OVR="ALL ${TOTAL} VMs HEALTHY"; else OVR="ISSUES DETECTED"; fi
MSG="${MSG}\n\nOverall: ${OVR}\nHost: 192.0.2.10 | Cluster: acme-prod-logs"

ENC=$(printf '%s' "$MSG" | sed 's/%/%25/g;s/ /%20/g' | awk 'BEGIN{ORS="%0A"} {print}')
wget -q --no-check-certificate --timeout=15 \
  --post-data="chat_id=${TG_CHAT}&text=${ENC}" \
  "https://api.telegram.org/bot${TG_TOKEN}/sendMessage" >/dev/null 2>&1
exit 0
