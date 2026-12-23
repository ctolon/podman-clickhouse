# Host requirements and tuning

`scripts/host-setup.sh` applies everything here except the disk layout and the hypervisor settings. It is safe to re-run. Reboot once after the first run.

## Packages (Ubuntu 24.04)
| Package | Why |
|---|---|
| `podman` | Container engine (4.9 in Ubuntu 24.04) |
| `uidmap` | `newuidmap`/`newgidmap`, required for rootless user namespaces |
| `passt`, `slirp4netns` | Rootless networking for anything not on the host network |
| `fuse-overlayfs` | Fallback storage driver when native rootless overlay is unavailable |
| `dbus-user-session` | `systemctl --user`, cgroup limits and health check timers |
| `pipx` | Installs pinned `podman-compose` 1.6.0 (the Ubuntu package is too old for `x-podman.in_pod`) |
| `chrony` | Time sync. Clock skew breaks TTLs, `now()` and log correlation |
| `ufw` | Firewall |
| `curl`, `openssl`, `acl` | Scripts and permission debugging |

Requirements: cgroup v2 (Ubuntu default), x86-64 with SSE4.2 or ARMv8.2+, and outbound HTTPS to Docker Hub, PyPI and the Ubuntu mirrors during installation.

## Kernel parameters
Written to `/etc/sysctl.d/90-clickhouse.conf`.

| Parameter | Value | Reason |
|---|---|---|
| `vm.swappiness` | 1 | Keeps the OS from swapping. The containers cannot swap at all (see Limits) |
| `vm.max_map_count` | 1048576 | ClickHouse maps many files and memory regions. The limit causes misleading "cannot allocate memory" errors |
| `vm.dirty_background_ratio` | 5 | Starts writeback early, so merges do not build up large flushes |
| `vm.dirty_ratio` | 15 | Limits stalls that would delay Keeper fsync |
| `fs.aio-max-nr` | 1048576 | Room for asynchronous direct I/O |
| `kernel.task_delayacct` | 1 | Enables per-query I/O wait metrics; ClickHouse warns when it is off |
| `net.core.somaxconn` | 4096 | Accept queue for connection bursts |
| `net.ipv4.tcp_max_syn_backlog` | 4096 | Same, for half-open connections |
| `net.ipv4.tcp_keepalive_time` / `_intvl` / `_probes` | 300 / 30 / 5 | Detects dead peers in about 7.5 minutes instead of 2 hours |

Transparent huge pages are set to `madvise` through `/etc/tmpfiles.d/90-clickhouse.conf`. `always` causes latency spikes and extra memory use.

`vm.overcommit_memory` stays at the Ubuntu default (0). Do not set it to 2: ClickHouse reserves far more virtual memory than it uses.

Check the live values:
```bash
sysctl vm.swappiness vm.max_map_count kernel.task_delayacct
cat /sys/kernel/mm/transparent_hugepage/enabled     # expect [madvise]
```

## Limits and systemd
A rootless container cannot exceed the limits of its user, so they are raised on the host.

| File | Setting |
|---|---|
| `/etc/security/limits.d/90-clickhouse.conf` | `nofile` 262144/524288, `nproc` 65536. `compose.yml` sets the same `nproc`: a container with a higher limit cannot be entered with `podman exec` from a login session |
| `/etc/systemd/system/user@.service.d/90-clickhouse.conf` | Same `nofile`, no task limit, `MemorySwapMax=0` (containers never swap), delegates `cpu cpuset io memory pids` |
| `/etc/systemd/journald.conf.d/90-clickhouse.conf` | Journal capped at 1 GB and one month |
| `/etc/containers/containers.conf.d/90-clickhouse.conf` | Podman events go to a 10 MB rotated file instead of the journal. Health checks alone create thousands per day |
| `loginctl enable-linger` | Containers start at boot and survive logout |

Without delegation the memory limits in `compose.yml` would not be enforced. `deploy.sh` checks this and stops if it is missing.

## Disk
- Mount a dedicated disk at `DATA_ROOT` with ext4 or XFS and `noatime`:
  ```
  UUID=<uuid>  /srv/clickhouse  ext4  defaults,noatime  0 2
  ```
- Do not use `nobarrier`: Keeper and quorum writes rely on durable fsync.
- Use SSD-backed storage. Keeper calls fsync on every write batch, and slow fsync looks like random session loss. If you have a second fast disk, mount it at `$DATA_ROOT/keeper`.
- Avoid NFS and other network file systems for `DATA_ROOT`.
- On virtual disks use the `none` or `mq-deadline` I/O scheduler (`cat /sys/block/<dev>/queue/scheduler`).
- Container images live in the service user's home directory. Keep at least 10 GB free there.

## Hypervisor
- Place the three VMs on different physical hosts (anti-affinity). Otherwise one host failure stops the cluster.
- Reserve the full 12 GB of RAM and disable ballooning.
- Expose the host CPU model to the guest so ClickHouse can use AVX2.
- Do not take memory snapshots of running nodes; the pause drops Keeper sessions.

## Different or changed machine size
Do not edit the memory values one by one: they depend on each other. Calculate them:
```bash
./generator/chgen.py plan --ram-gb 24 --cpus 8 --disk-gb 1000
```

| Value | 12 GB, 4 CPU | 24 GB, 8 CPU | 32 GB, 8 CPU | 64 GB, 16 CPU |
|---|---|---|---|---|
| Server container | 8704 MiB | 17408 MiB | 24576 MiB | 53504 MiB |
| Keeper container | 2048 MiB | 4096 MiB | 4096 MiB | 4096 MiB |
| `max_server_memory_usage` | 7168 MiB | 14336 MiB | 20239 MiB | 44062 MiB |
| Application, per query | 3072 MiB | 6144 MiB | 8673 MiB | 18883 MiB |
| Application, per user | 4096 MiB | 8192 MiB | 11565 MiB | 25178 MiB |
| Application, spill to disk | 1536 MiB | 3072 MiB | 4336 MiB | 9441 MiB |

Then create the files with the [generator](GENERATOR.md) or [Ansible](../ansible/README.md) and deploy node by node. All formulas: [SIZING.md](SIZING.md). For Langfuse, set `CLICKHOUSE_MAX_BYTES_BEFORE_EXTERNAL_GROUP_BY` to the new spill value in bytes.

## Firewall
| Port | Service | Open to |
|---|---|---|
| 8123, 9000 | HTTP, native | `APP_CIDR`, `LANGFUSE_CIDR`, `ADMIN_CIDR` (9000 also to the nodes) |
| 9009 | Replication | Nodes |
| 9181, 9234 | Keeper client, Raft | Nodes |
| 9005 | PostgreSQL protocol, off by default ([POSTGRES_JDBC.md](POSTGRES_JDBC.md)) | `APP_CIDR` |
| 9363, 9364 | Metrics (server, Keeper) | `MONITORING_CIDR` |
| 9182 | Keeper readiness | Localhost checks only, blocked by ufw |
| 9100 | RustFS, on the backup host | Nodes, `ADMIN_CIDR` |

Everything else inbound is denied except the detected SSH port. The script only adds rules, so remove old ones yourself after changing a CIDR (`ufw status numbered`, `ufw delete <n>`).
