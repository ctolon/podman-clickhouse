#!/usr/bin/env bash
# Run on the backup host as the service user (NOT root). RUSTFS_ROOT defaults to DATA_ROOT
. "$(cd "$(dirname "$0")/.." && pwd)/scripts/lib.sh"
[ "$(id -u)" != 0 ] || die "do not run as root"
load cluster.env secrets.env
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
RUSTFS_ROOT="${RUSTFS_ROOT:-$DATA_ROOT}"
[ ! -e "$RUSTFS_ROOT/keeper" ] && [ ! -e "$HOME/.config/systemd/user/clickhouse-cluster.service" ] || die "this machine runs ClickHouse; the backup storage needs its own machine"
for d in data logs; do
  [ -d "$RUSTFS_ROOT/$d" ] || mkdir -m 0750 "$RUSTFS_ROOT/$d"
  [ "$(podman unshare stat -c %u:%g "$RUSTFS_ROOT/$d")" = 10001:10001 ] || podman unshare chown -R 10001:10001 "$RUSTFS_ROOT/$d"
done
(umask 077; printf 'RUSTFS_ROOT=%s\nS3_ACCESS_KEY=%s\nS3_SECRET_KEY=%s\n' "$RUSTFS_ROOT" "$S3_ACCESS_KEY" "$S3_SECRET_KEY" > "$ROOT/rustfs/.env")
u="$HOME/.config/systemd/user"; mkdir -p "$u"
sed "s|@ROOT@|$ROOT/rustfs|g; s|^Description=.*|Description=RustFS backup storage|" "$ROOT/systemd/clickhouse-cluster.service" > "$u/rustfs.service"
systemctl --user daemon-reload
systemctl --user enable rustfs.service
systemctl --user restart rustfs.service
for _ in $(seq 30); do curl -fsS -m 3 http://127.0.0.1:9100/health/ready >/dev/null 2>&1 && break; sleep 2; done
"$ROOT/rustfs/init-bucket.sh"
