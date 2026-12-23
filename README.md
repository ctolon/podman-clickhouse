# ClickHouse on rootless Podman

The files in this repository are for 1 shard with 3 replicas on three Ubuntu 24.04 VMs (4 CPU, 12 GB RAM, 500 GB disk each). For other sizes, layouts or distributions use the [generator](docs/GENERATOR.md) or [Ansible](ansible/README.md). Every VM runs one ClickHouse server and one ClickHouse Keeper. The cluster keeps reading and writing with one VM down. With two VMs down it only serves reads.

> **No TLS.** Passwords and data cross the network in clear text. Use this on a trusted private network only and never expose the ports to the internet.

| Document | Contents |
|---|---|
| [AGENTS.md](AGENTS.md) | Start here to operate the cluster, as a person or with an AI agent |
| [docs/INSTALLATION.md](docs/INSTALLATION.md) | Step by step, from empty machines to go-live |
| [ansible/README.md](ansible/README.md) | Installing and operating with Ansible, any size and number of nodes |
| [docs/GENERATOR.md](docs/GENERATOR.md) | Creating the files for another machine size or layout |
| [docs/SIZING.md](docs/SIZING.md) | How every resource value is calculated, replicas and shards |
| [docs/CONFIG_REFERENCE.md](docs/CONFIG_REFERENCE.md) | Every setting in the XML files: importance, default, how to choose it. Logging in detail |
| [docs/VALIDATION.md](docs/VALIDATION.md) | Checking the configuration before a deployment |
| [docs/OBSERVABILITY.md](docs/OBSERVABILITY.md) | Log retention, logs to the container output, Prometheus, profiling |
| [docs/COMPRESSION.md](docs/COMPRESSION.md) | Codecs and data types: what to set and how to measure |
| [docs/HOST.md](docs/HOST.md) | Packages, kernel parameters, limits, disk, firewall |
| [docs/LANGFUSE.md](docs/LANGFUSE.md) | Sharing the cluster between analytics and Langfuse v4 fed by LiteLLM |
| [docs/WITHOUT_LANGFUSE.md](docs/WITHOUT_LANGFUSE.md) | What to leave out for a pure analytics cluster |
| [docs/CONNECTING.md](docs/CONNECTING.md) | Clients, failover, load balancing, pooling: Python, Node.js, Rust, Go, CLI, DBeaver |
| [docs/LOAD_BALANCING.md](docs/LOAD_BALANCING.md) | HAProxy and keepalived for production: complete files, TLS, maintenance |
| [docs/POSTGRES_JDBC.md](docs/POSTGRES_JDBC.md) | JDBC, and how to turn on the PostgreSQL protocol |
| [docs/USERS.md](docs/USERS.md) | Users, roles, limits |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | Daily commands, backup and restore, monitoring, password rotation, node replacement |
| [docs/UPGRADE.md](docs/UPGRADE.md) | ClickHouse, OS and Podman upgrades, rollback |
| [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) | Symptoms, causes, fixes |
| [docs/LOADTEST.md](docs/LOADTEST.md) | Load and failure tests |
| [console/README.md](console/README.md) | Optional web console. A separate project with its own compose file |

## Installation
Complete guide with checklist, ports, disk and restricted networks: [docs/INSTALLATION.md](docs/INSTALLATION.md). The short version for three Ubuntu 24.04 VMs:
```bash
# once
cp cluster.env.example cluster.env && ./scripts/gen-secrets.sh     # edit cluster.env, copy the directory to all machines
# on every VM
sudo ./scripts/host-setup.sh && sudo reboot
./scripts/deploy.sh <1|2|3>                                        # as the user clickhouse
# on one VM
./scripts/init-db.sh && ./scripts/smoke-test.sh
```

## Connecting applications
Give the client all three addresses, node 1 first, and let it fail over. Langfuse prefers node 2 and backups run on node 3, which keeps the workloads apart. HTTP is 8123, native is 9000. For health checks use `GET :8123/replicas_status`, which returns 503 when the replica lags too far behind.

| User | Purpose | Allowed from |
|---|---|---|
| `app_rw` | Read, write and DDL in `app` | `APP_CIDR` |
| `app_ro` | Read `app` | `APP_CIDR` |
| `langfuse` | Langfuse v4, only in `langfuse` ([setup](docs/LANGFUSE.md)) | `LANGFUSE_CIDR` |
| `admin` | Administration | `ADMIN_CIDR`, localhost |
| `monitor` | Read `system.*` | `MONITORING_CIDR` |
| `backup` | Take backups | localhost |

All users are also accepted from the three node IPs, because `cluster()` queries travel between nodes under the user's own identity.

```sql
-- app is a Replicated database: omit ON CLUSTER, DDL reaches all nodes by itself
CREATE TABLE app.events (ts DateTime, user_id UInt64, payload String)
ENGINE = ReplicatedMergeTree
PARTITION BY toYYYYMM(ts) ORDER BY (user_id, ts);
```
- Use `ReplicatedMergeTree`, not `MergeTree`. Plain `MergeTree` data is not replicated.
- `app_rw` INSERTs are acknowledged once 2 of 3 replicas have the data. The third may lag briefly, so a client that must read its own writes should stay on one node. `admin` INSERTs do not wait for a quorum.
- An INSERT that times out may still complete. Design retries accordingly.
- Application users cannot use `url()`, `s3()` or `file()`.

## Design
| Topic | Choice |
|---|---|
| Rootless | Containers run as UID 101, mapped to an unprivileged subuid on the host. No capabilities, no privilege escalation, read-only root filesystem |
| File ownership | `deploy.sh` runs `podman unshare chown -R 101:101` on the data directories (RustFS: 10001) |
| Network | Host network: no NAT overhead, real client IPs, ufw rules apply |
| Memory | Server container 8.5 GB (internal limit 7 GB; application users 3 GB per query and 4 GB in total, spilling to disk above 1.5 GB), Keeper 2 GB, OS about 1.5 GB |
| Disk | ClickHouse keeps 50 GB free. Warnings at 75% and 85% |
| Users | Built-in users in `users.d`. Users created with SQL are stored in Keeper and shared by all nodes |

| Log | Limit |
|---|---|
| Server log files | 100 MB x 10 per file type, compressed |
| Keeper log files | 50 MB x 5 per file type, compressed |
| Container stdout | 20 MB per container |
| journald | 1 GB |
| `system.*_log` tables | TTL of 3 to 14 days (`backup_log` 90); 14 high-volume tables disabled |
