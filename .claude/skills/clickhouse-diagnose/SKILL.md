---
name: clickhouse-diagnose
description: Find the cause of a problem in this ClickHouse cluster: node down, read-only tables, replication lag, slow or failing queries, memory errors, full disk, failed logins, failed backups. Use for any alert, error message or "ClickHouse is slow".
---

# Diagnose

Read-only until the cause is known. Rules: `AGENTS.md`.

1. **Scope.** On every node: `./scripts/healthcheck.sh`. Note which nodes fail and with which text.
2. **Order.** Check from the bottom up; the first failure usually explains the rest.
   1. VM reachable, disk not full: `df -h $DATA_ROOT`, `uptime`, `cat /proc/pressure/io`
   2. Containers: `podman ps -a`, `systemctl --user status clickhouse-cluster`
   3. Keeper: `curl -s localhost:9182/ready`. Fewer than two healthy Keepers explain every read-only table
   4. Server: `curl -s localhost:8123/replicas_status`
   5. Replication, then queries
3. **Evidence.**
   ```bash
   podman unshare tail -n 100 $DATA_ROOT/logs/clickhouse-server.err.log
   ```
   ```sql
   SELECT name, value, last_error_time, substring(last_error_message, 1, 200) AS message
   FROM system.errors WHERE last_error_time > now() - INTERVAL 1 HOUR ORDER BY last_error_time DESC LIMIT 20;

   SELECT event_time, user, query_duration_ms, formatReadableSize(memory_usage) AS memory, exception_code, substring(query, 1, 150) AS query
   FROM clusterAllReplicas('ch_cluster', system.query_log)
   WHERE event_time > now() - INTERVAL 1 HOUR AND type != 'QueryStart'
   ORDER BY exception_code != 0 DESC, query_duration_ms DESC LIMIT 20;

   SELECT database, table, type, num_tries, substring(last_exception, 1, 200) AS error
   FROM system.replication_queue WHERE last_exception != '' LIMIT 20;
   ```
4. **Look up** the exact error name in `docs/TROUBLESHOOTING.md` and follow that section.
5. **Report**: cause, evidence (the line that proves it), effect on reads and writes, proposed fix, risk. Ask before anything from the "Ask a human" level.

Do not restart as a first step: it removes evidence and can take away the quorum.
