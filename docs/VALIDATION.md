# Checking the configuration

A wrong value is best found before a node is restarted. There are three levels.

| Level | Command | Takes | Changes anything |
|---|---|---|---|
| 1. Files | `./scripts/validate-config.py` | 1 s | No |
| 2. Real start | `./scripts/validate-config.py --start` | 5 to 60 s | No. Throwaway containers without network |
| 3. Running node | `./scripts/healthcheck.sh`, `./scripts/smoke-test.sh` | 1 min | Smoke test: writes to its own test table |

`deploy.sh` and the Ansible role run level 1 by themselves. When it finds an error, **nothing is restarted**.

## When to use which
- After every change to `clickhouse/`, `keeper/`, `compose.yml` or `cluster.env`: level 1.
- Before a new ClickHouse version, and after changes to log tables, merge pools or Keeper: level 2. Change `CLICKHOUSE_VERSION` first, then you test the new version with your files.
- After the deployment of each node: `healthcheck.sh`. Once at the end: `smoke-test.sh`.

Level 2 needs the images and about 4 GB of free memory. Run it on an administration machine rather than on a busy node. With Docker: `--start --engine docker`.

## What level 1 checks
| Area | Checks |
|---|---|
| `cluster.env` | Addresses are valid and different, networks are not open to everybody, the backup node exists, the version is pinned |
| `secrets.env` | Complete, `chmod 600`, every hash belongs to its password, long and different passwords. Values are never printed |
| XML | Valid, correct outer element, every `from_env` variable is passed by `compose.yml` |
| Merge pool | At least 25 slots, **one thread per slot**, all thresholds below the number of slots |
| Memory | Server below its container limit, caches at most a third, per query <= per user < server, spill to disk before the limit |
| Limits | All users together stay below `max_concurrent_queries`, constraints equal the limits |
| Cluster | Server and Keeper know the same Keepers, odd number, `insert_quorum` fits to the replicas, `force_sync` is on |
| Security | No open `listen_host`, every user has a hashed password and a network limit |
| Logs | Every log table has a TTL, no `engine` together with `ttl`, log files are rotated |
| Disk | The reserved space fits to the disk under `DATA_ROOT` |

`FAIL` stops the deployment. `WARN` is allowed, but should have a reason.

## What level 2 adds
It starts one Keeper and one server of the configured version with your files and random passwords, and checks:
1. Both start. If not, it shows the error from the log.
2. A replicated table with a `PROJECTION` can be created, and an INSERT works.
3. The server really uses the numbers from the files.
4. **No obsolete setting** in the profiles, in `merge_tree`, in the server configuration or in Keeper. ClickHouse ignores most of these silently.
5. Every log table that exists has a TTL.

`--old-version 26.8` also lists all defaults that changed since that version. How to use this for an upgrade: [UPGRADE.md](UPGRADE.md#try-the-new-version-first).

Replaced for the test: addresses, passwords, one Keeper instead of three, no reserved disk space, 3 GB of memory. It does **not** test the network between the nodes, S3 or your real data.

## By hand
```bash
xmllint --noout clickhouse/*/*.xml keeper/*.xml                       # only the syntax
podman-compose config                                                 # contains secrets: do not share the output
podman exec clickhouse-server clickhouse extract-from-config \
    --config-file /etc/clickhouse-server/config.xml --key background_pool_size    # one value after merging
```
On a running server:
```sql
SELECT name, value, changed FROM system.server_settings WHERE changed;
SELECT name, value FROM system.merge_tree_settings WHERE changed;
SELECT * FROM system.warnings;
```
`system.warnings` contains hints of ClickHouse itself. Some of them, for example about the kernel, are explained in [HOST.md](HOST.md).

After an edit of `config.d` or `users.d` on a running node, ClickHouse reads the files again by itself. If it rejects them, the old configuration stays active, and the log says why:
```bash
podman unshare grep -iE 'ConfigReloader|Error loading config' $DATA_ROOT/logs/clickhouse-server.err.log | tail
```

## In version control
`--no-env` skips `cluster.env` and `secrets.env`, which are not in the repository. For GitHub Actions:
```yaml
- run: ./scripts/validate-config.py --no-env --start --engine docker
- run: python3 generator/test_chgen.py
```
The second command also checks the files of several other cluster sizes and layouts.
