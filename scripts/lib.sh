# shellcheck shell=bash
# Shared helpers, sourced by the other scripts.
set -Eeuo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PATH="$HOME/.local/bin:$PATH"
CONTAINER=clickhouse-server
CLIENT_OPTS=()
die(){ echo "ERROR: $*" >&2; exit 1; }
load(){
  local f
  for f in "$@"; do
    [ -r "$ROOT/$f" ] || die "$f not found (see README: Installation)"
    set -a
    # shellcheck disable=SC1090
    . "$ROOT/$f"
    set +a
  done
}
# client_container <client args>; more podman options in the array CLIENT_OPTS. It is clickhouse-client in its own short-lived container, with the
# image of the running server. Not "podman exec": the server of 26.12 isolates itself, and an old crun cannot enter it
client_container(){
  local image
  image="$(podman inspect -f '{{.ImageName}}' "$CONTAINER")" || return 1
  podman run --rm --pull=never --network host --user 101:101 --read-only --tmpfs /tmp --cap-drop all \
    --security-opt no-new-privileges --memory 512m --log-driver none -e CLICKHOUSE_PASSWORD \
    "${CLIENT_OPTS[@]}" --entrypoint clickhouse-client "$image" "$@"
}
# ch <user> <query> [client args]; the password goes through CLICKHOUSE_PASSWORD, never argv
ch(){
  local user="$1" query="$2" pw; shift 2
  case "$user" in
    admin) pw="$ADMIN_PASSWORD";; app_rw) pw="$APP_RW_PASSWORD";; app_ro) pw="$APP_RO_PASSWORD";;
    langfuse) pw="$LANGFUSE_PASSWORD";;
    backup) pw="$BACKUP_PASSWORD";; monitor) pw="$MONITOR_PASSWORD";; *) die "unknown user $user";;
  esac
  CLICKHOUSE_PASSWORD="$pw" client_container \
    --host 127.0.0.1 --user "$user" "$@" --query "$query"
}
# Empty on one shard. With several shards, backup and restore must run on all of them
on_cluster(){ [ "${SHARDS:-1}" -le 1 ] || printf ' ON CLUSTER ch_cluster'; }
