#!/usr/bin/env bash
# BACKUP -> S3. Full every 7 days, otherwise incremental against the last FULL (a restore needs at most 2 pieces).
#   ./scripts/backup.sh [auto|full]
. "$(dirname "$0")/lib.sh"
load cluster.env .env secrets.env
mode="${1:-auto}"; state="$DATA_ROOT/backup-state"; mkdir -p "$state"
exec 9>"$state/lock"; flock -n 9 || die "another backup is running"
now="$(date +%s)"; ts="$(date -u +%Y%m%dT%H%M%SZ)"
read -r base base_ts < <(cat "$state/last_full" 2>/dev/null || echo "- 0") || true
# 1 hour of tolerance so timer jitter does not push the weekly full back by a day
if [ "$mode" = full ] || [ "$base" = - ] || [ $((now - base_ts)) -ge $((7*86400 - 3600)) ]; then
  kind=full; settings=""
else
  kind=incr; settings=" SETTINGS base_backup = S3(backup_s3, '$base')"
fi
run(){ # synchronous BACKUP: the client exits non-zero on failure
  local out; out="$(ch backup "$1" --receive_timeout 86400)" || return 1
  echo "$out"; [[ "$out" == *BACKUP_CREATED* ]]
}
data(){
  name="$kind-$ts"
  echo "Starting backup: $name${settings:+ (base: $base)}"
  run "BACKUP ALL EXCEPT DATABASES system, information_schema, INFORMATION_SCHEMA$(on_cluster) TO S3(backup_s3, '$name')$settings"
}
if ! data; then
  [ "$kind" = incr ] || die "backup failed: $name"
  # The base may be gone or damaged: take a full backup rather than going days without one
  echo "Incremental backup failed, trying a full backup" >&2
  kind=full; settings=""
  data || die "backup failed: $name"
fi
# Users, roles and grants created through SQL
run "BACKUP TABLE system.users, TABLE system.roles, TABLE system.settings_profiles, TABLE system.row_policies, TABLE system.quotas TO S3(backup_s3, 'access-$ts')" || die "access backup failed"
if [ "$kind" = full ]; then echo "$name $now" > "$state/last_full"; fi
echo "$now" > "$state/last_success"
echo "$(date -u +%FT%TZ) $name ${settings:+base=$base}" >> "$state/history"
echo "Completed: $name"
