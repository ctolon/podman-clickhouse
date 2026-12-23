# Configuration reference

Every section and setting in `clickhouse/config.d/`, `clickhouse/users.d/` and `keeper/keeper_config.xml`: what it does, the default, how much it matters and how to choose it. Logging has [its own chapter](#logging).

Defaults were read from ClickHouse 26.8.73.10. "Default" is the built-in value. Where the image's own `config.xml` sets something else, the table says "image: ...". Values marked **calculated** depend on the machine: the formulas are in [SIZING.md](SIZING.md) and `generator/chgen.py`. Do not calculate them by hand.

**Importance**

| Level | Meaning |
|---|---|
| Critical | A wrong value loses data, stops the server or opens it to others |
| High | A wrong value causes errors or an outage under load |
| Medium | A wrong value costs speed, disk or comfort |
| Low | Fine at almost any value |

**Contents**
- [The 10 settings that hurt most](#the-10-settings-that-hurt-most-when-wrong)
- [How configuration works](#how-configuration-works)
- Server: [10-network](#10-networkxml), [20-cluster](#20-clusterxml), [30-resources](#30-resourcesxml), [40-logging](#40-loggingxml), [41-system-logs](#41-system-logsxml), [50-merge-tree](#50-merge-treexml), [60-security](#60-securityxml), [70-backup](#70-backupxml), [80-prometheus](#80-prometheusxml)
- Users: [10-profiles](#10-profilesxml), [20-users](#20-usersxml), [30-quotas](#30-quotasxml)
- [Keeper](#keeper_configxml)
- [Logging](#logging)

## The 10 settings that hurt most when wrong

| # | Setting | What goes wrong |
|---|---|---|
| 1 | `max_server_memory_usage` | Too close to the container limit: the kernel kills the server. Too low: queries fail |
| 2 | Keeper `raft_configuration` and `server_id` | Wrong ID or address: no majority, all tables read-only |
| 3 | Keeper `force_sync` | `false` can lose confirmed metadata after a power failure |
| 4 | `zookeeper` / `identity` | A changed identity locks the server out of its own metadata |
| 5 | `macros` / `replica`, `shard` | Two nodes with the same name damage each other's replication |
| 6 | `insert_quorum` | Off: a lost node can take confirmed rows with it. Higher than the live replicas: all writes stop |
| 7 | `listen_host` and `networks` | Too open: anyone on the network can try to log in |
| 8 | `keep_free_space_bytes` | Missing: the disk fills up, and then merges and Keeper stop as well |
| 9 | `background_pool_size` x ratio, with the three `number_of_free_entries_...` thresholds | A threshold above the number of slots: the server does not start |
| 10 | `ttl` of the system log tables | Missing: the log tables grow without end and fill the disk |

## How configuration works

### Merging
The image has a complete `/etc/clickhouse-server/config.xml` and `users.xml`. ClickHouse merges the files of `config.d/` into the first and those of `users.d/` into the second, in alphabetical order. A later file wins. That is why the files have numbers.

| Attribute | Effect |
|---|---|
| none | Children are merged. Values from later files replace earlier ones. All other values of the image stay |
| `replace="1"` | The image's section is thrown away. Only our children count |
| `remove="1"` | The section is deleted. For a log table this means: off |
| `from_env="NAME"` | The value comes from an environment variable of the container. It is plain text, never XML |

Three details:
- The project directory is mounted over the image's `config.d/`. The image's own file there (which listens on all addresses) is therefore not active.
- `replace="1"` also drops the image's other children of the section. The built-in defaults apply to them.
- An unknown element at the top level stops the server at startup. While the server runs, the new configuration is rejected and the old one stays active. Look for `Unknown element` in the error log.

### Reload or restart
The server checks its files every 2 seconds (`config_reload_interval_ms`). **`config.d/` and `users.d/` are mounted as directories, so an edit on the VM is active within seconds for every reloadable setting, before you run `deploy.sh`.** Edit on another machine, or in a copy, if you do not want that.

| Change | Needs |
|---|---|
| Users, passwords in XML, profiles, constraints, grants, quotas | Nothing. Reloaded |
| Log `level`, per-logger levels | Nothing. Reloaded |
| `max_server_memory_usage`, cache sizes, `max_concurrent_queries` | Nothing. Reloaded |
| `remote_servers`, `macros`, `remote_url_allow_hosts` | Nothing. Reloaded. Existing tables keep the macro values they were created with |
| `background_*_pool_size` | Increase: reloaded. Decrease: restart |
| Log files, rotation, all `*_log` tables | Restart |
| `merge_tree`, storage, ports, `listen_host`, everything else | Restart |
| **Any value with `from_env`** | `deploy.sh`: the container must be created again |
| Keeper | `deploy.sh`. The file is mounted alone, and many editors replace a file instead of changing it. The container then still sees the old one |

`deploy.sh` always recreates the containers. When in doubt, use it, one node at a time. See [OPERATIONS.md](OPERATIONS.md#changing-configuration).

### Checking the value that is really active
```sql
-- server settings. changeable_without_restart: Yes, No or IncreaseOnly
SELECT name, value, default, changeable_without_restart FROM system.server_settings WHERE changed ORDER BY name;

-- user settings of the current session, with constraints
SELECT name, value, default, min, max, readonly FROM system.settings WHERE changed ORDER BY name;

-- defaults for new MergeTree tables
SELECT name, value, default FROM system.merge_tree_settings WHERE changed ORDER BY name;

-- profile settings of all users and roles
SELECT profile_name, setting_name, value, min, max, writability FROM system.settings_profile_elements ORDER BY ALL;
```
Not every section is in `system.server_settings`. For the rest, ask the merged file inside the container:
```bash
podman exec clickhouse-server clickhouse extract-from-config --config-file /etc/clickhouse-server/config.xml --key logger.level
```
The complete merged files are in `$DATA_ROOT/data/preprocessed_configs/`. **They contain all secrets in plain text**, because `from_env` values are filled in. Never copy or share them.

## 10-network.xml

| Setting | Our value | Default | Importance | What it does | How to choose it |
|---|---|---|---|---|---|
| `listen_host` | node IP (`NODE_IP`) and `127.0.0.1` | localhost | Critical | Addresses the server listens on | Only addresses that clients need. Never `0.0.0.0` or `::` without a firewall. Localhost is needed by the health check and scripts |
| `http_port` | 8123 | none, image: 8123 | High | HTTP interface, also used by JDBC and Langfuse | Keep. A change must also go into the firewall, proxy and scripts |
| `tcp_port` | 9000 | none, image: 9000 | High | Native protocol, also between nodes | Keep. It must match `port` in `remote_servers` |
| `interserver_http_port` | 9009 | 0, image: 9009 | High | Replicas download data from each other here | Keep. Open it between the nodes only |
| `interserver_http_host` | node IP | the host name | High | Address this node publishes in Keeper for the others | An address the other nodes can reach. Wrong value: replication stops |
| `mysql_port` | removed | none, image: 9004 | Medium | MySQL protocol | Off unless a client needs it. Every open port is a risk |
| `postgresql_port` | removed | none, image: 9005 | Medium | PostgreSQL protocol | Off unless a client needs it |
| `max_connections` | 1024 | 4096 | Medium | Open client connections | Above the sum of all client pools. Idle connections are cheap, but each needs a file handle |
| `keep_alive_timeout` | 10 | 30 | Medium | Seconds an idle HTTP connection stays open | Clients and proxies must close idle connections earlier than this. Otherwise they see random "connection reset" errors |

## 20-cluster.xml

### Names and paths
| Setting | Our value | Default | Importance | What it does | How to choose it |
|---|---|---|---|---|---|
| `macros` / `cluster` | `ch_cluster` | none | Low | Text for `{cluster}` in SQL | Same as the cluster name |
| `macros` / `shard` | `01` | none | Critical | Shard number of this node | Same on all replicas of a shard, different between shards. Never change it on a node with data |
| `macros` / `replica` | `REPLICA_NAME` | none | Critical | Name of this node in Keeper | Unique per node. Never change it on a node with data |
| `default_replica_path` | `/clickhouse/tables/{uuid}/{shard}` | same | High | Keeper path of a table created without arguments | Keep. `{uuid}` prevents collisions when a table is dropped and created again |
| `default_replica_name` | `{replica}` | same | High | Replica name of such a table | Keep |

### remote_servers
`replace="1"` removes the image's example cluster, which points to localhost. We define the same nodes twice: `ch_cluster` for us, and `default` because Langfuse runs its migrations on a cluster with that name.

| Setting | Our value | Default | Importance | What it does | How to choose it |
|---|---|---|---|---|---|
| `secret` | `CLUSTER_SECRET` | none | Critical | Nodes prove to each other that they belong together, and the query runs with the rights of the original user | Always set, long and random, the same on all nodes. Without it, a node trusts the connection as the `default` user |
| `shard` | one section per shard | - | High | A group of nodes with the same data | See [SIZING.md](SIZING.md#5-replicas-or-shards) |
| `internal_replication` | `true` | `false` | High | A `Distributed` table writes to one replica only and leaves copying to replication | Always `true` with `ReplicatedMergeTree`. With `false` every row is sent to every replica |
| `replica` / `host`, `port` | node IPs, 9000 | - | Critical | Address of one node | IPs, so that a DNS failure does not break the cluster. The port is `tcp_port` |

### zookeeper
The name is historical. It points to our ClickHouse Keeper.

| Setting | Our value | Default | Importance | What it does | How to choose it |
|---|---|---|---|---|---|
| `node` / `host`, `port` | 3 nodes, 9181 | - | Critical | Keeper addresses | List all Keepers. The server changes to another one when one fails |
| `node` / `availability_zone` and `placement` / `availability_zone` | the IP of the machine | none | High | Tells the server which Keeper is its own. Here "zone" means machine | Keep. If Keepers run on separate machines, no zone matches and the choice is random |
| `prefer_local_availability_zone` | `true` | `false` | High | The server uses the Keeper on its own machine, and others only when that one fails | Keep. With a random choice, a frozen machine also stops the writes of every server that is connected to its Keeper. We measured 30 s |
| `fallback_session_lifetime` / `min`, `max` | 60 / 180 s | 3 to 6 hours | Medium | How long a server stays with another Keeper after its own one failed | Short, so that the protection above works again soon. Each return opens a new Keeper session, which takes a moment |
| `session_timeout_ms` | 30000 | 30000 | High | After this time without contact Keeper treats the node as gone | 30 s is a good compromise. Lower: short stalls make tables read-only. Higher: a dead node is noticed later. The Keeper setting of the same name is the upper limit |
| `operation_timeout_ms` | 10000 | 10000 | Medium | Timeout of one Keeper request | Keep |
| `identity` | `KEEPER_IDENTITY` | none | Critical | User and password for our Keeper data. Others cannot read or change it | Set once before the first start. **Never change it**: old data only opens with the old identity |

### distributed_ddl
The queue for `ON CLUSTER` statements.

| Setting | Our value | Default | Importance | What it does | How to choose it |
|---|---|---|---|---|---|
| `path` | `/clickhouse/task_queue/ddl` | same in the image | High | Queue in Keeper | Same on all nodes. Different values split the cluster |
| `replicas_path` | `/clickhouse/task_queue/replicas` | same in the image | Medium | List of running nodes | Keep |
| `task_max_lifetime` | 604800 (7 days) | 604800 | Low | How long finished tasks stay | Longer than the longest time a node may be down. A node that was away longer misses statements |
| `max_tasks_in_queue` | 1000 | 1000 | Low | Tasks kept in the queue | Keep |

## 30-resources.xml

All values marked calculated: [SIZING.md, memory](SIZING.md#13-inside-the-server-container) and [CPU](SIZING.md#2-cpu). Change them together, never one alone.

### Memory
| Setting | Our value | Default | Importance | What it does | How to choose it |
|---|---|---|---|---|---|
| `max_server_memory_usage` | 7 GiB, calculated | 0 = only the ratio applies | Critical | Hard limit for the whole server. Above it, queries are cancelled | About 82% of the container limit |
| `max_server_memory_usage_to_ram_ratio` | 0.85 | 0.9 | High | A second limit: this share of the memory available in the container. The lower of the two wins, and it follows the memory that is really free | Between 0.8 and 0.9. Slightly above the share of the first limit |
| `merges_mutations_memory_usage_soft_limit` | 2.5 GiB, calculated | 0 = half of the memory | High | No new merges start above this. Running ones finish | Enough that merges never stop completely. Too low: too many parts |
| `mark_cache_size` | 512 MiB, calculated | 5 GiB | Medium | Positions of data inside the column files | The most useful cache for reads. Raise it first if RAM is left |
| `uncompressed_cache_size` | 0 | 0, image: 8 GiB | Low | Uncompressed data blocks | Leave off. Only helps many small repeated reads |
| `primary_index_cache_size` | 256 MiB, calculated | 5 GiB | Medium | Primary keys | Raise with many large tables |
| `index_mark_cache_size` | 128 MiB, calculated | 5 GiB | Low | Positions of skip indexes | Matters only with skip indexes |
| `text_index_tokens_cache_size` | 64 MiB, calculated | 1 GiB | Low | Words of text indexes | Raise when text search is slow |
| `text_index_header_cache_size` | 64 MiB, calculated | 1 GiB | Low | Headers of text indexes | Same |
| `text_index_postings_cache_size` | 128 MiB, calculated | 2 GiB | Low | Row lists of text indexes | Same. Langfuse searches prompts this way |
| `vector_similarity_index_cache_size` | 128 MiB, calculated | 5 GiB | Low | Vector indexes | Must hold the whole index if you use vector search |
| `parquet_metadata_cache_size` | 64 MiB, calculated | 512 MiB | Low | Metadata of Parquet files | Raise only if you query many Parquet files |
| `mlock_executable` | `false` | `false`, image: `true` | Low | Keeps the program in RAM | Keep `false`. It needs a right that a rootless container does not have |

The caches are limits, not reservations.

### Queries and threads
| Setting | Our value | Default | Importance | What it does | How to choose it |
|---|---|---|---|---|---|
| `max_concurrent_queries` | 150, calculated | 0 = unlimited, image: 1000 | High | Queries at the same time on this node | Above the sum of the limits per user, so that one user cannot lock out the others |
| `max_thread_pool_size` | 2000, calculated | 10000 | High | Threads of the whole server | Must stay well below `pids_limit` in `compose.yml` (16384) |

### Background work
| Setting | Our value | Default | Importance | What it does | How to choose it |
|---|---|---|---|---|---|
| `background_pool_size` | 28, calculated | 16 | High | Threads for merges and mutations | One per slot, at least 25. The number of **large** merges is limited in [50-merge-tree](#50-merge-treexml), not here |
| `background_merges_mutations_concurrency_ratio` | 1 | 2 | Critical | Slots per thread | **Keep 1.** With more slots than threads, a node that has fallen behind can stop replicating until a restart. See [SIZING.md](SIZING.md#2-cpu) |
| `background_fetches_pool_size` | 4, calculated | 16 | Medium | Parallel downloads from other replicas | More helps a recovering node, but costs disk and network |
| `background_common_pool_size` | 4 | 8 | Low | Cleanup of old parts | Keep |
| `background_move_pool_size` | 2 | 8 | Low | Moves between disks | Matters only with several disks |
| `background_schedule_pool_size` | 64 | 512 | Medium | Small periodic tasks of replicated tables | Raise it if you have hundreds of replicated tables |
| `background_message_broker_schedule_pool_size` | 4 | 16 | Low | Kafka, RabbitMQ and NATS tables | Raise if you use them |
| `background_distributed_schedule_pool_size` | 4 | 16 | Low | Background sends of `Distributed` tables | Raise with several shards and many INSERTs |
| `max_replicated_fetches_network_bandwidth_for_server` | 100 MiB/s | 0 = unlimited | Medium | Speed limit for downloads from replicas | About 60 to 80% of the network, and below what the disk can write. 1 TB at 100 MiB/s takes about 2.7 hours |

## 40-logging.xml

Details, levels and disk usage: [Logging](#logger-options).

| Setting | Our value | Default | Importance | What it does | How to choose it |
|---|---|---|---|---|---|
| `level` | `information` | `trace` | High | Smallest severity that is written | `information`. `debug` only while you search for a problem |
| `log` | `/var/log/clickhouse-server/clickhouse-server.log` | none, image: same | High | Main log. On the VM: `$DATA_ROOT/logs/` | Keep |
| `errorlog` | `/var/log/clickhouse-server/clickhouse-server.err.log` | none, image: same | High | Warnings and errors only | Keep. It is the first place to look |
| `size` | 100M | 100M, image: 1000M | Medium | A file is rotated at this size | See the [formula](#disk-usage-of-the-log-files) |
| `count` | 10 | 1, image: 10 | Medium | Rotated files that are kept | See the formula |
| `compress` | `true` | `true` | Low | Rotated files become `.gz` | Keep |
| `console` | 0 | off without a terminal | Low | Also write to the container's output | Keep 0, or everything is stored twice |

## 41-system-logs.xml

ClickHouse writes its own history into tables in `system`. Every active table here has the same structure. What each table contains: [Logging](#system-log-tables).

| Setting | Our value | Default | Importance | What it does | How to choose it |
|---|---|---|---|---|---|
| `database` | `system` | `system` | Low | Database of the table | Only `system` works. Other values are ignored with an error in the log |
| `table` | same as the section | same | Low | Table name | Keep. Our documents and scripts use these names |
| `partition_by` | `event_date` | `toYYYYMM(event_date)` | Medium | One partition per day | Daily, because the TTL then deletes whole partitions |
| `ttl` | 3 to 90 days, see below | none. The image sets one for a few tables | High | Deletes old rows | [How to choose](#ttl) |
| `settings` | `ttl_only_drop_parts = 1` | none | Medium | Deletes a part when all its rows are expired, instead of rewriting it | Keep together with daily partitions |
| `flush_interval_milliseconds` | 7500 | 7500 (`crash_log`: 1000) | Low | How often the memory buffer is written to disk | Keep. A shorter time creates many small parts |
| `collect_interval_milliseconds` | 10000 (`metric_log`, `error_log`) | 1000 | Medium | How often values are recorded | 10 s is enough for daily work and is a tenth of the volume. 1 s during a load test |

| Active table | TTL | | Removed table |
|---|---|---|---|
| `query_log` | 14 days | | `trace_log` |
| `query_views_log` | 7 days | | `text_log` |
| `part_log` | 7 days | | `query_thread_log` |
| `metric_log` | 7 days | | `processors_profile_log` |
| `error_log` | 14 days | | `asynchronous_metric_log` |
| `asynchronous_insert_log` | 3 days | | `query_metric_log` |
| `backup_log` | 90 days | | `opentelemetry_span_log` |
| `blob_storage_log` | 7 days | | `background_schedule_pool_log` |
| `crash_log` (from the image) | none, tiny | | `instrumentation_trace_log` |
| | | | `iceberg_metadata_log` |
| | | | `delta_lake_metadata_log` |
| | | | `s3queue_log` |
| | | | `aggregated_zookeeper_log` |
| | | | `zookeeper_connection_log` |

## 50-merge-tree.xml

`merge_tree` sets the default for all MergeTree tables. A table can override it with `SETTINGS`.

| Setting | Our value | Default | Importance | What it does | How to choose it |
|---|---|---|---|---|---|
| `number_of_free_entries_in_pool_to_lower_max_size_of_merge` | 24, calculated | 8 | High | With fewer free slots, only smaller merges start | Slots minus CPUs. Keeps about 4 large merges at a time |
| `number_of_free_entries_in_pool_to_execute_mutation` | 24, calculated | 20 | High | With fewer free slots, mutations wait | Same. **Above the number of slots the server does not start** |
| `number_of_free_entries_in_pool_to_execute_optimize_entire_partition` | 26, calculated | 25 | High | Same for merging a whole partition | Slots minus half of the CPUs |
| `max_bytes_to_merge_at_max_space_in_pool` | 80 GiB, calculated | 150 GiB | High | Largest automatic merge | A merge needs its own size again as free space. [Formula](SIZING.md#3-disk) |
| `min_free_disk_ratio_to_perform_insert` | 0.05 | 0 = off | High | Below 5% free disk, INSERTs fail with `NOT_ENOUGH_SPACE` | Failing early is better than a full disk. Do not lower it to get rid of the error |
| `ttl_only_drop_parts` | 1 | 0 | Medium | A TTL removes only parts in which all rows are expired | Partition by the time column of the TTL. Otherwise old rows stay much longer than expected |
| `storage_configuration` / `disks` / `default` / `keep_free_space_bytes` | 50 GiB, calculated | 0 | Critical | ClickHouse treats this part of the disk as used | 10% of the disk. Keeper and the logs are on the same disk and need it |
| `max_temporary_data_on_disk_size` | 60 GiB, calculated | 0 = unlimited | High | Total size of temporary files of large sorts and groupings | Without a limit one query can fill the disk |

## 60-security.xml

| Setting | Our value | Default | Importance | What it does | How to choose it |
|---|---|---|---|---|---|
| `interserver_http_credentials` / `user` | `interserver` | none | Critical | Login between replicas. Without it anyone who reaches port 9009 can download data | Same on all nodes |
| ... / `password` | `INTERSERVER_PASSWORD` | none | Critical | Password for it | Long and random. An `<old>` section allows a change without an interruption |
| ... / `allow_empty` | `false` | `false` | Critical | `true` would also accept replicas without a password | `true` only for minutes, while you introduce the password |
| `allow_plaintext_password` | 0 | 1 | High | Allows users with a readable password | 0 |
| `allow_no_password` | 0 | 1 | Critical | Allows users without a password | 0 |
| `allow_implicit_no_password` | 0 | 1 | High | Allows `CREATE USER x` without saying that there is no password | 0 |
| `default_password_type` | `sha256_password` | same | Medium | Storage format for `IDENTIFIED BY` | Use `bcrypt_password` if people choose their own passwords. It is slower to guess, but also slower at every login |
| `user_directories` / `users_xml` / `path` | `users.xml` | image: same | High | Where the built-in users come from | Keep it first |
| `user_directories` / `replicated` / `zookeeper_path` | `/clickhouse/access/` | image: a local directory | Critical | SQL users, roles and grants are stored in Keeper and valid on all nodes | Never change it on a running cluster: all SQL users would disappear |
| `remote_url_allow_hosts` / `host` | `S3_HOST` | all hosts allowed | High | Only this host can be used by `url()`, `s3()` and similar | Add hosts one by one. Write them exactly as in the URL. Every host is a way to send data out |
| `send_crash_reports` / `enabled` | `false` | `true` | Medium | Sends crash details to ClickHouse Inc. | `false` in closed networks |
| `http_options_response` | removed | image: allows all origins | Medium | Browser access from other websites | Keep it removed unless a web page talks to ClickHouse directly |

## 70-backup.xml

| Setting | Our value | Default | Importance | What it does | How to choose it |
|---|---|---|---|---|---|
| `named_collections` / `backup_s3` | - | none | High | Stores the S3 login under a name, so that it never appears in a query | Use the same method for every other external system |
| ... / `url` | `S3_URL` | - | Critical | Bucket for the backups | On another machine than the cluster |
| ... / `access_key_id`, `secret_access_key` | `S3_ACCESS_KEY`, `S3_SECRET_KEY` | - | Critical | Login for S3 | A key that can reach only this bucket |
| `max_backup_bandwidth_for_server` | 100 MiB/s | 0 = unlimited | Medium | Read speed of backups | Low enough that users do not notice, high enough to finish at night: data size / speed |
| `backup_threads` | 2 | 16 | Medium | Threads for BACKUP | About half of the CPUs |
| `restore_threads` | 4 | 16 | Medium | Threads for RESTORE | Number of CPUs. During a restore speed matters more |

## 80-prometheus.xml

| Setting | Our value | Default | Importance | What it does | How to choose it |
|---|---|---|---|---|---|
| `endpoint` | `/metrics` | `/metrics` | Medium | Path | Keep |
| `port` | 9363 | off | High | Port for monitoring. **It has no login** | Allow it only from the monitoring network |
| `metrics` | `true` | `true` | High | Current values, for example running queries | Needed by `monitoring/alerts.yml` |
| `events` | `true` | `true` | High | Counters since the start | Needed |
| `asynchronous_metrics` | `true` | `true` | High | Memory, disk, replication delay | Needed |
| `errors` | `true` | `true` | Medium | Number of errors per type | Keep |

## 10-profiles.xml

A profile is a set of settings for users. `<profile>default</profile>` inside a profile means: start with the values of `default`. A client may change a setting for its session unless `readonly` or a constraint forbids it.

### All settings
| Setting | Default | Importance | What it does | How to choose it |
|---|---|---|---|---|
| `max_threads` | number of CPUs | Medium | Threads of one query. Calculated | CPUs. Lower it when many small queries run at the same time |
| `max_memory_usage` | 0 = unlimited | High | Memory of one query on one node. Calculated | [SIZING.md](SIZING.md#13-inside-the-server-container) |
| `max_memory_usage_for_user` | 0 = unlimited | High | Memory of all queries of a user on one node. Calculated | Below the server limit, so that one user cannot take everything |
| `max_bytes_before_external_group_by` | 0 = off | High | `GROUP BY` writes to disk above this. Calculated | Half of `max_memory_usage`. A built-in ratio of 0.5 of the available memory applies as well |
| `max_bytes_before_external_sort` | 0 = off | High | Same for `ORDER BY`. Calculated | Same |
| `use_uncompressed_cache` | 0 | Low | Uses the uncompressed cache | 0, because the cache is off |
| `log_queries` | 1 | High | Writes queries to `query_log` | 1. [More](#what-goes-into-query_log) |
| `query_profiler_real_time_period_ns` | 1000000000 (1 s) | Low | Records what each thread does, by clock time | 0, because `trace_log` is off |
| `query_profiler_cpu_time_period_ns` | 1000000000 (1 s) | Low | Same, by CPU time | 0. Switch it on for [one query](#find-slow-queries) |
| `distributed_ddl_task_timeout` | 180 | Medium | Seconds an `ON CLUSTER` statement waits for all nodes | 180. After that it continues in the background |
| `max_execution_time` | 0 = unlimited | High | Seconds until a query is cancelled | Slightly above the slowest legitimate query |
| `max_concurrent_queries_for_user` | 0 = unlimited | High | Queries of one user at the same time per node. Calculated | Not below the client pool per node. [USERS.md](USERS.md#connections-and-pooling) |
| `insert_quorum` | 0 = off | Critical | An INSERT is confirmed when this many replicas have it | 2 of 3 replicas. [Table](SIZING.md#4-replicas-quorum-and-keeper) |
| `insert_quorum_parallel` | 1 | High | Several quorum INSERTs may run at the same time | 1 |
| `insert_quorum_timeout` | 600000 (10 min) | Medium | Milliseconds to wait for the quorum | 60 s. Shorter than the timeout of the client. After a timeout the row may still arrive |
| `async_insert` | 1 | High | The server collects small INSERTs and writes them together | 1 for applications with many small INSERTs |
| `wait_for_async_insert` | 1 | Critical | The client waits until the data is written | 1. With 0 the client never learns about an error, and data can be lost |
| `readonly` | 0 | High | 0: all allowed. 1: only reads, no settings. 2: only reads, settings allowed | 2 for people and BI tools: most drivers send settings and fail with 1 |
| `ignore_on_cluster_for_replicated_database` | 0 | High | Ignores `ON CLUSTER` in a `Replicated` database | 1 only for Langfuse. The database copies table definitions by itself |

### Values per profile
Empty means: inherited from `default`.

| Setting | `default` (admin, backup) | `app_rw` | `app_ro` | `langfuse` | `monitor` |
|---|---|---|---|---|---|
| `max_threads` | 4 | | | | |
| `max_memory_usage` | 4 GiB | 3 GiB | 3 GiB | 3 GiB | 512 MiB |
| `max_memory_usage_for_user` | 6 GiB | 4 GiB | 4 GiB | 4 GiB | |
| `max_bytes_before_external_group_by` | 2 GiB | 1.5 GiB | 1.5 GiB | 1.5 GiB | |
| `max_bytes_before_external_sort` | 2 GiB | 1.5 GiB | 1.5 GiB | 1.5 GiB | |
| `use_uncompressed_cache` | 0 | | | | |
| `log_queries` | 1 | | | | 0 |
| `query_profiler_*` | 0 | | | | |
| `distributed_ddl_task_timeout` | 180 | | | | |
| `max_execution_time` | | 300 | 60 | 600 | 20 |
| `max_concurrent_queries_for_user` | | 40 | 30 | 60 | |
| `insert_quorum`, `_parallel`, `_timeout` | | 2, 1, 60 s | | 2, 1, 60 s | |
| `async_insert`, `wait_for_async_insert` | | 1, 1 | | 1, 1 | |
| `readonly` | | | 2 | | 2 |
| `ignore_on_cluster_for_replicated_database` | | | | 1 | |

INSERTs of `admin` have no quorum.

### constraints
Limits for what a client may set itself. `min` and `max` allow a range, `readonly` forbids any change. A violation gives `SETTING_CONSTRAINT_VIOLATION`.

| Setting | `app_rw` | `app_ro` | `langfuse` | Why |
|---|---|---|---|---|
| `max_memory_usage` | `max` 3 GiB | `max` 3 GiB | `max` 3 GiB | A client may only ask for less |
| `max_memory_usage_for_user` | `readonly` | `readonly` | `readonly` | Protects the other users |
| `max_execution_time` | 1 to 3600 | 1 to 300 | none | `min` 1, because 0 means unlimited. Langfuse sets its own timeouts |
| `log_queries` and four more `log_queries_...` | `readonly` | `readonly` | none | Users cannot hide their queries from `query_log` |

Importance: High. Without constraints every limit of the profile is only a suggestion. Keep the `max` equal to the value of the profile when you change it.

## 20-users.xml

Every user has `replace="1"`, so nothing of the image remains, especially not its `default` user without a password. How to work with users: [USERS.md](USERS.md).

| Setting | Importance | What it does | How to choose it |
|---|---|---|---|
| `password_sha256_hex` | Critical | Hash of the password, from `secrets.env` | Long random passwords. SHA-256 is fast to guess, so length is the protection |
| `networks` / `ip` | Critical | Addresses from which the user may log in. Others get `AUTHENTICATION_FAILED` | As small as possible. The node IPs must stay, because `cluster()` queries reach the other nodes as this user |
| `profile` | High | Settings profile | One per kind of workload |
| `quota` | Medium | Quota. `default` comes from the image and only counts | `app` for applications |
| `access_management` | Critical | Allows creating users and grants. Default 0 | 1 only for `admin` |
| `named_collection_control` | High | Allows managing named collections. Default 0 | 1 only for `admin` |
| `show_named_collections_secrets` | High | Shows the secrets inside them. Default 0 | 0 |
| `grants` / `query` | Critical | The only rights of the user. Without `grants` a user in XML may do everything | List what is needed. Never leave it out for an application |

| User | Allowed from (`ip`) | `profile`, `quota` | Grants |
|---|---|---|---|
| `default` | localhost | `default`, `default` | `SELECT ON system.one`. Exists because tools expect it |
| `admin` | localhost, nodes, `ADMIN_CIDR` | `default`, `default` | Everything, plus the three rights above |
| `app_rw` | localhost, nodes, `APP_CIDR` | `app_rw`, `app` | Read, write and change tables in `app`. `CLUSTER` |
| `app_ro` | localhost, nodes, `APP_CIDR` | `app_ro`, `app` | `SELECT, SHOW ON app.*`. `REMOTE` for `cluster()` |
| `langfuse` | localhost, nodes, `LANGFUSE_CIDR` | `langfuse`, `default` | Full work in `langfuse`, `SYSTEM SYNC REPLICA` and `SYSTEM MERGES` there, some `system` tables, `REMOTE`, `CLUSTER` |
| `backup` | localhost | `default`, `default` | `BACKUP, SHOW, CLUSTER, S3`, the collection `backup_s3`, `SELECT ON system.*` |
| `monitor` | localhost, nodes, `MONITORING_CIDR` | `monitor`, `default` | `SELECT ON system.*`, `SHOW TABLES, SHOW COLUMNS`, `REMOTE` |

`langfuse`, `backup` and `monitor` can read `system.query_log`, and with it the query texts of **all** users. See [Sensitive data](#sensitive-data-in-logs).

## 30-quotas.xml

A quota counts per time interval. Each user has a separate counter on each node. Several nodes therefore allow several times the value. Over the limit: `QUOTA_EXCEEDED`.

| Setting | Our value (`app`) | Default | Importance | What it does | How to choose it |
|---|---|---|---|---|---|
| `interval` / `duration` | 3600 | - | Medium | Length of the interval in seconds | One hour. Add a second `interval` for a daily limit |
| `queries` | 200000 | 0 = unlimited | Medium | Queries per interval, about 55 per second | 3 to 5 times the normal peak. It stops loops, it is not for fine control |
| `errors` | 20000 | 0 | Medium | Failed queries per interval | About 10% of `queries` |
| `result_rows` | 0 | 0 | Low | Rows returned | Limit it against mass export |
| `read_rows` | 0 | 0 | Low | Rows read from tables | Limit it for users who write their own queries |
| `execution_time` | 0 | 0 | Low | Sum of the run time in seconds | Same |

```sql
SELECT quota_name, quota_key, queries, max_queries, errors, max_errors, end_time FROM system.quotas_usage;
```

## keeper_config.xml

Keeper holds the metadata of all replicated tables. It has its own container and its own logs.

### General
| Setting | Our value | Default | Importance | What it does | How to choose it |
|---|---|---|---|---|---|
| `logger` / `level` | `information` | `trace` | Medium | Smallest severity | `information` |
| `logger` / `log`, `errorlog` | `/var/log/clickhouse-keeper/...` | image: same | High | On the VM: `$DATA_ROOT/keeper-logs/` | Keep |
| `logger` / `size`, `count` | 50M, 5 | 100M, 1. Image: 1000M, 10 | Low | Rotation | Keeper writes little. This covers weeks |
| `logger` / `compress` | `true` | `true` | Low | Rotated files become `.gz` | Keep |
| `listen_host` | node IP, `127.0.0.1` | localhost | Critical | Addresses | Never public |
| `max_connections` | 1024 | 4096 | Low | Client connections | Three servers need only a few |
| `send_crash_reports` / `enabled` | `false` | `true` | Medium | Reports to ClickHouse Inc. | `false` in closed networks |

### keeper_server
| Setting | Our value | Default | Importance | What it does | How to choose it |
|---|---|---|---|---|---|
| `tcp_port` | 9181 | 2181, image: 9181 | High | Port for the servers | Must match `port` in `zookeeper` |
| `server_id` | `NODE_ID` | none | Critical | Number of this Keeper | Unique, equal to its `id` below. Never change it on a node with data |
| `log_storage_path` | `/var/lib/clickhouse-keeper/coordination/log` | below `path` | Critical | Every change is written here first. **This is data, not a log to read. Never delete it** | A fast disk with low latency |
| `snapshot_storage_path` | `/var/lib/clickhouse-keeper/coordination/snapshots` | below `path` | Critical | Full copies of the state | Same disk |
| `max_memory_usage_soft_limit` | 1.5 GiB, calculated | 90% of the memory | High | Above it Keeper refuses new data | [SIZING.md](SIZING.md#14-inside-the-keeper-container) |
| `four_letter_word_white_list` | `ruok,mntr,srvr,stat,isro,lgif` | many, also commands that change something | Medium | Diagnostic commands without a login | Only reading commands. Newer versions also know the name `four_letter_word_allow_list` |
| `http_control` / `port` | 9182 | off | Medium | HTTP port for the health check | Not public |
| `http_control` / `readiness` / `endpoint` | `/ready` | `/ready` | Medium | Answers OK when Keeper is part of the majority | `compose.yml` uses it. Change both |

### coordination_settings
| Setting | Our value | Default | Importance | What it does | How to choose it |
|---|---|---|---|---|---|
| `operation_timeout_ms` | 10000 | 10000 | Medium | Timeout of one request | Keep |
| `session_timeout_ms` | 30000 | 100000 | High | Longest session timeout a client may ask for | Not below `session_timeout_ms` in `zookeeper`, because the lower value wins |
| `raft_logs_level` | `information` | `information` | Low | Detail of the messages about elections and replication between Keepers. They go into the normal Keeper log | `debug` or `trace` only for election problems. Needs a restart |
| `force_sync` | `true` | `true` | Critical | Waits for the disk at every change | **Always `true`** |
| `snapshot_distance` | 100000 | 100000 | Medium | Changes between two snapshots | Lower: faster start, more disk writes |
| `reserved_log_items` | 100000 | 100000 | Medium | Changes kept after a snapshot | A Keeper that missed more needs a full snapshot |
| `snapshots_to_keep` | 3 | 3 | Medium | Number of snapshots | 3 |
| `latest_logs_cache_size_threshold` | 256 MiB, calculated | 1 GiB | High | Newest changes in memory | An eighth of the container |

### raft_configuration
| Setting | Our value | Importance | What it does | How to choose it |
|---|---|---|---|---|
| `server` / `id` | 1, 2, 3 | Critical | Number of each Keeper | Equal to `server_id` on that node |
| `server` / `hostname` | node IPs | Critical | Address for the other Keepers | The same list on all nodes |
| `server` / `port` | 9234 | Critical | Port between the Keepers. It has no login | Open it between the Keepers only |

### prometheus
Same meaning as in [80-prometheus](#80-prometheusxml): `endpoint` `/metrics`, `port` 9364, `metrics`, `events` and `asynchronous_metrics` `true`. Importance: High, because a full or slow Keeper is visible here first.

# Logging

## The short version
- Something is broken now: read `clickhouse-server.err.log`, then `clickhouse-server.log`.
- Who ran what, what was slow, what failed: `system.query_log`.
- The server does not start: `podman logs clickhouse-server`, then the files.
- The node did not start the containers at all: `journalctl --user`.
- Each node has its own logs. For all nodes use `clusterAllReplicas('ch_cluster', system.query_log)`.

## Where logs go

| Destination | Written by | Contains | Limit |
|---|---|---|---|
| `$DATA_ROOT/logs/clickhouse-server.log` | Server | All messages from `level` upwards | `size`, `count` |
| `$DATA_ROOT/logs/clickhouse-server.err.log` | Server | A copy of the warnings and errors | Same |
| `$DATA_ROOT/keeper-logs/clickhouse-keeper.log`, `.err.log` | Keeper | Same for Keeper, including the raft messages | 50M, 5 |
| `podman logs clickhouse-server` | Start script and early startup | Merged files, errors in the configuration, "Logging information to ..." | 20 MB in `compose.yml` |
| `journalctl --user` | systemd | Start and stop of the containers, `clickhouse-monitor`, `clickhouse-backup` | journald settings of the VM |
| `system.*_log` tables | Server | Structured rows: queries, parts, metrics, errors | `ttl` |
| Client | Server | Messages for one query, with `send_logs_level` | - |

How they relate:
- A message is created once and then copied to every destination that accepts its level.
- `text_log` is the main log as a table. It is off here, because the file has the same content.
- `query_log` does **not** depend on `level`. It is filled even with `level` `none`.
- `query_log` needs a working server. After a crash the last seconds may be missing. The files are written immediately and are more reliable.
- Every line has a `query_id` in braces. The same ID is in `query_log`. That connects both worlds.

```text
2027.01.10 09:15:02.318424 [ 257 ] {3f0c1a5e-...} <Error> executeQuery: Code: 241. DB::Exception: ...
date and time                thread  query_id        level   logger       message
```
```bash
podman unshare grep '3f0c1a5e' $DATA_ROOT/logs/clickhouse-server.log      # everything about one query
podman unshare zgrep -h '<Error>' $DATA_ROOT/logs/clickhouse-server.err.log.*.gz | tail   # rotated files
```

## Logger options

### level
Each level contains all levels above it in this table.

| Level | Contains | Use |
|---|---|---|
| `none` | Nothing | Never |
| `fatal` | The server is crashing, with a stack trace | Never alone |
| `critical` | Not used by ClickHouse in practice | - |
| `error` | Failed queries, failed merges, lost connections | - |
| `warning` | Something is unusual but works | Smallest acceptable value |
| `notice` | Not used in practice | - |
| `information` | Start, stop, changed configuration, important background events | **Normal operation** |
| `debug` | Every query with text and user, merges, replication steps | Searching for a problem, for hours |
| `trace` | Every step inside a query | Minutes, on one node |
| `test` | For ClickHouse developers | Never |

Measured with small queries on 26.8 (bytes in the main log per statement):

| Level | Short SELECT | Small INSERT |
|---|---|---|
| `warning` | 0 | 0 |
| `information` | 0 | about 200 |
| `debug` | about 2,700 | about 5,400 |
| `trace` | about 6,100 | about 8,500 |

So at 100 queries per second, `trace` writes about 50 GB per day, and ten files of 100 MB cover only half an hour. **At `information` a successful SELECT is not in the file.** Use `query_log` for that.

The level is reloaded without a restart. Change it on one node, wait 2 seconds, and change it back:
```bash
podman exec clickhouse-server clickhouse extract-from-config --config-file /etc/clickhouse-server/config.xml --key logger.level
```

### All options
| Option | Default | Here | What it does |
|---|---|---|---|
| `level` | `trace` | `information` | See above |
| `log`, `errorlog` | none | set | Paths. Placeholders such as `%F` (date) work in the file name, but only at startup, and then `count` does not clean up the older names |
| `size` | 100M | 100M | Rotation by size, for both files |
| `count` | 1 | 10 | Rotated files, without the active one |
| `compress` | `true` | `true` | `.gz` for rotated files |
| `console` | off without a terminal | 0 | Also write to the container output |
| `rotation` | value of `size` | - | Rotation by time, or both: `daily` or `100M,daily`. Only for the main log |
| `errorlog_level` | `notice` | - | Level of the error log |
| `console_log_level` | `level` | - | Separate level for the console |
| `startup_level`, `shutdown_level` | none | - | Other level only while starting or stopping. Useful when the server does not start |
| `stream_compress` | `false` | - | Compresses the active file with LZ4. Then `tail` and `grep` no longer work |
| `async` | `true` | - | A separate thread writes the log, so that a slow disk does not slow down queries |
| `async_queue_max_size` | 65536 | - | Messages waiting for that thread. **More are thrown away.** Can happen with `trace` on a slow disk |
| `formatting` / `type` | text | - | `json`: one JSON object per line |
| `levels` | none | - | A level for one logger |
| `use_syslog`, `syslog_level`, `syslog` | off | - | Also send to syslog |

All of these except the levels need a restart. Examples:

**JSON**, for Loki, Elasticsearch or Splunk. Without `channel` it applies to all destinations. The scripts and commands in our documents expect text in the files.
```xml
<clickhouse>
    <logger>
        <formatting>
            <type>json</type>
            <channel>log</channel>
        </formatting>
    </logger>
</clickhouse>
```

**One noisy or one interesting logger.** The name stands before the colon in the message. A logger can be made quieter, but a level more detailed than the file's own `level` has no effect in the file.
```xml
<clickhouse>
    <logger>
        <levels>
            <logger>
                <name>ConfigReloader</name>
                <level>warning</level>
            </logger>
        </levels>
    </logger>
</clickhouse>
```

**Remote syslog.** Messages leave the machine without encryption and may contain query texts. Use a trusted network.
```xml
<clickhouse>
    <logger>
        <use_syslog>1</use_syslog>
        <syslog_level>warning</syslog_level>
        <syslog>
            <address>192.0.2.10:514</address>
            <facility>LOG_LOCAL6</facility>
            <format>syslog</format>
        </syslog>
    </logger>
</clickhouse>
```

A log collector such as Promtail, Vector or Fluent Bit that reads the files is the simpler choice. It continues where it stopped after a network failure.

### Disk usage of the log files
```
per file type = size x (1 + count / compression)
covered time  = size x (1 + count) / bytes per day
```
Log text usually compresses about 10 times. In our test it was 17 times.

| | `size` | `count` | Two file types, compressed | Worst case, not compressed |
|---|---|---|---|---|
| Server | 100 MB | 10 | 2 x 200 MB = 400 MB | 2.2 GB |
| Keeper | 50 MB | 5 | 2 x 75 MB = 150 MB | 600 MB |
| Container output | 20 MB | | 2 x 20 MB = 40 MB | 40 MB |

How to choose: at least 7 days must be covered, because problems are often noticed after a weekend. Measure the bytes per day on the busiest node, then raise `count`, not `size`. Smaller files are easier to search.
```bash
podman unshare ls -l --time-style=long-iso $DATA_ROOT/logs/     # time between two rotated files = time for 100 MB
```

## System log tables

### Which tables exist and what they are for
"Volume" is relative: tiny, low, medium, high, very high.

**Active here**

| Table | One row per | You need it for | Volume | Notes |
|---|---|---|---|---|
| `query_log` | Start and end of each query | Audit, slow queries, errors. The most important table | Medium to high | 14 days |
| `query_views_log` | Materialized view, per INSERT | Slow INSERTs because of views | Low to medium | 7 days |
| `part_log` | New, merged, downloaded or deleted part | "Too many parts", merge load, replication | Medium, with many INSERTs high | 7 days |
| `metric_log` | Interval, with about 2,100 columns | What did the server do at 03:12? | Low at 10 s | 7 days |
| `error_log` | Error type and interval | When did an error start? | Tiny | 14 days |
| `asynchronous_insert_log` | Asynchronous INSERT | Rejected or slow small INSERTs | Medium to high | 3 days. `app_rw` and `langfuse` use asynchronous INSERTs |
| `backup_log` | Step of a BACKUP or RESTORE | Proof that backups worked | Tiny | 90 days |
| `blob_storage_log` | Upload or deletion in S3 | Problems with backups to S3 | Low | 7 days |
| `crash_log` | Crash | Stack trace after a crash | Tiny | Comes from the image, no TTL |

**Off here**

| Table | One row per | Turn it on for | Volume | Also needed |
|---|---|---|---|---|
| `text_log` | Log message | Searching the server log with SQL on all nodes | High, with `trace` very high | Set its own `level` |
| `trace_log` | Sample of a stack | Where does a query spend CPU or memory? | High | `query_profiler_*` above 0. Our profile sets 0 |
| `processors_profile_log` | Step of a query plan | Which step of a query is slow? | High: many rows per query | Nothing. It logs **every** query as soon as it exists |
| `query_thread_log` | Thread of a query | Uneven work between threads | High | `log_query_threads = 1` |
| `query_metric_log` | Second of a running query | Memory of a long query over time | High | Nothing |
| `asynchronous_metric_log` | Metric and second, about 200 metrics | History without Prometheus | High: 17 million rows per day | Prometheus has the same values |
| `session_log` | Login, logout, failed login | **Security audit** | Low to medium | Commented out in the image too, so it is not in our file |
| `opentelemetry_span_log` | Section of a trace | Tracing across services | High | `opentelemetry_start_trace_probability` or a trace header |
| `zookeeper_log` | Request to Keeper | Debugging Keeper traffic | Very high | Not active in the image |
| `aggregated_zookeeper_log` | Group of Keeper requests | Keeper load per table path | Medium | The better first choice |
| `zookeeper_connection_log` | Connection to Keeper | Lost Keeper sessions | Tiny | |
| `background_schedule_pool_log` | Background task above 30 ms | Slow background tasks | Medium | |
| `instrumentation_trace_log` | Call of an instrumented function | ClickHouse developers | - | |
| `iceberg_metadata_log`, `delta_lake_metadata_log` | Metadata file | Data lake tables | - | |
| `s3queue_log`, `azure_queue_log` | Imported file | `S3Queue`, `AzureQueue` tables | Low | |
| `filesystem_cache_log`, `filesystem_read_prefetches_log` | Cache access | Tables stored on S3 | High | |
| `dead_letter_queue` | Unreadable message | Kafka and RabbitMQ tables | Low | |
| `transactions_info_log` | Transaction | Experimental transactions | - | |
| `predicate_statistics_log` | Sampled filter | Statistics of filters | - | `predicate_statistics_sample_rate` above 0 |

`system.user_query_log` is not a separate table. It shows every user their own rows of `query_log`, without any grant.

### TTL
Without a TTL a table grows forever. To choose a value, ask: how late does somebody notice the problem, and how much disk does a day cost?

| Purpose | Days |
|---|---|
| Profiling (`trace_log`, `processors_profile_log`, `text_log`) | 1 to 3 |
| Operations (`part_log`, `metric_log`) | 7 to 14 |
| Finding slow queries, comparing two weeks | 14 to 30 |
| Audit (`query_log`, `session_log`, `backup_log`) | 90 to 365, or as your rules demand. Better in an [own table](#keeping-history-longer) |

Keep all log tables together below 5% of the disk. Data disappears after the day is over and a merge has run, so expect one day more than the TTL. For personal data the TTL is also the time until deletion: do not keep it longer than allowed.

**Changing the TTL renames the table.** Read [this section](#tables-ending-in-_0-and-_1) first.

### partition_by and engine
Partitions by day fit a TTL in days. Partitions by month (the default) with `ttl_only_drop_parts` would keep up to a month too long.

`engine` replaces `partition_by`, `ttl`, `order_by`, `storage_policy` and `settings` in one expression. Use it only for a different sort order or engine. **If `engine` stands together with one of the others, the server does not start.**
```xml
<query_log replace="1">
    <database>system</database>
    <table>query_log</table>
    <engine>ENGINE = MergeTree PARTITION BY event_date ORDER BY (event_date, user, event_time) TTL event_date + INTERVAL 14 DAY DELETE SETTINGS ttl_only_drop_parts = 1</engine>
    <flush_interval_milliseconds>7500</flush_interval_milliseconds>
</query_log>
```
Do not use `ReplicatedMergeTree` for log tables. It would triple the volume and stop logging exactly when Keeper has a problem.

### Buffer settings
Rows wait in memory and are written together.

| Setting | Default | What it does | When to change it |
|---|---|---|---|
| `flush_interval_milliseconds` | 7500 | Time between two writes | Almost never. For tests use `SYSTEM FLUSH LOGS` |
| `max_size_rows` | 1048576 | Rows in memory. **More rows are thrown away** until the next write | The error log says `Queue had been full`. Better reduce the volume |
| `reserved_size_rows` | 8192 | Memory reserved in advance | Never. Must not be larger than `max_size_rows` |
| `buffer_size_rows_flush_threshold` | half of `max_size_rows` | Writes earlier when this many rows wait | Lower it to save memory with `text_log` or `trace_log` |
| `flush_on_crash` | `false` (`crash_log`: `true`) | Tries to write the buffer during a crash | `true` for `query_log` and `text_log` while you look for the cause of a crash. It may fail and delays the restart |
| `collect_interval_milliseconds` | 1000 | Only `metric_log`, `error_log`, `query_metric_log`, `aggregated_zookeeper_log` | Volume is proportional: 10 s is a tenth |

`metric_log` also knows `schema_type`: `wide` (default), `transposed` (one row per metric) and `bucketed`. Dashboards usually expect `wide`.

## What goes into query_log
A query usually writes two rows.

| `type` | Meaning |
|---|---|
| `QueryStart` | Started. If no second row exists, it is still running or the server crashed |
| `QueryFinish` | Success, with duration, memory and rows |
| `ExceptionBeforeStart` | Rejected: syntax, missing rights, unknown table |
| `ExceptionWhileProcessing` | Failed while running: memory, timeout |

These are user settings. They belong into a profile.

| Setting | Default | What it does | Advice |
|---|---|---|---|
| `log_queries` | 1 | Main switch | Keep 1. `monitor` has 0, because it asks every few seconds |
| `log_queries_min_type` | `QUERY_START` | `QUERY_FINISH` removes the start rows and about half of the volume. `EXCEPTION_BEFORE_START` keeps errors only | The first step to reduce volume. You lose the trace of queries that crashed the server |
| `log_queries_min_query_duration_ms` | 0 | Logs only slower queries. Also removes the start rows and queries that failed before the start | Not together with an audit |
| `log_queries_probability` | 1 | Logs a random part, for example 0.1 | For thousands of queries per second. Not for an audit, and counts must be multiplied |
| `log_queries_cut_to_length` | 100000 | Longer query texts are cut, in bytes. Also in the log file | 10000 if INSERTs contain many values in the text |
| `log_query_settings` | 1 | Stores changed settings | Keep |
| `log_profile_events` | 1 | Stores counters per query, a large part of the size | 0 saves much, but makes analysis harder |
| `log_formatted_queries` | 0 | Also stores the formatted text | 0 |
| `log_query_views` | 1 | Fills `query_views_log` | Keep |
| `log_query_threads` | 0 | Fills `query_thread_log` | 0 |
| `log_comment` | empty | Free text from the client | Useful: applications can write their name or a request ID |

**A client can switch these off for itself**, for example with `SET log_queries = 0`, even with `readonly` 2. If `query_log` is your audit, forbid it in the `constraints` of each profile:
```xml
<constraints>
    <log_queries><readonly/></log_queries>
    <log_queries_min_type><readonly/></log_queries_min_type>
    <log_queries_min_query_duration_ms><readonly/></log_queries_min_query_duration_ms>
    <log_queries_probability><readonly/></log_queries_probability>
    <log_queries_cut_to_length><readonly/></log_queries_cut_to_length>
</constraints>
```
This is active for `app_rw` and `app_ro`: a client that sends one of these settings gets an error. `langfuse` is not restricted. For SQL users, add `log_queries CONST` and the others to their settings profile.

## Turning a table on for a while
Example: `text_log` and `trace_log` on one node.

1. Create `clickhouse/config.d/90-debug.xml` on that node. The number matters: it must come after `41-system-logs.xml`, which removes the sections.
   ```xml
   <clickhouse>
       <text_log replace="1">
           <database>system</database>
           <table>text_log</table>
           <level>information</level>
           <partition_by>event_date</partition_by>
           <ttl>event_date + INTERVAL 3 DAY DELETE</ttl>
           <settings>ttl_only_drop_parts = 1</settings>
           <flush_interval_milliseconds>7500</flush_interval_milliseconds>
       </text_log>
       <trace_log replace="1">
           <database>system</database>
           <table>trace_log</table>
           <partition_by>event_date</partition_by>
           <ttl>event_date + INTERVAL 3 DAY DELETE</ttl>
           <settings>ttl_only_drop_parts = 1</settings>
           <flush_interval_milliseconds>7500</flush_interval_milliseconds>
           <symbolize>true</symbolize>
       </trace_log>
   </clickhouse>
   ```
2. Restart this node: `./scripts/deploy.sh <node_id> && ./scripts/healthcheck.sh`. **A restart is necessary**, a reload does not create the table.
3. The table appears at the first write, or at once with `SYSTEM FLUSH LOGS`.

`level` inside `text_log` can be more detailed than the file. With `trace` there, the file stays small and only the table grows.

**Turning it off again:** delete `90-debug.xml` and deploy again. The table **stays** with its data, and nothing is added. The TTL still applies. To free the space at once, a human runs on that node:
```sql
DROP TABLE system.text_log SYNC;
DROP TABLE system.trace_log SYNC;
```
Dropping a log table is safe. If its section is still active, ClickHouse creates it again. `TRUNCATE TABLE system.query_log` empties one.

## Tables ending in _0 and _1
At the first write after a start, ClickHouse compares the existing table with the configuration. If anything differs (`ttl`, `partition_by`, `settings`, or new columns after an upgrade), it does not change the table. It **renames** it to `query_log_0` (then `_1`, `_2`, the highest number is the newest) and creates an empty `query_log`.

- The history is still there, but queries on `query_log` no longer see it.
- An old table with a TTL still deletes its old rows. A table without a TTL becomes read-only and stays until somebody drops it.
- **Materialized views on the log table stay connected to the old table and receive nothing more.** We saw this in 26.8. Create them again after every change or upgrade.

All versions together:
```sql
SELECT _table, count() AS row_count, min(event_time) AS oldest, max(event_time) AS newest
FROM merge('system', '^query_log(_[0-9]+)?$') GROUP BY _table ORDER BY newest DESC;
```
A permanent way are the `all_...` tables, for example `system.all_query_log`. They cost no space. Add this and restart:
```xml
<create_union_system_log_tables>
    <merge_rotated_tables>true</merge_rotated_tables>
</create_union_system_log_tables>
```
Dropping old versions, on each node, when nobody needs the history: `DROP TABLE system.query_log_0 SYNC`. `healthcheck.sh` reports such tables. See [UPGRADE.md](UPGRADE.md).

## How much space do the log tables use?
```sql
SELECT table, sum(p.rows) AS row_count, formatReadableSize(sum(p.bytes_on_disk)) AS size,
       round(sum(p.bytes_on_disk) / sum(p.rows)) AS bytes_per_row,
       formatReadableSize(sum(p.bytes_on_disk) / uniqExact(p.partition)) AS per_day,
       min(p.partition) AS oldest
FROM system.parts AS p
WHERE p.active AND p.database = 'system'
GROUP BY table ORDER BY sum(p.bytes_on_disk) DESC;
```
`per_day` is correct for tables with daily partitions. Then: disk = `per_day` x (TTL + 1).

For orientation: `query_log` needed 100 to 130 bytes per row in our test with very similar short queries. Real queries need more, often several hundred bytes. 100 queries per second are 17 million rows per day, so a few GB per day.

Who fills it:
```sql
SELECT user, type, count() AS row_count, formatReadableSize(sum(length(query))) AS query_text
FROM system.query_log WHERE event_date = today() GROUP BY ALL ORDER BY row_count DESC LIMIT 20;
```

## Keeping history longer

| Way | Good for | Disadvantage |
|---|---|---|
| Longer `ttl` | Weeks to a few months | Everything is kept. Renames the table once |
| Own table with a materialized view | Audit: only some rows and columns, for years | Must be created again after a rename |
| Export to S3 | Archive | Needs a timer, slower to query |

System log tables are **not** in our backups.

**Own table.** In the database `app` the definition reaches all nodes, and `ReplicatedMergeTree` protects the rows against the loss of a node. Each node adds its own rows.
```sql
CREATE TABLE app.audit_log
(
    event_date Date, event_time DateTime, host LowCardinality(String), user LowCardinality(String), address String,
    query_kind LowCardinality(String), type LowCardinality(String), query String, exception_code Int32
)
ENGINE = ReplicatedMergeTree
PARTITION BY toYYYYMM(event_date) ORDER BY (event_date, user, event_time)
TTL event_date + INTERVAL 1 YEAR DELETE;

CREATE MATERIALIZED VIEW app.audit_log_mv TO app.audit_log AS
SELECT event_date, event_time, hostName() AS host, user, toString(address) AS address, query_kind,
       toString(type) AS type, query, exception_code
FROM system.query_log
WHERE type != 'QueryStart' AND is_initial_query AND query_kind NOT IN ('Select', 'Insert');
```
`app_rw` and `app_ro` can read everything in `app`, and `app_rw` could delete it. For a real audit use a separate database that only `admin` can reach. After a rename (see above): drop the view, create it again, and copy the gap with `INSERT INTO ... SELECT` from `query_log_N`.

**Export to S3**, once per day and node, as `admin`. The host is already allowed and the login comes from the named collection:
```sql
INSERT INTO FUNCTION s3(backup_s3, filename = 'logs/query_log/2027-01-01/replica-1.parquet', format = 'Parquet')
SELECT * FROM system.query_log WHERE event_date = '2027-01-01';
```
`filename` is added to the `url` of the collection. Use another file name on each node. The rule that deletes old backups after 35 days also applies in this bucket. Use another bucket for a longer archive.

## Sensitive data in logs

**Hidden automatically.** ClickHouse replaces known secrets in the logs and tables: passwords in `CREATE USER ... IDENTIFIED BY`, keys in `s3(...)`, passwords in `mysql(...)` and in dictionary sources. Named collections are safer still, because the secret is never in the query.

**Not hidden:**
- Values in the query: `WHERE email = 'bob@example.com'`. This includes prompts and names in INSERTs with values in the text.
- Statements with a syntax error. Do not rely on hiding there.
- Secrets in places ClickHouse does not know, for example in a comment or in the path of a URL.

**Who can read it:** `admin`, `backup`, `monitor` and `langfuse` can read `query_log`. People with access to `$DATA_ROOT/logs` can read the files. For normal users `system.user_query_log` is enough. Do not grant `query_log`.

**query_masking_rules** replace text with a regular expression (RE2) before it is stored. They apply to the log files, `query_log`, `text_log` and `system.processes`. New file `clickhouse/config.d/42-masking.xml`:
```xml
<clickhouse>
    <query_masking_rules>
        <rule>
            <name>hide e-mail addresses</name>
            <regexp>[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}</regexp>
            <replace>[email]</replace>
        </rule>
        <rule>
            <name>hide API keys</name>
            <regexp>sk-[A-Za-z0-9_-]{16,}</regexp>
            <replace>[key]</replace>
        </rule>
    </query_masking_rules>
</clickhouse>
```
- Needs a restart, on **all** nodes: each node masks only its own logs.
- Rows that already exist do not change.
- The result of the query does not change. Users with rights still see the data.
- Every rule runs over every query and every message. Use few and simple rules.
- Check that it works: `SELECT value FROM system.events WHERE event = 'QueryMaskingRulesMatch'`.

The best protection is that applications send values as query parameters or as data, not inside the SQL text.

## Recipes

### Who did what
```sql
-- changes to tables, users and data, all nodes
SELECT event_time, hostName() AS host, user, address, query_kind, type, substring(query, 1, 200) AS q
FROM clusterAllReplicas('ch_cluster', system.query_log)
WHERE event_date >= today() - 7 AND type != 'QueryStart' AND is_initial_query
  AND query_kind NOT IN ('Select', 'Insert', 'Show', 'Describe', 'Explain', 'Set')
ORDER BY event_time DESC LIMIT 100;

-- who read a table
SELECT user, count() AS queries, max(event_time) AS last_time
FROM clusterAllReplicas('ch_cluster', system.query_log)
WHERE event_date >= today() - 7 AND type = 'QueryFinish' AND has(tables, 'app.events')
GROUP BY user ORDER BY queries DESC;
```
For a complete audit you also need: `session_log` (logins, see below), the [constraints](#what-goes-into-query_log) against switching off, a longer TTL or an own table, and `log_queries_min_type` and `log_queries_probability` at their defaults.

`session_log` is not active here, so failed logins are only in the error log. To turn it on permanently, add it to `41-system-logs.xml` on all nodes:
```xml
<session_log replace="1">
    <database>system</database>
    <table>session_log</table>
    <partition_by>event_date</partition_by>
    <ttl>event_date + INTERVAL 90 DAY DELETE</ttl>
    <settings>ttl_only_drop_parts = 1</settings>
    <flush_interval_milliseconds>7500</flush_interval_milliseconds>
</session_log>
```
Then failed logins are: `SELECT user, client_address, count() FROM system.session_log WHERE type = 'LoginFailure' GROUP BY ALL`.

### Find slow queries
Start with the query in [TROUBLESHOOTING.md](TROUBLESHOOTING.md#queries-and-memory). Then look at one of them:
```sql
SELECT query_duration_ms, formatReadableSize(memory_usage) AS memory, read_rows, formatReadableSize(read_bytes) AS read,
       result_rows, ProfileEvents['SelectedMarks'] AS marks, ProfileEvents['OSCPUVirtualTimeMicroseconds'] / 1e6 AS cpu_s,
       ProfileEvents['ExternalSortWritePart'] AS sort_files, Settings
FROM system.query_log
WHERE query_id = '...' AND type = 'QueryFinish' FORMAT Vertical;
```
Many `read_rows` and few `result_rows` mean: the `ORDER BY` of the table does not fit the filter.

Where does the CPU time go? Turn on `trace_log` as [above](#turning-a-table-on-for-a-while), run the query with `SETTINGS query_profiler_cpu_time_period_ns = 10000000`, then:
```sql
SELECT count() AS samples, arrayStringConcat(arraySlice(symbols, 1, 5), ' < ') AS stack
FROM system.trace_log WHERE query_id = '...' AND trace_type = 'CPU'
GROUP BY stack ORDER BY samples DESC LIMIT 10;
```

### Debug a crash
1. Was it a crash or the memory limit? Exit code 137 means killed by the kernel: `journalctl -k | grep -i oom`. Then ClickHouse has written nothing about it.
2. Stack trace: `podman unshare grep -A 30 '<Fatal>' $DATA_ROOT/logs/clickhouse-server.err.log`
3. The same as a table, if it could still be written: `SELECT event_time, signal, query_id, trace_full FROM system.crash_log ORDER BY event_time DESC LIMIT 1 FORMAT Vertical`. The table exists only after its first write or `SYSTEM FLUSH LOGS`.
4. What ran at that moment? Queries with a start and without an end:
   ```sql
   SELECT event_time, user, query_id, substring(query, 1, 200) AS q FROM system.query_log
   WHERE event_date >= today() - 1 AND is_initial_query
     AND query_id IN (SELECT query_id FROM system.query_log WHERE event_date >= today() - 1
                      GROUP BY query_id HAVING countIf(type = 'QueryStart') > 0 AND countIf(type != 'QueryStart') = 0)
   ORDER BY event_time DESC LIMIT 20;
   ```
   Queries that are running now are in the list too.
5. The server does not start: `podman logs clickhouse-server`, then `<startup_level>debug</startup_level>` in the logger.

### Debug replication
1. The state is in `system.replicas` and `system.replication_queue`, not in a log. See [TROUBLESHOOTING.md](TROUBLESHOOTING.md).
2. What happened to the parts of a table:
   ```sql
   SELECT event_time, event_type, part_name, rows, duration_ms, error, exception FROM system.part_log
   WHERE event_date = today() AND database = 'app' AND table = 'events' AND (error != 0 OR event_type = 'DownloadPart')
   ORDER BY event_time DESC LIMIT 50;
   ```
3. Errors with Keeper: `podman unshare grep -iE 'zookeeper|keeper|session' $DATA_ROOT/logs/clickhouse-server.err.log | tail -50`, then the Keeper log on all three nodes for the same time.
4. Changing leaders or elections: Keeper log. If that is not enough, `raft_logs_level` `debug` on one Keeper.
5. Lost sessions over days: turn on `zookeeper_connection_log`. It is tiny.

### Reduce the volume
In this order. Measure after each step.
1. Drop old `_N` tables.
2. Turn off tables you do not use. Check `90-debug.xml`.
3. `log_queries_min_type` = `QUERY_FINISH`: about half of `query_log`.
4. Shorter TTL for `part_log`, `query_views_log`, `asynchronous_insert_log`.
5. `log_queries_cut_to_length` = 10000, if the texts are long.
6. `log_profile_events` = 0 for a user with very many small queries.
7. `log_queries_probability` last, because then rows are missing.

Often the better solution is in the application: larger INSERTs, connection pooling, fewer health check queries.

## Typical mistakes

| Mistake | Result |
|---|---|
| Leaving `trace` or `debug` on | The files rotate within hours. The interesting part is gone when you need it |
| A log table without `ttl` | Grows until the disk is full |
| `engine` together with `partition_by` or `ttl` | The server does not start |
| Changing `ttl` and missing the history | It is in `query_log_0` |
| A materialized view on `query_log` that is not created again | The audit stops without an error |
| Waiting for a new log table without a restart | It never appears |
| Looking for queries of one node on another | Log tables are not replicated. Use `clusterAllReplicas` |
| Reading `query_log` right after the query | Up to 7.5 seconds delay. `SYSTEM FLUSH LOGS` helps |
| No condition on `event_date` | Reads all days. Always filter by `event_date` first |
| Counting without a condition on `type` | Every query counts twice |
| Counting without `is_initial_query` | Parts of distributed queries count as well |
| `log_queries = 0` "for speed" | Saves almost nothing. The next problem cannot be explained |
| Deleting the Keeper directory `coordination/log`, because it is called log | Loss of metadata |
| Sharing log files or `query_log` unchecked | They contain values from queries, addresses and user names |
