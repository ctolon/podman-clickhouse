"""The state of each node in three small queries. Only numbers of the server, no names of tables or users: this may come from the monitor account."""
import time

from .clickhouse import ClickHouseError
from .web import count, duration, explain, size

METRICS = ("MemoryTracking", "Query", "ReadonlyReplica", "TCPConnection", "HTTPConnection", "InterserverConnection", "DelayedInserts", "Merge", "PartMutation", "ReplicatedFetch", "BackgroundMergesAndMutationsPoolTask",
           "BackgroundMergesAndMutationsPoolSize", "ZooKeeperSession", "PendingAsyncInsert", "MarkCacheBytes", "PrimaryIndexCacheBytes", "UncompressedCacheBytes", "QueryCacheBytes", "BrokenDisks", "BrokenDistributedFilesToInsert")
ASYNC = ("Uptime", "OSUserTimeNormalized", "OSSystemTimeNormalized", "LoadAverage1", "OSMemoryAvailable", "OSMemoryTotal", "MaxPartCountForPartition", "ReplicasMaxAbsoluteDelay", "ReplicasSumQueueSize", "NumberOfTables",
         "TotalPartsOfMergeTreeTables", "TotalRowsOfMergeTreeTables", "TotalBytesOfMergeTreeTables", "LongestRunningMerge")
SERVER = ("max_server_memory_usage", "max_connections", "max_concurrent_queries", "mark_cache_size", "primary_index_cache_size", "uncompressed_cache_size", "background_merges_mutations_concurrency_ratio")
MAIN = """SELECT version() AS version, CAST(groupArray((k, v)), 'Map(String, Float64)') AS n FROM (
    SELECT metric AS k, toFloat64(value) AS v FROM system.metrics WHERE metric IN %s
    UNION ALL SELECT metric, value FROM system.asynchronous_metrics WHERE metric IN %s
    UNION ALL SELECT name, toFloat64OrZero(value) FROM system.server_settings WHERE name IN %s
    UNION ALL SELECT name, toFloat64OrZero(value) FROM system.merge_tree_settings WHERE name IN ('parts_to_delay_insert', 'parts_to_throw_insert')
    UNION ALL SELECT 'warnings', toFloat64(count()) FROM system.warnings
    UNION ALL SELECT 'obsolete', toFloat64(count()) FROM (SELECT name FROM system.server_settings WHERE is_obsolete AND changed UNION ALL SELECT name FROM system.merge_tree_settings WHERE is_obsolete AND changed)
    UNION ALL SELECT 'crashes', toFloat64(sum(ifNull(total_rows, 0))) FROM system.tables WHERE database = 'system' AND name = 'crash_log'
    UNION ALL SELECT 'failed_dictionaries', toFloat64(count()) FROM system.dictionaries WHERE last_exception != ''
    UNION ALL SELECT 'failed_mutations', toFloat64(countIf(latest_fail_reason != '')) FROM system.mutations WHERE NOT is_done
    UNION ALL SELECT 'waiting_mutations', toFloat64(count()) FROM system.mutations WHERE NOT is_done
    UNION ALL SELECT 'disk_used', toFloat64(total_space - free_space) FROM (SELECT * FROM system.disks WHERE NOT is_remote ORDER BY free_space / total_space LIMIT 1)
    UNION ALL SELECT 'disk_size', toFloat64(total_space) FROM (SELECT * FROM system.disks WHERE NOT is_remote ORDER BY free_space / total_space LIMIT 1)
)""" % (METRICS, ASYNC, SERVER)
RATES = """SELECT sum(ProfileEvent_Query) / 60 AS queries, sum(ProfileEvent_InsertedRows) / 60 AS rows, sum(ProfileEvent_FailedQuery) AS failed, sum(ProfileEvent_OSCPUVirtualTimeMicroseconds) / 60000000 AS cores
    FROM system.metric_log WHERE event_date >= toDate(now() - 60) AND event_time > now() - 60"""
