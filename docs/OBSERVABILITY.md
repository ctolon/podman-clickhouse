# Logs, metrics and profiling

| Question | Look at | Kept for |
|---|---|---|
| Is something wrong now? | `healthcheck.sh`, [Prometheus alerts](#prometheus) | - |
| How did load, memory and lag develop? | Prometheus, or `system.metric_log` without it | Prometheus setting / 7 days |
| Who ran which query, how long, which error? | `system.query_log` | 14 days |
| What did the server say? | Log files, or the [container output](#logs-to-the-container-output) | Size, or time with journald |
| Why is this query slow? | [Profiling](#profiling) | 3 days, when turned on |

Every single option of the logger and all log tables are in [CONFIG_REFERENCE.md](CONFIG_REFERENCE.md#logging). This document shows how to put them to use.

## Log tables with a TTL
**Yes, ClickHouse deletes old log rows by itself**, and it is turned on here. Each table in `clickhouse/config.d/41-system-logs.xml` has:
```xml
<query_log replace="1">
    <database>system</database>
    <table>query_log</table>
    <partition_by>event_date</partition_by>                <!-- one partition per day -->
    <ttl>event_date + INTERVAL 14 DAY DELETE</ttl>
    <settings>ttl_only_drop_parts = 1</settings>           <!-- drops whole files: costs almost nothing -->
    <flush_interval_milliseconds>7500</flush_interval_milliseconds>
</query_log>
```

| Table | Here | Table | Here |
|---|---|---|---|
| `query_log` | 14 days | `metric_log` | 7 days |
| `error_log` | 14 days | `part_log`, `query_views_log`, `blob_storage_log` | 7 days |
| `backup_log` | 90 days | `asynchronous_insert_log` | 3 days |

**Change the time:** edit the `<ttl>`, run `./scripts/validate-config.py`, then deploy one node after the other. ClickHouse renames the old table to `query_log_0` and starts a new one. The old rows disappear by their old TTL. See [Tables ending in _0](CONFIG_REFERENCE.md#tables-ending-in-_0-and-_1).

Do not use `ALTER TABLE system.query_log MODIFY TTL`. The table then differs from the file, and after the next restart it is renamed as well.

**Check it:**
```sql
SELECT table, min(partition) AS oldest_day, max(partition) AS newest_day, formatReadableSize(sum(bytes_on_disk)) AS size
FROM system.parts WHERE active AND database = 'system' AND table LIKE '%_log%' GROUP BY table ORDER BY sum(bytes_on_disk) DESC;
```
Longer than about 90 days: use an own table or S3, see [Keeping history longer](CONFIG_REFERENCE.md#keeping-history-longer). Log files on disk have no TTL, only a size (`size` x `count`).

## Logs to the container output
By default, server and Keeper write rotating files under `$DATA_ROOT`. Send everything to the container output instead when a collector reads the container logs, or when you want to **keep logs for a certain time** with journald.

| | Files (default) | Container output + `k8s-file` | Container output + `journald` |
|---|---|---|---|
| Limit | Size and number of files | Size only. **At the limit the old log is thrown away completely** | Size **and time** |
| Read with | `podman unshare tail` | `podman logs` | `podman logs`, `journalctl` |
| Best for | Default. Error log in its own file | Not recommended for this | Fixed retention, collectors |

**1. ClickHouse.** Create `clickhouse/config.d/45-stdout.xml`:
```xml
<clickhouse>
    <logger>
        <!-- No files any more. Without these two lines everything is written twice -->
        <log remove="1"/>
        <errorlog remove="1"/>
        <console>1</console>
        <console_log_level>information</console_log_level>
        <!-- Optional: one JSON object per line, for Loki, Elasticsearch or Splunk -->
        <formatting><type>json</type></formatting>
    </logger>
</clickhouse>
```
**2. Keeper.** In `keeper/keeper_config.xml` replace the lines `log`, `errorlog`, `size`, `count` and `compress` by `<console>1</console>`.

**3. Podman.** In `compose.yml` replace the `logging` block:
```yaml
    logging: &logging
      driver: journald
```
**4. Retention.** On every VM as root, `/etc/systemd/journald.conf.d/clickhouse.conf`:
```ini
[Journal]
Storage=persistent
# Whichever comes first. Applies to the whole journal of the machine, not only to ClickHouse
MaxRetentionSec=30day
SystemMaxUse=10G
SystemKeepFree=20G
MaxFileSec=1day
# Default: more than 10000 lines in 30 s are thrown away
RateLimitIntervalSec=30s
RateLimitBurst=100000
```
```bash
sudo systemctl restart systemd-journald
./scripts/validate-config.py && ./scripts/deploy.sh <node_id>       # one node after the other
```
**5. Read.**
```bash
podman logs --since 1h clickhouse-server
sudo journalctl CONTAINER_NAME=clickhouse-server --since "2 hours ago" -o cat | grep '"level":"Error"'
sudo journalctl --disk-usage
```
The journal lies on the system disk, not on the data disk. Commands in our documents that read `$DATA_ROOT/logs` do not work after the change. `healthcheck.sh` is not affected. To go back, delete the file and undo steps 2 and 3.

**Never send the log tables to the output.** `query_log` as a table is smaller, can be searched and has its TTL.

## Prometheus
Server and Keeper have a built-in endpoint. No exporter is needed.

| Target | Address | Series |
|---|---|---|
| ClickHouse | `http://<node>:9363/metrics` | About 3600 |
| Keeper | `http://<node>:9364/metrics` | About 1100 |
| HAProxy, if used | `http://<lb>:8405/metrics` | See [LOAD_BALANCING.md](LOAD_BALANCING.md) |

1. Put the Prometheus machine into `MONITORING_CIDR` in `cluster.env`, and deploy. This also opens the firewall with Ansible; otherwise see [HOST.md](HOST.md).
2. Copy [`monitoring/prometheus.yml`](../monitoring/prometheus.yml) (targets) and [`monitoring/alerts.yml`](../monitoring/alerts.yml) (rules) to Prometheus. Change the addresses.
3. Check: `promtool check config prometheus.yml`. In Prometheus, `up` must be 1 for all six targets.

The endpoint has no password. The firewall is the protection. It contains numbers only, no query texts.

**How to read the names:**

| Prefix | Meaning | Use with |
|---|---|---|
| `ClickHouseProfileEvents_` | Counter since the start | `rate(...[5m])` |
| `ClickHouseMetrics_` | Value right now | As it is |
| `ClickHouseAsyncMetrics_` | Measured every few seconds: disk, memory, lag | As it is |
| `ClickHouseErrorMetric_` | Errors by name | `increase(...[1h])` |

**A dashboard in 16 queries.** All were run against a cluster of this project.

| Panel | PromQL |
|---|---|
| Queries per second | `rate(ClickHouseProfileEvents_Query[5m])` |
| Failed queries per second | `rate(ClickHouseProfileEvents_FailedQuery[5m])` |
| Running queries | `ClickHouseMetrics_Query` |
| Average SELECT time (s) | `rate(ClickHouseProfileEvents_SelectQueryTimeMicroseconds[5m]) / rate(ClickHouseProfileEvents_SelectQuery[5m]) / 1e6` |
| Inserted rows per second | `rate(ClickHouseProfileEvents_InsertedRows[5m])` |
| CPU cores used | `rate(ClickHouseProfileEvents_OSCPUVirtualTimeMicroseconds[5m]) / 1e6` |
| Threads waiting for a CPU | `rate(ClickHouseProfileEvents_OSCPUWaitMicroseconds[5m]) / 1e6` |
| Memory, share of the container | `ClickHouseMetrics_MemoryTracking / ClickHouseAsyncMetrics_CGroupMemoryTotal` |
| Parts in the fullest partition | `ClickHouseAsyncMetrics_MaxPartCountForPartition` |
| Merges running | `ClickHouseMetrics_Merge` |
| INSERTs slowed down / refused | `rate(ClickHouseProfileEvents_DelayedInserts[5m])`, `rate(ClickHouseProfileEvents_RejectedInserts[5m])` |
| Replication delay (s) | `ClickHouseAsyncMetrics_ReplicasMaxAbsoluteDelay` |
| Replication queue | `ClickHouseAsyncMetrics_ReplicasSumQueueSize` |
| Disk used | `1 - ClickHouseAsyncMetrics_DiskAvailable{disk="default"} / ClickHouseAsyncMetrics_DiskTotal{disk="default"}` |
| Disk full in 7 days? | `predict_linear(ClickHouseAsyncMetrics_DiskAvailable{disk="default"}[1d], 7*86400) < 0` |
| Keeper: leaders (must be 1), latency (ms) | `sum(ClickHouseAsyncMetrics_KeeperIsLeader)`, `ClickHouseAsyncMetrics_KeeperAvgLatency` |

Averages hide slow queries. For percentiles use `query_log`:
```sql
SELECT toStartOfFiveMinutes(event_time) AS t, user, count() AS queries, quantiles(0.5, 0.95, 0.99)(query_duration_ms) AS ms
FROM system.query_log WHERE type = 'QueryFinish' AND event_date = today() GROUP BY t, user ORDER BY t DESC LIMIT 50;
```
**Without Prometheus**, `http://<node>:8123/dashboard` shows a built-in dashboard from `metric_log`. Log in as `admin` from a machine in `ADMIN_CIDR`.

## Profiling
Start at the top. Most problems are solved after step 2.

**1. Find the query.** By total time, not by single runs:
```sql
SELECT normalized_query_hash AS hash, any(substring(query, 1, 100)) AS example, count() AS runs, round(sum(query_duration_ms) / 1000) AS total_s,
       round(quantile(0.95)(query_duration_ms)) AS p95_ms, formatReadableSize(max(memory_usage)) AS max_memory, sum(read_rows) AS read_rows
FROM system.query_log WHERE type = 'QueryFinish' AND event_time > now() - INTERVAL 1 DAY
GROUP BY hash ORDER BY total_s DESC LIMIT 20;
```
**2. Does it read too much?** Compare `read_rows` with the result.
```sql
EXPLAIN indexes = 1 SELECT ...;          -- "Granules: 12/9000" is good, "9000/9000" reads the whole table
EXPLAIN PIPELINE SELECT ...;             -- how parallel it runs
```
If all granules are read, the filter does not fit to `ORDER BY` of the table.

**3. Where does the time go?** Counters of one query:
```sql
SELECT query_duration_ms, ProfileEvents['OSCPUVirtualTimeMicroseconds'] / 1000 AS cpu_ms, ProfileEvents['OSCPUWaitMicroseconds'] / 1000 AS waiting_for_cpu_ms,
       ProfileEvents['OSIOWaitMicroseconds'] / 1000 AS disk_ms, ProfileEvents['NetworkReceiveElapsedMicroseconds'] / 1000 AS network_ms,
       ProfileEvents['SelectedMarks'] AS granules, ProfileEvents['ExternalAggregationWritePart'] AS spilled_to_disk
FROM system.query_log WHERE type = 'QueryFinish' AND query_id = '<query_id>';
```

| High value | Meaning |
|---|---|
| `cpu_ms` near duration x threads | Real work: read less, or use simpler functions |
| `waiting_for_cpu_ms` | Too many queries at the same time |
| `disk_ms` | Data does not come from the page cache |
| `spilled_to_disk` | `GROUP BY` too large for its memory limit |

The same live in the client: `./scripts/client.sh admin "SELECT ..." --print-profile-events`. Log lines of one query: `--send_logs_level=trace`.

**4. Which step, which function?** These tables are off by default, because they are large. Turn them on **on one node**, for as long as needed: `clickhouse/config.d/90-profiling.xml`
```xml
<clickhouse>
    <trace_log replace="1">
        <database>system</database>
        <table>trace_log</table>
        <partition_by>event_date</partition_by>
        <ttl>event_date + INTERVAL 3 DAY DELETE</ttl>
        <settings>ttl_only_drop_parts = 1</settings>
        <flush_interval_milliseconds>7500</flush_interval_milliseconds>
    </trace_log>
    <processors_profile_log replace="1">
        <database>system</database>
        <table>processors_profile_log</table>
        <partition_by>event_date</partition_by>
        <ttl>event_date + INTERVAL 3 DAY DELETE</ttl>
        <settings>ttl_only_drop_parts = 1</settings>
        <flush_interval_milliseconds>7500</flush_interval_milliseconds>
    </processors_profile_log>
    <query_metric_log replace="1">
        <database>system</database>
        <table>query_metric_log</table>
        <partition_by>event_date</partition_by>
        <ttl>event_date + INTERVAL 3 DAY DELETE</ttl>
        <settings>ttl_only_drop_parts = 1</settings>
        <flush_interval_milliseconds>7500</flush_interval_milliseconds>
        <collect_interval_milliseconds>1000</collect_interval_milliseconds>
    </query_metric_log>
</clickhouse>
```
Deploy the node. The profiler is also off in our profiles, so switch it on for the query you examine, as `admin` on that node:
```sql
SELECT ... SETTINGS query_profiler_cpu_time_period_ns = 10000000, query_profiler_real_time_period_ns = 10000000, log_processors_profiles = 1;
SYSTEM FLUSH LOGS;
```
```sql
-- Steps of the query: which one works, which one waits for input
SELECT name, round(sum(elapsed_us) / 1000) AS work_ms, round(sum(input_wait_elapsed_us) / 1000) AS wait_ms, sum(output_rows) AS output_rows
FROM system.processors_profile_log WHERE query_id = '<query_id>' GROUP BY name ORDER BY work_ms DESC;

-- Functions that use the CPU
SELECT count() AS samples, demangle(addressToSymbol(trace[1])) AS function
FROM system.trace_log WHERE query_id = '<query_id>' AND trace_type = 'CPU'
GROUP BY function ORDER BY samples DESC LIMIT 20 SETTINGS allow_introspection_functions = 1;

-- Memory and CPU of the query, second by second
SELECT event_time, formatReadableSize(memory_usage) AS memory, ProfileEvent_OSCPUVirtualTimeMicroseconds / 1e6 AS cpu_cores
FROM system.query_metric_log WHERE query_id = '<query_id>' ORDER BY event_time;
```
**Flame graph.** Write the stacks to a file and open it at a local copy of [speedscope](https://github.com/jlfwong/speedscope), or use `flamegraph.pl`. `Real` instead of `CPU` shows waiting time.
```bash
./scripts/client.sh admin "SELECT arrayStringConcat(arrayReverse(arrayMap(x -> replaceAll(demangle(addressToSymbol(x)), ';', ':'), trace)), ';') AS stack, count()
  FROM system.trace_log WHERE query_id = '<query_id>' AND trace_type = 'CPU' GROUP BY stack
  SETTINGS allow_introspection_functions = 1 FORMAT TSV" | tr '\t' ' ' > query.folded
```
**5. What is the server doing right now?** Also when queries hang. Needs no table:
```sql
SELECT thread_name, count() AS threads, arrayStringConcat(arraySlice(arrayMap(x -> demangle(addressToSymbol(x)), trace), 1, 6), '\n') AS stack
FROM system.stack_trace GROUP BY thread_name, trace ORDER BY threads DESC LIMIT 20 SETTINGS allow_introspection_functions = 1;
```
This is how we found the [stuck replication queue](TROUBLESHOOTING.md#replication-queue-is-stuck).

**Turn it off again:** delete `90-profiling.xml`, deploy the node, and drop the three tables on it, or let the TTL empty them.

## Tested
Log output without files and JSON format, the profiling tables and queries, all PromQL queries and the alert rules (`promtool`) with ClickHouse 26.8.73.10; journald with rootless Podman on Ubuntu 24.04. Not tested: deletion by journald after `MaxRetentionSec`, and the flame graph programs.
