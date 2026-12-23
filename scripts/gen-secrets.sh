#!/usr/bin/env bash
# Generates secrets on ONE machine. Copy the resulting secrets.env to every VM.
# Safe to re-run: existing values are never changed, only missing ones are added.
set -Eeuo pipefail
umask 077
out="$(cd "$(dirname "$0")/.." && pwd)/secrets.env"
[ -e "$out" ] || echo "# SECRET. Do not commit; keep a copy in your password vault." > "$out"
r(){ openssl rand -hex "${1:-24}"; }
h(){ printf %s "$1" | sha256sum | cut -d' ' -f1; }
has(){ grep -q "^$1=" "$out"; }
add(){ has "$1" || { echo "$1=$2" >> "$out"; echo "added $1"; }; }
for u in ADMIN APP_RW APP_RO LANGFUSE BACKUP MONITOR; do
  has "${u}_PASSWORD" && continue
  ! has "${u}_PASSWORD_SHA256" || { echo "ERROR: ${u}_PASSWORD_SHA256 exists without ${u}_PASSWORD in $out" >&2; exit 1; }
  p="$(r)"
  add "${u}_PASSWORD" "$p"
  add "${u}_PASSWORD_SHA256" "$(h "$p")"
done
add CLUSTER_SECRET "$(r)"
add INTERSERVER_PASSWORD "$(r)"
add KEEPER_IDENTITY "clickhouse:$(r)"
add S3_ACCESS_KEY "$(r 10)"
add S3_SECRET_KEY "$(r)"
echo "Ready: $out"
