#!/usr/bin/env bash
# Node health check. Exits 1 on problems and calls the webhook if set. Run every 5 minutes by a systemd timer.
. "$(dirname "$0")/lib.sh"
load cluster.env .env secrets.env
bad=()
use="$(df --output=pcent "$DATA_ROOT" | tail -1 | tr -dc 0-9)"
if   [ "$use" -ge 85 ]; then bad+=("CRITICAL: disk ${use}% full")
elif [ "$use" -ge 75 ]; then bad+=("WARNING: disk ${use}% full"); fi
[ "${HAS_KEEPER:-1}" = 0 ] || curl -fsS -m 5 http://127.0.0.1:9182/ready >/dev/null || bad+=("CRITICAL: Keeper is not ready")
chk(){ # chk <description> <query expected to return 0>
  local v; v="$(ch monitor "$2" 2>/dev/null)" || { bad+=("CRITICAL: query failed: $1"); return; }
  [ "$v" = 0 ] || bad+=("$1: $v")
}
if ! curl -fsS -m 5 http://127.0.0.1:8123/ping >/dev/null; then bad+=("CRITICAL: ClickHouse does not respond")
else
  chk "CRITICAL: read-only replicated tables" "SELECT count() FROM system.replicas WHERE is_readonly OR is_session_expired"
  chk "WARNING: tables more than 5 minutes behind" "SELECT count() FROM system.replicas WHERE absolute_delay > 300"
  chk "WARNING: tables with replication queue > 500" "SELECT count() FROM system.replicas WHERE queue_size > 500"
  chk "WARNING: partitions with more than 1000 active parts" "SELECT count() FROM (SELECT 1 FROM system.parts WHERE active GROUP BY database, table, partition_id HAVING count() > 1000)"
  chk "WARNING: failing mutations" "SELECT count() FROM system.mutations WHERE NOT is_done AND latest_fail_reason != ''"
  # After an upgrade, log tables whose schema changed remain as query_log_0 etc.
  chk "WARNING: leftover system log tables (docs/UPGRADE.md)" "SELECT count() FROM system.tables WHERE database='system' AND match(name, '_log_[0-9]+\$')"
  if [ "$NODE_ID" = "$BACKUP_NODE_ID" ]; then
    last="$(cat "$DATA_ROOT/backup-state/last_success" 2>/dev/null || echo 0)"
    [ $(( $(date +%s) - last )) -lt 129600 ] || bad+=("CRITICAL: no successful backup in the last 36 hours")
  fi
fi
if [ ${#bad[@]} = 0 ]; then echo "OK node=$NODE_ID disk=${use}%"; exit 0; fi
printf '%s\n' "${bad[@]}" >&2
if [ -n "${ALERT_WEBHOOK_URL:-}" ]; then
  msg="$(printf '%s; ' "${bad[@]}" | tr -d '"\\')"
  curl -fsS -m 10 -H 'Content-Type: application/json' --data "{\"text\":\"ClickHouse node $NODE_ID: $msg\"}" "$ALERT_WEBHOOK_URL" >/dev/null || echo "webhook delivery failed" >&2
fi
exit 1