BACKUP = """SELECT dateDiff('second', max(if(status = 'BACKUP_CREATED', event_time, toDateTime(0))), now()) AS age, argMax(toString(status), event_time_microseconds) AS last
    FROM system.backup_log WHERE event_date > today() - 90 AND status IN ('BACKUP_CREATED', 'BACKUP_FAILED') AND extract(name, '(full|incr|manual)-[0-9]') != '' HAVING count() > 0"""


async def nodes(c):
    """[{node, state, status, facts, problems: [(state, text, link)], n}] for every configured node."""
    main, rates = await c.every(MAIN, 10, True), await c.every(RATES, 20, True)
    return [one(n, main[n], rates[n], c.ch.stuck) for n in main]


def stuck_for(memory, node, queue, blocked, at):
    """Seconds since the queue last became shorter while every merge slot is busy and nothing is fetched. Uses the numbers of earlier page views."""
    if not blocked:
        memory.pop(node, None)
        return None
    since, lowest = memory.get(node, (at, queue))
    if queue < lowest or at - since > 6 * 3600:
        since = at
    memory[node] = (since, min(queue, lowest))
    return at - since


def one(node, main, rates, memory):
    out = {"node": node, "problems": [], "facts": [], "meters": [], "note": "", "n": {}, "version": ""}
    if isinstance(main, ClickHouseError):
        if main.name == "ACCESS_DENIED":
            return {**out, "state": "", "status": "Answers", "note": "You do not have the rights to see its numbers"}
        down = main.name == "NO_NODE"
        return {**out, "state": "bad", "status": "Down" if down else "No answer",
                "problems": [("bad", "The console cannot connect. The node is down or a firewall blocks port 8123" if down else explain(main), "/server")]}
    row = main.dicts()[0]
    n, p = {k: v or 0 for k, v in row["n"].items()}, out["problems"]
    get = lambda k: n.get(k, 0)
    out.update(version=row["version"], n=n)

    def share(title, used, top, warn, bad, url, show=size):
        if top:
            percent = 100 * used / top
            state = "bad" if percent >= bad else "warn" if percent >= warn else "ok"
            out["meters"].append({"title": title, "text": "%s of %s" % (show(used), show(top)), "percent": round(min(percent, 100)), "state": state})
            if state != "ok":
                p.append((state, "%s is %.0f %% used" % (title, percent), url))
    share("Memory", get("MemoryTracking"), get("max_server_memory_usage"), 80, 92, "/queries?view=running")
    share("Disk", get("disk_used"), get("disk_size"), 75, 88, "/storage")
    share("CPU of the machine", 100 * (get("OSUserTimeNormalized") + get("OSSystemTimeNormalized")), 100, 85, 97, "/metrics", lambda v: "%.0f %%" % v)
    share("Parts in one partition", get("MaxPartCountForPartition"), get("parts_to_delay_insert") or 1000, 40, 100, "/merges", count)
    if get("ReadonlyReplica"):
        p.append(("bad", "%s tables are read-only: check Keeper" % count(get("ReadonlyReplica")), "/replication"))
    if get("ReplicasMaxAbsoluteDelay") > 60:
        p.append(("warn", "Replication is %s behind" % duration(get("ReplicasMaxAbsoluteDelay")), "/replication"))
    blocked = get("ReplicasSumQueueSize") > 20 and get("BackgroundMergesAndMutationsPoolTask") >= get("BackgroundMergesAndMutationsPoolSize") > 0 and not get("ReplicatedFetch")
    waiting = stuck_for(memory, node, get("ReplicasSumQueueSize"), blocked, main.at or time.time())
    if waiting is not None and waiting >= 120:
        p.append(("bad", "The replication queue is stuck: no task finished for %s, all merge slots are busy and nothing is fetched. See docs/TROUBLESHOOTING.md" % duration(waiting), "/replication"))
    elif waiting is not None:
        p.append(("warn", "All merge slots are busy and %s replication tasks wait. Look again in two minutes: if the number does not fall, the queue is stuck" % count(get("ReplicasSumQueueSize")), "/replication"))
    if get("background_merges_mutations_concurrency_ratio") > 1:
        p.append(("warn", "background_merges_mutations_concurrency_ratio is above 1. That can block replication", "/server?view=server"))
    if get("obsolete"):
        p.append(("warn", "%s settings are obsolete and do nothing. Remove them before the next upgrade" % count(get("obsolete")), "/server?view=server"))
    if get("DelayedInserts"):
        p.append(("bad", "%s INSERTs are slowed down because there are too many parts" % count(get("DelayedInserts")), "/merges"))
    if get("failed_mutations"):
        p.append(("bad", "%s mutations fail again and again" % count(get("failed_mutations")), "/merges"))
    if get("failed_dictionaries"):
        p.append(("warn", "%s dictionaries cannot be loaded" % count(get("failed_dictionaries")), "/objects"))
    if get("crashes"):
        p.append(("bad", "The server has crashed. Entries in crash_log: %s" % count(get("crashes")), "/errors"))
    if get("BrokenDisks") or get("BrokenDistributedFilesToInsert"):
        p.append(("bad", "A disk or a waiting Distributed INSERT is broken", "/storage"))
    if get("Uptime") < 600:
        p.append(("warn", "Restarted %s ago" % duration(get("Uptime")), "/errors"))
    share_c = get("HTTPConnection") + get("TCPConnection")
    if get("max_connections") and share_c > 0.8 * get("max_connections"):
        p.append(("warn", "%s of %s connections are in use" % (count(share_c), count(get("max_connections"))), "/queries?view=running"))
    facts = [("Running", "%s, up %s" % (row["version"], duration(get("Uptime"))))]
    if not isinstance(rates, ClickHouseError) and rates.rows:
        r = rates.dicts()[0]
        facts += [("Last minute", "%.1f queries/s, %s rows/s in" % (r["queries"] or 0, count(r["rows"]))), ("CPU of ClickHouse", "%.2f cores, load %.1f" % (r["cores"] or 0, get("LoadAverage1")))]
    facts += [("Queries now", count(max(0, get("Query") - 1))), ("Connections", "%s HTTP, %s native" % (count(get("HTTPConnection")), count(get("TCPConnection")))),
              ("Merges and mutations", "%s of %s slots" % (count(get("BackgroundMergesAndMutationsPoolTask")), count(get("BackgroundMergesAndMutationsPoolSize")))),
              ("Replication", "delay %s, %s tasks" % (duration(get("ReplicasMaxAbsoluteDelay")), count(get("ReplicasSumQueueSize"))))]
    if get("warnings"):
        facts.append(("Server warnings", count(get("warnings"))))
    worst = "bad" if any(s == "bad" for s, *_ in p) else "warn" if p else "ok"
    return {**out, "facts": facts, "state": worst, "status": "Up" if worst == "ok" else "Up, needs attention"}


