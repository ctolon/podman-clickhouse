#!/usr/bin/env bash
# Restores a backup into a NEW database; never touches existing data.
#   ./scripts/restore.sh <backup_name> <target_db> [base_full_backup] [source_db=app]
# The 3rd argument is required for incrementals (the base= value in the history file).
. "$(dirname "$0")/lib.sh"
load .env secrets.env
name="${1:-}"; dst="${2:-}"; base="${3:-}"; src="${4:-app}"
[[ "$name" =~ ^(full|incr)-[0-9TZ]+$ && "$dst" =~ ^[A-Za-z_][A-Za-z0-9_]*$ && "$src" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] \
  || die "usage: $0 <full-...|incr-...> <target_db> [full-...] [source_db]"
[[ -z "$base" || "$base" =~ ^full-[0-9TZ]+$ ]] || die "invalid base backup: $base"
[[ "$name" != incr-* || -n "$base" ]] || die "an incremental backup needs its base full backup as 3rd argument"
[ "$(ch admin "SELECT count() FROM system.databases WHERE name='$dst'")" = 0 ] || die "$dst already exists"
ch admin "CREATE DATABASE $dst ON CLUSTER ch_cluster ENGINE = Replicated('/clickhouse/databases/$dst', '{shard}', '{replica}')"
ch admin "RESTORE DATABASE $src AS $dst$(on_cluster) FROM S3(backup_s3, '$name') SETTINGS create_database = 'if-not-exists', allow_different_database_def = true${base:+, base_backup = S3(backup_s3, '$base')}" --receive_timeout 86400 \
  || die "restore failed; to remove the partial target run: DROP DATABASE $dst ON CLUSTER ch_cluster SYNC"
ch admin "SELECT _shard_num AS shard, table, sum(rows) AS rows, formatReadableSize(sum(bytes_on_disk)) AS size FROM cluster('ch_cluster', system.parts) WHERE active AND database='$dst' GROUP BY shard, table ORDER BY shard, table FORMAT PrettyCompact"
