#!/usr/bin/env bash
# clickhouse-client on this node: ./scripts/client.sh [user=admin] ["query"]
. "$(dirname "$0")/lib.sh"
load .env secrets.env
user="${1:-admin}"
if [ -n "${2:-}" ]; then ch "$user" "$2"; exit; fi
var="$(tr '[:lower:]' '[:upper:]' <<<"$user")_PASSWORD"
[ -n "${!var:-}" ] || die "unknown user $user"
export CLICKHOUSE_PASSWORD="${!var}"
# shellcheck disable=SC2034  # read by lib.sh
CLIENT_OPTS=(-it)
client_container --host 127.0.0.1 --user "$user" --history_file /tmp/.history
