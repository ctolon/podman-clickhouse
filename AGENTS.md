# Operating this ClickHouse cluster

For AI agents and for people new to ClickHouse. It tells you which document answers which question, what is safe, and what needs a human decision.

## The system in one minute
- Three VMs, one shard, three replicas. **Every node holds all data.** Each VM runs `clickhouse-server` and `clickhouse-keeper` in rootless Podman.
- Keeper stores the metadata of replication. It needs a **majority (2 of 3)**. Without it the tables are read-only.
- One node may be down at any time. **Two nodes down stop all writes.** That is why every change happens on one node at a time.
- INSERTs of `app_rw` and `langfuse` are confirmed when 2 replicas have them.
- There is no load balancer for analytics clients: they try the nodes in order. Langfuse has a proxy.
- There is no TLS. The private network is the protection.
- Other sizes and layouts exist. Check `SHARDS`, `REPLICAS` and `NODE_ID` in `.env` before you assume the above.

## Find the answer
| Question | Document |
|---|---|
| Something is broken | [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) |
| Backup, restore, passwords, replacing a VM | [docs/OPERATIONS.md](docs/OPERATIONS.md) |
| New version of ClickHouse, OS, Podman | [docs/UPGRADE.md](docs/UPGRADE.md) |
| Connecting clients, load balancing, pools | [docs/CONNECTING.md](docs/CONNECTING.md), [docs/POSTGRES_JDBC.md](docs/POSTGRES_JDBC.md) |
| Load balancer for all clients | [docs/LOAD_BALANCING.md](docs/LOAD_BALANCING.md) |
| Is my configuration correct? | [docs/VALIDATION.md](docs/VALIDATION.md) |
| Log retention, Prometheus, slow query, profiling | [docs/OBSERVABILITY.md](docs/OBSERVABILITY.md) |
| Tables too large, codecs | [docs/COMPRESSION.md](docs/COMPRESSION.md) |
| Users, rights, limits | [docs/USERS.md](docs/USERS.md) |
| Why is this value 7 GB? Is the machine big enough? | [docs/SIZING.md](docs/SIZING.md) |
| What does this XML setting do? Logging | [docs/CONFIG_REFERENCE.md](docs/CONFIG_REFERENCE.md) |
| Installing | [docs/INSTALLATION.md](docs/INSTALLATION.md) |
| Another machine size or number of nodes | [docs/GENERATOR.md](docs/GENERATOR.md), [ansible/README.md](ansible/README.md) |
| Operating system, kernel, firewall | [docs/HOST.md](docs/HOST.md) |
| Langfuse, LiteLLM | [docs/LANGFUSE.md](docs/LANGFUSE.md), [docs/WITHOUT_LANGFUSE.md](docs/WITHOUT_LANGFUSE.md) |
| Load and failure tests | [docs/LOADTEST.md](docs/LOADTEST.md) |
| Web console (optional, separate) | [console/README.md](console/README.md) |

## Where things are
| Path | Contents |
|---|---|
| `clickhouse/config.d/`, `clickhouse/users.d/` | Server configuration, built-in users and profiles |
| `keeper/`, `compose.yml` | Keeper, containers and memory limits |
| `cluster.env`, `secrets.env` | Addresses and networks; passwords. Not in version control |
| `.env`, `~/.config/systemd/user/` | **Generated** by `deploy.sh`. Never edit |
| `scripts/` | All operations. Prefer them over your own commands |
| `generator/chgen.py` | The only place with sizing formulas |
| `ansible/` | Uses the same files and the generator |

If the cluster was installed with Ansible, change the repository or `group_vars` and run `site.yml`. Changes made on a node are overwritten.

## Always first
```bash
./scripts/healthcheck.sh
./scripts/client.sh admin "SELECT hostName(), version(), uptime() FROM clusterAllReplicas('ch_cluster', system.one)"
./scripts/client.sh admin "SELECT database, table, is_readonly, absolute_delay, queue_size, active_replicas FROM system.replicas WHERE is_readonly OR absolute_delay > 30 OR queue_size > 20 OR active_replicas < total_replicas"
```

## What you may do
| Level | Examples |
|---|---|
| **Free**: reads only | `SELECT` on `system.*`, `healthcheck.sh`, `validate-config.py`, logs, `chgen.py plan`, `ansible-playbook preview.yml`, `site.yml --check` |
| **Careful**: one node, healthy cluster, tell the user | `deploy.sh`, restart of one node, `backup.sh`, `restore.sh` into a new database, `SYSTEM RESTART REPLICA`, `KILL QUERY` |
| **Ask a human first, every time** | `DROP`, `TRUNCATE`, `DELETE`, `DROP PARTITION`, `SYSTEM DROP REPLICA`, `SYSTEM RESTORE REPLICA`, upgrades, users and grants, firewall, anything on two nodes, `chload.py` |
| **Never** | See below |

## Never
1. Never restart, stop or deploy a second node before the first one is healthy again.
2. Never delete `DATA_ROOT`, a Keeper directory or files in it to "fix" something.
3. Never change `KEEPER_IDENTITY`, a `NODE_ID` or a replica name on an existing cluster.
4. Never use `sudo chown` or `chmod 777` on the data. Use `podman unshare`.
5. Never print, log or commit `secrets.env` or `.env`.
6. Never open ports to more networks or disable the firewall to test something.
7. Never create tables with `MergeTree`. Use `ReplicatedMergeTree`, without `ON CLUSTER` in `app` and `langfuse`.
8. Never change tables in the database `langfuse`. Langfuse owns them.
9. Never raise one memory limit alone. Calculate with `chgen.py plan`.
10. Never call a change finished without `healthcheck.sh` on every node.

## Procedure for every change
1. Find the document above and read the section completely.
2. Run the three commands from "Always first". If the cluster is not healthy, repair it before changing anything.
3. Tell the user what you will change, on which node, and how to undo it.
4. Change one node. Run `healthcheck.sh`. Continue with the next only if it prints OK.
5. After configuration changes run `smoke-test.sh` once. Report what you ran and what it printed.

If the documents do not cover a situation, collect information with read-only commands and ask. Do not try things out on production.

## Terms that mislead
| Term | Meaning here |
|---|---|
| Replica | A full copy, not a backup. A `DROP` is replicated within a second |
| Part | A piece of a table on disk. Many small parts mean INSERTs that are too small |
| Merge | Background work that combines parts. Normal, not a problem |
| Mutation | `ALTER ... UPDATE/DELETE`. Rewrites parts, expensive |
| `Replicated` database | Replicates **table definitions**. `ReplicatedMergeTree` replicates **data**. You need both |
| Read-only table | Keeper is not reachable. Repair Keeper, not the table |

## Changing this repository
- All files are in English, plain ASCII.
- Formulas change only in `generator/chgen.py`, together with [docs/SIZING.md](docs/SIZING.md).
- After editing `clickhouse/`, `keeper/`, `compose.yml` or the generator: `./generator/test_chgen.py`.
- After every change to a configuration file: `./scripts/validate-config.py`.
- After editing scripts: `shellcheck -x scripts/*.sh`. After editing Ansible: `ansible-playbook preview.yml`.

Task-specific instructions for Claude Code are in `.claude/skills/`. They are plain Markdown, so any other agent or person can use them as checklists.
