#!/usr/bin/env bash
# End-to-end test after installation. Creates and drops a temporary table in app.
# shellcheck disable=SC2015  # ok/ko always succeed
. "$(dirname "$0")/lib.sh"
load .env secrets.env
fail=0; ok(){ echo "  OK   $1"; }; ko(){ echo "  FAIL $1"; fail=1; }
# Set by Ansible for other cluster sizes; the defaults match the manual 3-node installation
n="${REPLICAS:-3}"; total=$((n * ${SHARDS:-1})); mem="${SERVER_MEM_BYTES:-9126805504}"
containers=(clickhouse-server); [ "${HAS_KEEPER:-1}" = 0 ] || containers+=(clickhouse-keeper)
t="smoke_$(date +%s)_$RANDOM"
echo "== Rootless and hardening"
[ "$(podman info --format '{{.Host.Security.Rootless}}')" = true ] && ok rootless || ko rootless
for c in "${containers[@]}"; do
  pid="$(podman inspect -f '{{.State.Pid}}' $c)"      # read from outside: newer images have no shell
  [ "$(podman unshare stat -c %u "/proc/$pid")" = 101 ] && ok "$c UID 101" || ko "$c UID"
  [ "$(podman top $c huser | tail -1)" != root ] && ok "$c is not root on the host" || ko "$c host user"
  [ "$(podman inspect -f '{{.HostConfig.ReadonlyRootfs}}' $c)" = true ] && ok "$c read-only rootfs" || ko "$c rootfs"
done
pid="$(podman inspect -f '{{.State.Pid}}' clickhouse-server)"; cg="/sys/fs/cgroup$(sed -n 's/^0:://p' "/proc/$pid/cgroup")"
[ "$(cat "$cg/memory.max" "${cg%/*}/memory.max" 2>/dev/null | grep -m1 -v max)" = "$mem" ] && ok "memory limit" || ko "memory limit"
[ "$(podman unshare awk '/^Max open files/{print $4}' "/proc/$pid/limits")" = 262144 ] && ok nofile || ko nofile
[ "$(systemctl show "user@$(id -u).service" -p MemorySwapMax --value)" = 0 ] && ok "no swap" || ko "swap limit (re-run host-setup.sh and reboot)"
echo "== Cluster"
[ "$(ch admin "SELECT uniqExact(hostName(), getMacro('replica')) FROM clusterAllReplicas('ch_cluster', system.one)")" = "$total" ] && ok "$total nodes reachable" || ko "node count"
cleanup(){ local db; for db in app langfuse; do ch admin "DROP TABLE IF EXISTS $db.$t SYNC" >/dev/null 2>&1 || true; done; }
trap cleanup EXIT
ch app_rw "CREATE TABLE app.$t (id UInt64) ENGINE = ReplicatedMergeTree ORDER BY id" >/dev/null && ok "app_rw DDL" || ko "app_rw DDL"
ch app_rw "INSERT INTO app.$t SELECT number FROM numbers(1000)" && ok "quorum INSERT" || ko INSERT
ch admin "SYSTEM SYNC REPLICA ON CLUSTER ch_cluster app.$t" >/dev/null || ko sync
[ "$(ch admin "SELECT countIf(c=1000) FROM (SELECT getMacro('replica') r, count() c FROM clusterAllReplicas('ch_cluster', app.$t) GROUP BY r)")" = "$n" ] && ok "data on $n replicas" || ko "data on $n replicas"
if [ "${LANGFUSE_ENABLED:-true}" = true ]; then
  [ "$(ch langfuse "SELECT uniqExact(hostName()) FROM clusterAllReplicas('default', system.processes)" 2>/dev/null)" = "$n" ] && ok "cluster alias for Langfuse" || ko "cluster alias for Langfuse"
  ch langfuse "CREATE TABLE langfuse.$t ON CLUSTER default (id UInt64) ENGINE = ReplicatedMergeTree ORDER BY id" >/dev/null && ch langfuse "INSERT INTO langfuse.$t VALUES (1)" && ok "langfuse DDL and quorum INSERT" || ko "langfuse DDL and quorum INSERT"
fi
echo "== Access control"
if [ "${LANGFUSE_ENABLED:-true}" = true ]; then
  ch app_ro "SELECT count() FROM langfuse.$t" >/dev/null 2>&1 && ko "app_ro can read langfuse" || ok "app_ro cannot read langfuse"
  ch langfuse "SELECT count() FROM app.$t" >/dev/null 2>&1 && ko "langfuse can read app" || ok "langfuse cannot read app"
fi
ch app_ro "INSERT INTO app.$t VALUES (1)" >/dev/null 2>&1 && ko "app_ro can write" || ok "app_ro cannot write"
ch app_rw "SELECT * FROM url('http://169.254.169.254/', LineAsString)" >/dev/null 2>&1 && ko "url() allowed" || ok "url() blocked"
[ "$(curl -s -o /dev/null -w '%{http_code}' -m 5 "http://$NODE_IP:8123/?query=SELECT%201")" != 200 ] && ok "no access without password" || ko "access without password"
[ $fail = 0 ] && echo "ALL TESTS PASSED" || { echo "SOME TESTS FAILED"; exit 1; }