async def attention(c, states):
    """The list at the top of the overview: every problem with a link to its cause."""
    out = [(s, n["node"], text, url) for n in states for s, text, url in n["problems"]]
    versions = {n["version"] for n in states if n["version"]}
    if len(versions) > 1:
        out.append(("warn", "Cluster", "The nodes run different versions: " + ", ".join(sorted(versions)), "/server"))
    down = sum(n["state"] == "bad" and not n["n"] for n in states)
    if down * 2 >= len(states) and len(states) > 1:
        out.append(("bad", "Cluster", "%d of %d nodes do not answer. Without a majority of the Keepers nobody can write" % (down, len(states)), "/keeper"))
    answers = await c.every(BACKUP, 120, True)
    found = [a.dicts()[0] for a in answers.values() if not isinstance(a, ClickHouseError) and a.rows]
    denied = any(isinstance(a, ClickHouseError) and a.name not in ("UNKNOWN_TABLE", "NO_NODE") for a in answers.values())
    age = min((f["age"] for f in found), default=None)
    backup = None if denied and not found else age
    if not denied and (age is None or age > 10**9):
        out.append(("warn", "Backups", "No finished backup is in the log", "/backups"))
    elif age is not None and age > 36 * 3600:
        out.append(("bad", "Backups", "The last finished backup is %s old" % duration(age), "/backups"))
    if any(f["last"] == "BACKUP_FAILED" for f in found):
        out.append(("bad", "Backups", "The latest backup failed", "/backups"))
    return sorted(out, key=lambda x: x[0] != "bad"), backup
