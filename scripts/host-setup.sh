#!/usr/bin/env bash
# Ubuntu 24.04 host preparation. Run as root on every VM once cluster.env is ready. Safe to re-run.
#   sudo ./scripts/host-setup.sh [service_user]      (default: clickhouse)
#   sudo ROLE=rustfs ./scripts/host-setup.sh rustfs        (backup host)
set -Eeuo pipefail
[ "$(id -u)" = 0 ] || { echo "root required" >&2; exit 1; }
SVC="${1:-clickhouse}"
ROLE="${ROLE:-clickhouse}"
PODMAN_COMPOSE_VERSION=1.6.0
root="$(cd "$(dirname "$0")/.." && pwd)"
[ -r "$root/cluster.env" ] || { echo "cluster.env not found" >&2; exit 1; }
# shellcheck disable=SC1091
. "$root/cluster.env"
LANGFUSE_ENABLED="${LANGFUSE_ENABLED:-true}"
[ "$LANGFUSE_ENABLED" != true ] || [ -n "${LANGFUSE_CIDR:-}" ] || { echo "LANGFUSE_CIDR is missing in cluster.env (see cluster.env.example)" >&2; exit 1; }

echo "== Packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q podman uidmap passt slirp4netns fuse-overlayfs dbus-user-session \
  pipx curl openssl chrony ufw acl

echo "== Service user: $SVC"
id "$SVC" >/dev/null 2>&1 || useradd --create-home --shell /bin/bash "$SVC"
if ! grep -q "^$SVC:" /etc/subuid || ! grep -q "^$SVC:" /etc/subgid; then
  # Start after existing ranges: overlapping subuids would let containers access each other's files
  start="$(awk -F: 'BEGIN{m=100000}{e=$2+$3; if(e>m)m=e}END{print m}' /etc/subuid /etc/subgid)"
  usermod --add-subuids "$start-$((start+65535))" --add-subgids "$start-$((start+65535))" "$SVC"
fi
loginctl enable-linger "$SVC"          # run at boot and without a login session
sudo -iu "$SVC" env ${PIP_INDEX_URL:+PIP_INDEX_URL="$PIP_INDEX_URL"} pipx install --force "podman-compose==$PODMAN_COMPOSE_VERSION"

echo "== Data directory"
install -d -m 0750 -o "$SVC" -g "$SVC" "$DATA_ROOT"

echo "== Limits and cgroup delegation"
# A rootless container cannot exceed the host limits
cat > /etc/security/limits.d/90-clickhouse.conf <<X
$SVC soft nofile 262144
$SVC hard nofile 524288
$SVC soft nproc 65536
$SVC hard nproc 65536
X
install -d /etc/systemd/system/user@.service.d
cat > /etc/systemd/system/user@.service.d/90-clickhouse.conf <<X
[Service]
Delegate=cpu cpuset io memory pids
LimitNOFILE=262144:524288
TasksMax=infinity
# No swap for the containers. podman-compose ignores memswap_limit, so it is enforced here
MemorySwapMax=0
X

# Every exec and health check is a Podman event: keep them out of the journal, in a small rotated file
install -d /etc/containers/containers.conf.d
printf '[engine]\nevents_logger = "file"\nevents_logfile_max_size = "10m"\n' > /etc/containers/containers.conf.d/90-clickhouse.conf

echo "== Kernel"
cat > /etc/sysctl.d/90-clickhouse.conf <<X
vm.swappiness = 1
vm.max_map_count = 1048576
vm.dirty_background_ratio = 5
vm.dirty_ratio = 15
fs.aio-max-nr = 1048576
kernel.task_delayacct = 1
net.core.somaxconn = 4096
net.ipv4.tcp_max_syn_backlog = 4096
net.ipv4.tcp_keepalive_time = 300
net.ipv4.tcp_keepalive_intvl = 30
net.ipv4.tcp_keepalive_probes = 5
X
sysctl -q --system
echo 'w /sys/kernel/mm/transparent_hugepage/enabled - - - - madvise' > /etc/tmpfiles.d/90-clickhouse.conf
systemd-tmpfiles --create /etc/tmpfiles.d/90-clickhouse.conf

echo "== journald cap and time sync"
install -d /etc/systemd/journald.conf.d
printf '[Journal]\nSystemMaxUse=1G\nSystemKeepFree=5G\nMaxRetentionSec=1month\n' > /etc/systemd/journald.conf.d/90-clickhouse.conf
systemctl restart systemd-journald
systemctl enable --now chrony >/dev/null

echo "== Firewall (ufw)"
# SSH first: otherwise enabling ufw would lock us out
for p in $(sshd -T 2>/dev/null | awk '$1=="port"{print $2}' | sort -u); do ufw allow "$p/tcp" comment ssh >/dev/null; ssh_ok=1; done
[ "${ssh_ok:-0}" = 1 ] || ufw allow 22/tcp comment ssh >/dev/null
allow(){ ufw allow proto tcp from "$1" to any port "$2" comment "$3" >/dev/null; }
nodes=(); for v in $(compgen -v | grep -E '^NODE[0-9]+_IP$'); do nodes+=("${!v}"); done
if [ "$ROLE" = rustfs ]; then
  for n in "${nodes[@]}"; do allow "$n" 9100 rustfs-s3; done
  allow "$ADMIN_CIDR" 9100 rustfs-s3
else
  for n in "${nodes[@]}"; do allow "$n" 9000,9009,9181,9234 ch-cluster; done
  allow "$APP_CIDR" 8123,9000 ch-client
  [ "$LANGFUSE_ENABLED" != true ] || allow "$LANGFUSE_CIDR" 8123,9000 ch-langfuse
  allow "$ADMIN_CIDR" 8123,9000 ch-admin
  allow "$MONITORING_CIDR" 9363,9364 ch-metrics
fi
ufw default deny incoming >/dev/null
ufw --force enable
ufw status numbered

systemctl daemon-reload
echo
echo "Done. Reboot the VM once so the new limits apply to the user session."
