# Troubleshooting

## Start here
```bash
./scripts/healthcheck.sh
podman ps -a
podman logs --tail 50 clickhouse-server
podman unshare tail -n 100 $DATA_ROOT/logs/clickhouse-server.err.log
podman unshare tail -n 100 $DATA_ROOT/keeper-logs/clickhouse-keeper.err.log
curl -s http://127.0.0.1:9182/ready
```
If a command cannot reach the user bus after `sudo -iu`, run `export XDG_RUNTIME_DIR=/run/user/$(id -u)`.

## Startup
| Symptom | Cause and fix |
|---|---|
| `clickhouse-server` restarts in a loop, log says `All connection tries failed while connecting to ZooKeeper` | No Keeper quorum. The server needs Keeper at startup because SQL users are stored there. Start a second node; check ports 9181 and 9234 between nodes |
| `deploy.sh`: `cgroup controller ... is not delegated` or `nofile limit too low` | The VM was not rebooted after `host-setup.sh` |
| `deploy.sh`: `... is not configured on this VM` | Wrong node_id, or wrong IP in `cluster.env` |
| `Permission denied` under `/var/lib/clickhouse` | Wrong owner. Stop the node and run the repair command in [OPERATIONS.md](OPERATIONS.md#file-ownership) |
| `MISMATCHING_USERS_FOR_PROCESS_AND_DATA` | Same cause: the data directory is not owned by container UID 101 |
| `Address already in use` | Another process holds the port: `ss -ltnp`, or a leftover container: `podman ps -a` |
| `number_of_free_entries_in_pool...` in the log | The thresholds in `50-merge-tree.xml` do not fit the pool size. On `CREATE TABLE ... PROJECTION` with the value 20 or 25: the pool has fewer than 25 slots, see `30-resources.xml` |
| `podman exec`: `setrlimit RLIMIT_NPROC: Operation not permitted` | The container has a higher process limit than your login session. Keep `nproc` in `compose.yml` at 65536, and check `ulimit -Hu` |
| Containers missing after a reboot | Lingering is off: `loginctl show-user clickhouse -p Linger`, then `sudo loginctl enable-linger clickhouse` |

## Keeper
| Symptom | Cause and fix |
|---|---|
| Tables are read-only, `KEEPER_EXCEPTION` | Quorum lost. Check `/ready` on all nodes and bring back a second Keeper. Tables recover by themselves |
| `Coordination error: Out of Memory`, or `Processing requests refused because of max_memory_usage_soft_limit` | Keeper is at its memory limit. Raise `max_memory_usage_soft_limit` and `mem_limit` together, and look for too many tables or parts |
| Frequent `Session expired` | Slow fsync or CPU starvation. Check `iostat -x 1` (`w_await`) and CPU steal in `top` |
| `Not authenticated` | `KEEPER_IDENTITY` differs from the one used at installation. Restore the original value |

If one Keeper has a corrupt disk while the other two are healthy, stop that node, move `$DATA_ROOT/keeper/coordination` aside with `podman unshare mv`, and start it again. It copies the state from the leader. Never do this on two nodes.

## Replication
```sql
SELECT database, table, is_readonly, absolute_delay, queue_size, active_replicas, total_replicas
FROM system.replicas ORDER BY absolute_delay DESC;

SELECT table, type, num_tries, last_exception, postpone_reason
FROM system.replication_queue WHERE num_tries > 5 OR last_exception != '' LIMIT 20;
```
| Symptom | Fix |
|---|---|
| Still read-only after Keeper is back | `SYSTEM RESTART REPLICA app.t` |
| `There are too many suspicious parts` or metadata lost in Keeper | `SYSTEM RESTORE REPLICA app.t` works on a read-only table whose Keeper metadata is gone. For local damage, replace the node |
| `Connection refused` or 401 on port 9009 | Firewall, or `INTERSERVER_PASSWORD` differs between nodes |
| Queue grows without errors | The node cannot keep up. Check disk and CPU; fetches are capped at 100 MiB/s in `30-resources.xml` |

### Replication queue is stuck
A long queue after an outage is normal, as long as it gets shorter. It is **stuck** when both are true for some minutes:
```sql
SELECT table, queue_size, inserts_in_queue, merges_in_queue, absolute_delay FROM system.replicas WHERE queue_size > 20;   -- does not shrink
SELECT metric, value FROM system.metrics WHERE metric IN ('BackgroundMergesAndMutationsPoolTask', 'BackgroundMergesAndMutationsPoolSize', 'ReplicatedFetch');
-- Task = Size, and ReplicatedFetch stays 0
```
Proof: threads that wait inside `addFuturePartIfNotCoveredByThem`:
```sql
SELECT thread_name, count() FROM system.stack_trace
WHERE arrayExists(x -> demangle(addressToSymbol(x)) LIKE '%addFuturePartIfNotCoveredByThem%', trace)
GROUP BY thread_name SETTINGS allow_introspection_functions = 1;
```
**Repair:** restart this one node (`./scripts/deploy.sh <node_id>`). The queue is kept in Keeper and continues; no data is lost. `SYSTEM STOP MERGES` did not help in our test.

**Prevent:** `background_merges_mutations_concurrency_ratio` must be 1, with one thread for every slot. See [SIZING.md](SIZING.md#2-cpu). `./scripts/validate-config.py` reports other values.

## Writes
| Error | Cause and fix |
|---|---|
| INSERT hangs, then times out | Fewer than 2 replicas are available, or there is no Keeper quorum. The INSERT may still complete later |
| `TOO_FEW_LIVE_REPLICAS`, `UNKNOWN_STATUS_OF_INSERT` | Same. Check the nodes, then retry; an identical retry of a synchronous INSERT block is deduplicated |
| `TOO_MANY_PARTS` | INSERTs are too small, or `PARTITION BY` is too fine. Send larger batches; do not raise the limit |
| `NOT_ENOUGH_SPACE` | Free disk is below the reserve. See Disk |

## Queries and memory
```sql
-- running now
SELECT query_id, user, round(elapsed) AS s, formatReadableSize(memory_usage) AS mem, substring(query, 1, 80) AS q
FROM system.processes ORDER BY memory_usage DESC;

KILL QUERY WHERE query_id = '...';

-- heaviest in the last day
SELECT normalized_query_hash, any(substring(query, 1, 80)) AS q, count() AS n,
       round(avg(query_duration_ms)) AS ms, formatReadableSize(max(memory_usage)) AS mem
FROM system.query_log
WHERE type = 'QueryFinish' AND event_time > now() - INTERVAL 1 DAY
GROUP BY normalized_query_hash ORDER BY sum(query_duration_ms) DESC LIMIT 20;
```
| Error | Cause and fix |
|---|---|
| `MEMORY_LIMIT_EXCEEDED ... (for query)` | The query needs more than 3 GB (`admin`: 4 GB). Usually a large JOIN: put the smaller table on the right, filter earlier, or try `SETTINGS join_algorithm = 'grace_hash'` |
| `MEMORY_LIMIT_EXCEEDED ... (for user)` | All running queries of that user exceed 4 GB on this node (`admin`: 6 GB). Lower the concurrency or spread clients over the nodes |
| `MEMORY_LIMIT_EXCEEDED ... (total)` | All queries together exceed 7 GB. Lower concurrency or `max_memory_usage` |
| Container killed, exit code 137 | The cgroup limit was hit: `journalctl -k \| grep -i oom`. Lower `max_server_memory_usage`; do not raise the container limit on a 12 GB VM |
| `TOO_MANY_SIMULTANEOUS_QUERIES` | The limit per node is 150 in total, 60 for `langfuse`, 40 for `app_rw`, 30 for `app_ro`. Use connection pooling |
| `TIMEOUT_EXCEEDED` | 300 s for `app_rw`, 60 s for `app_ro`. Langfuse sends its own limits |
| `QUOTA_EXCEEDED` | Hourly quota in `30-quotas.xml` |

## Access
| Symptom | Cause and fix |
|---|---|
| `AUTHENTICATION_FAILED` with the right password | The client IP is outside the user's network. The error is deliberately vague; the server log has the details |
| `Authentication method is not supported` on port 9005 | The PostgreSQL protocol cannot use the built-in SHA-256 users, see [POSTGRES_JDBC.md](POSTGRES_JDBC.md) |
| Connection times out | ufw. Check `sudo ufw status` and the CIDR in `cluster.env` |
| `UNACCEPTABLE_URL` | The host is not listed in `remote_url_allow_hosts` (`60-security.xml`) |

## Disk
1. Find the consumer: `podman unshare du -xh --max-depth=1 $DATA_ROOT | sort -h`, and the table query in [OPERATIONS.md](OPERATIONS.md#disk-usage).
2. Drop what you can: old partitions, `app_restore` copies, leftover `system.*_log_N` tables.
3. Dropped tables are removed from disk after about 8 minutes; `DROP TABLE ... SYNC` does it at once.
4. Look for detached parts: `SELECT database, table, reason, count() FROM system.detached_parts GROUP BY ALL`.
5. Unused images: `podman image prune -a`.

Never delete files inside `$DATA_ROOT/data` by hand.

## Backup
| Symptom | Cause and fix |
|---|---|
| `BACKUP_NOT_FOUND` for the base | The base was deleted. The script falls back to a full backup by itself |
| `another backup is running` | Check `systemctl --user status clickhouse-backup` |
| Connection errors to S3 | From the node: `curl http://<S3_HOST>/health/ready`. On the backup host: `podman logs rustfs` and `ufw status` |
| `SignatureDoesNotMatch` or 403 | The S3 keys differ between the nodes and RustFS, or a clock is off (`chronyc tracking`) |
| `restore failed` | Run the printed `DROP DATABASE` command, then retry. For incrementals check the base name in `history` |
| Backup status | `SELECT name, status, error, start_time FROM system.backup_log ORDER BY event_time DESC LIMIT 10` |

## Problems we had while building and testing this setup
Every entry really happened in our tests. The fix is already in this repository. Use the table when you change a setting, or when you see the same symptom on another cluster.

### ClickHouse and Keeper
| What we saw | Cause | Fix here |
|---|---|---|
| **Replication of a table stopped for good** after 15 s of slow network. The queue grew, `BackgroundMergesAndMutationsPoolTask` stayed at its maximum, no merge finished, not even without load | **`background_merges_mutations_concurrency_ratio` was too high** for `background_pool_size` (14 slots per thread; 7 on 4 CPUs). A merge waits for smaller merges that have a slot but no thread | `background_pool_size` 28, ratio **1**. [Details and repair](#replication-queue-is-stuck) |
| **All writes stopped for 30 s** when one machine froze | Servers choose a Keeper at random. Those connected to the frozen one waited for `session_timeout_ms` | `placement`, `availability_zone` and `prefer_local_availability_zone` in `20-cluster.xml`: every server uses its own Keeper. 0.4 s in the same test |
| The same 30 s again, later | After a failure the server stayed with a Keeper on another machine for 3 to 6 hours | `fallback_session_lifetime` 60 to 180 s |
| 7 s pause when the machine with the Keeper **leader** freezes | Keeper elects a new leader. This is normal | Nothing. Clients must repeat failed INSERTs |
| `UNKNOWN_STATUS_OF_INSERT` (319), or once `Unexpected logical error while adding block` (244), during such a pause | The INSERT was interrupted between writing and confirming | Repeat the same INSERT. ClickHouse removes the duplicate |
| `CREATE TABLE` with a `PROJECTION` failed | Fewer than 25 merge slots | At least 28 slots |
| Users could hide their queries with `SET log_queries = 0` | Settings can be changed by every user unless forbidden | Constraints in `10-profiles.xml` |
| `query_log_0` appears after a change of the TTL | ClickHouse renames a log table when its definition changes | Expected. [Explanation](CONFIG_REFERENCE.md#tables-ending-in-_0-and-_1) |
| `It's not initial query. ON CLUSTER is not allowed for Replicated database` | `ON CLUSTER` inside `app` or `langfuse` | Leave it out there |
| Login on port 9005 fails: `Authentication method is not supported` | The PostgreSQL protocol cannot use SHA-256 users | A user with `scram_sha256_password`, see [POSTGRES_JDBC.md](POSTGRES_JDBC.md) |

### Podman and the operating system
| What we saw | Cause | Fix here |
|---|---|---|
| `podman exec`: `setrlimit RLIMIT_NPROC: Operation not permitted`, all scripts failed | The container had a higher process limit than the login session | `nproc` 65536 in `compose.yml` |
| `Permission denied` below `/var/lib/clickhouse` | RustFS was installed on a ClickHouse node and changed the owner of `DATA_ROOT/data` | `rustfs/deploy.sh` refuses such a machine. Repair: [file ownership](OPERATIONS.md#file-ownership) |
| `deploy.sh` failed without internet although the images were there | It always pulled | It pulls only missing images |
| Backups hung at 0 bytes | The S3 storage was gone | Check `curl http://<S3_HOST>` from the node, then restart the backup |
| `no space left on device` while loading an image; `~/.local/share/containers/storage/vfs` is very large | Podman 4.3 on Debian 12 chose the storage driver `vfs`, which stores a full copy of every layer. Check: `podman info --format '{{.Store.GraphDriverName}}'` | Before the first deployment, as the service user: `mkdir -p ~/.config/containers && printf '[storage]\ndriver = "overlay"\n' > ~/.config/containers/storage.conf`. On a node that is already running, the images must be loaded again after this change |
| Server is `unhealthy` after an upgrade although it works; `exec: "sh": executable file not found` | The server image of newer versions (26.12) has no shell and no `wget` | Health check with `clickhouse local`. Our scripts need no shell in the container |
| `podman exec`: ``setns `ipc`: Operation not permitted``, all scripts failed on Debian 12 after the upgrade to 26.12 | [Filesystem isolation](UPGRADE.md#filesystem-isolation-new-in-2612): the server moves into its own namespace, and the old Podman tools of Debian 12 cannot enter it | The scripts start `clickhouse-client` in its own container instead of `podman exec`. Isolation stays on |
| `Unknown element 'filesystem_isolation'`, the server does not start | The setting is new. 26.8 does not know it | Remove it from the files. It is only for 26.12 |
| S3 bucket script: `403` or a missing header | Old versions of curl sign requests differently | The script signs with Python |

### Ansible
| What we saw | Cause | Fix here |
|---|---|---|
| `No module named packaging` while installing podman-compose | The `pip` module needs a package on the target | Installation in a virtual environment with a command |
| The rollout waits at `Wait until every other node is healthy` | Another node is really unhealthy. **The gate protects you** | Repair or deploy that node first: `site.yml --limit <node>` |

### Load balancer
| What we saw | Cause | Fix here |
|---|---|---|
| The virtual IP stayed on the machine with the dead HAProxy | `preempt_delay` also delays the takeover | Removed. `rise 10` prevents moving back too early |
| Passwords in the log of HAProxy | `option httplog` writes the complete URL | Own `log-format` with `%HPO` |

## Collecting information for a bug report
```bash
./scripts/client.sh admin "SELECT version()"
./scripts/client.sh admin "SELECT name, value, last_error_time, last_error_message FROM system.errors ORDER BY last_error_time DESC LIMIT 20 FORMAT Vertical"
podman version; podman info
```
Remove passwords and IPs before sharing. Never share `.env` or `secrets.env`, nor the output of `podman inspect` or `$DATA_ROOT/data/preprocessed_configs`: both contain secrets.
