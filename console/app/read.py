"""Pages that only read. They are always available; ClickHouse decides what the person may see.
Scans of the log tables always have a time range and a LIMIT, and are cached for a minute or more."""
import asyncio
import json
import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from fastapi.responses import RedirectResponse, Response

from . import charts, health
from .clickhouse import ClickHouseError
from .config import FLAGS
from .sqlgen import PRIVILEGES, Invalid, ident
from .web import MENU, Context, Panel, button, count, duration, explain, link, reader, size

router = APIRouter()
LOG = 60        # seconds in the cache for everything that scans a log table
OWN = "query_id NOT LIKE 'console-panel-%'"
PERIODS = (("1", "1 hour"), ("6", "6 hours"), ("24", "1 day"), ("168", "7 days"))
BACKUP_NAME = "extract({0}, '((?:full|incr|manual)-[0-9TZ]+)')"
BACKUP_STATE = "multiIf(status IN ('BACKUP_CREATED', 'RESTORED'), 'ok:', status IN ('CREATING_BACKUP', 'RESTORING'), 'warn:', 'bad:') || replaceAll(lower(toString(status)), '_', ' ')"
SHORT_ERROR = "splitByString(', Stack trace', {0})[1]"


def table_url(r):
    return link("/table", database=r["Database"], table=r["Table"])


def query_url(r):
    return link("/query", id=r["Query ID"])


def period(c, default="1"):
    """The time range of a page. It is relative where possible, so that all viewers share one cached answer."""
    hours = c.field("hours") if c.field("hours") in dict(PERIODS) else default
    start, end = c.field("from"), c.field("to")
    if start:
        try:
            a = datetime.strptime(start[:16], "%Y-%m-%dT%H:%M")
            b = datetime.strptime(end[:16], "%Y-%m-%dT%H:%M") if end else None
        except ValueError:
            raise Invalid("The time must look like 2027-01-31T14:00") from None
        length = ((b or datetime.now(timezone.utc).replace(tzinfo=None)) - a).total_seconds()
        if not 60 <= length <= 7 * 86400:
            raise Invalid("Choose a period between one minute and 7 days, with the start before the end")
        to = "toDateTime('%s')" % b.strftime("%Y-%m-%d %H:%M:%S") if b else "now()"
        begin = "toDateTime('%s')" % a.strftime("%Y-%m-%d %H:%M:%S")
        return {"hours": "", "from": start[:16], "to": end[:16], "seconds": int(length), "sql": "event_date BETWEEN toDate(%s) AND toDate(%s) AND event_time BETWEEN %s AND %s" % (begin, to, begin, to)}
    return {"hours": hours, "from": "", "to": "", "seconds": int(hours) * 3600, "sql": "event_date >= toDate(now() - INTERVAL %s HOUR) AND event_time > now() - INTERVAL %s HOUR" % (hours, hours)}


def range_link(p):
    return {"from": p["from"], "to": p["to"]} if p["from"] else {"hours": p["hours"]}


# ---- overview and metrics ----

METRIC_COLUMNS = {
    "queries": "sum(ProfileEvent_Query) / {s}", "inserted": "sum(ProfileEvent_InsertedRows) / {s}", "read": "sum(ProfileEvent_SelectedBytes) / {s}", "failed": "sum(ProfileEvent_FailedQuery)",
    "cores": "sum(ProfileEvent_OSCPUVirtualTimeMicroseconds) / {s} / 1000000", "memory": "max(CurrentMetric_MemoryTracking)", "merges": "max(CurrentMetric_Merge)", "delayed": "max(CurrentMetric_DelayedInserts)",
    "connections": "max(CurrentMetric_HTTPConnection + CurrentMetric_TCPConnection)", "disk_write": "sum(ProfileEvent_OSWriteBytes) / {s}", "network": "sum(ProfileEvent_NetworkSendBytes) / {s}"}
CHARTS = {"queries": ("Queries per second", lambda v: "%.1f" % v, False), "cores": ("CPU cores used by ClickHouse", lambda v: "%.2f" % v, False), "memory": ("Memory used by ClickHouse", size, True),
          "inserted": ("Rows inserted per second", count, False), "failed": ("Failed queries", count, False), "read": ("Data read per second", size, True), "merges": ("Merges at the same time", count, False),
          "delayed": ("Slowed INSERTs", count, False), "connections": ("Open connections", count, False), "disk_write": ("Written to disk per second", size, True), "network": ("Sent over the network per second", size, True)}


async def metric_charts(c, names, p):
    """One query per node for all charts of the page, about 60 points."""
    step = max(60, p["seconds"] // 60)
    sql = "SELECT toUnixTimestamp(toStartOfInterval(event_time, INTERVAL %d SECOND)) AS t, %s FROM system.metric_log WHERE %s GROUP BY t ORDER BY t LIMIT 500" % (
        step, ", ".join(METRIC_COLUMNS[n].format(s=step) + " AS " + n for n in names), p["sql"])
    found, problems, times = {}, [], set()
    for node, a in (await c.every(sql, 30 if p["seconds"] <= 3600 else LOG, True)).items():
        if isinstance(a, ClickHouseError):
            problems.append("%s: %s" % (node, "no metric_log yet" if a.name == "UNKNOWN_TABLE" else explain(a)))
            found[node] = {}
        else:
            rows = a.dicts()[1:-1] if len(a.rows) > 3 else a.dicts()       # the first and the last step are not complete
            found[node] = {r["t"]: r for r in rows}
            times |= set(found[node])
    times = sorted(times)
    return [charts.line(CHARTS[n][0], times, {node: [rows[t][n] if t in rows else None for t in times] for node, rows in found.items()}, CHARTS[n][1], CHARTS[n][2]) for n in names], problems


@router.get("/")
async def overview(c: Context = Depends(reader)):
    states = await health.nodes(c)
    (problems, backup), (graphs, _) = await asyncio.gather(health.attention(c, states), metric_charts(c, ["queries", "cores", "memory", "inserted"], {"seconds": 3600, "sql": period_sql(1)}))
    up = sum(n["status"] not in ("Down", "No answer") for n in states)
    return c.render("overview.html", title="Overview", cluster=states, up=up, problems=problems, backup=None if backup is None or backup > 10**9 else duration(backup), charts=graphs, refresh=10,
                    known=any(n["n"] for n in states))


def period_sql(hours):
    return "event_date >= toDate(now() - INTERVAL %d HOUR) AND event_time > now() - INTERVAL %d HOUR" % (hours, hours)


@router.get("/metrics")
async def metrics(c: Context = Depends(reader)):
    p = period(c)
    (graphs, problems), states = await asyncio.gather(metric_charts(c, list(CHARTS), p), health.nodes(c))
    caches = []
    for title, used, top in (("Mark cache", "MarkCacheBytes", "mark_cache_size"), ("Primary index cache", "PrimaryIndexCacheBytes", "primary_index_cache_size"), ("Uncompressed cache", "UncompressedCacheBytes", "uncompressed_cache_size"),
                             ("Query cache", "QueryCacheBytes", None)):
        caches += [{"Cache": title, "Node": n["node"], "Used": n["n"].get(used, 0), "Limit": n["n"].get(top) if top else None} for n in states if n["n"]]
    cache = Panel("Caches", empty="No numbers").fill(["Cache", "Node", "Used", "Limit"], caches, {"Used": "size", "Limit": "size"})
    return c.render("metrics.html", title="Metrics", charts=graphs, problems=problems, p=p, periods=PERIODS, panels=[cache], refresh=30)


# ---- queries ----

VIEWS = (("running", "Running now"), ("patterns", "Patterns"), ("slow", "Slow"), ("failed", "Failed"), ("memory", "Most memory"), ("read", "Most data read"), ("recent", "Latest"), ("users", "By user"), ("tables", "By table"))
ORDER = {"slow": "query_duration_ms >= 1000 ORDER BY query_duration_ms DESC", "failed": "exception_code != 0 ORDER BY event_time DESC", "memory": "1 ORDER BY memory_usage DESC", "read": "1 ORDER BY read_bytes DESC",
         "recent": "1 ORDER BY event_time DESC"}
NUMBERS = {"Result": "state", "Duration": "ms", "Memory": "size", "Read": "size", "Rows read": "count", "Query": "code", "Queries": "count", "Failed": "count", "95 % faster than": "ms", "Average": "ms", "Total time": "ms", "Highest memory": "size",
           "Rows written": "count"}
RUNNING = """SELECT elapsed AS Elapsed, user AS User, memory_usage AS Memory, read_rows AS "Rows read", if(total_rows_approx > 0, least(100, 100 * read_rows / total_rows_approx), 0) AS Progress, query_id AS "Query ID",
    substring(replaceRegexpAll(query, '\\\\s+', ' '), 1, 200) AS Query FROM system.processes WHERE NOT is_internal AND is_initial_query AND query_id NOT LIKE 'console-panel-%' ORDER BY elapsed DESC LIMIT 100"""


def kill_form(c):
    return [lambda r: button("Stop", "/operations/kill", node=r["Node"], query_id=r["Query ID"])] if c.on("operations") else []


@router.get("/queries")
async def queries(c: Context = Depends(reader)):
    view = c.field("view") if c.field("view") in dict(VIEWS) else "running"
    p, user, text = period(c), c.field("user"), c.field("text")
    source = "FROM clusterAllReplicas({cluster:String}, system.query_log) WHERE type != 'QueryStart' AND " + p["sql"] + " AND is_initial_query AND NOT is_internal AND " + OWN
    flt = {"cluster": c.settings.cluster, "user": user, "text": text}
    source += " AND ({user:String} = '' OR user = {user:String}) AND ({text:String} = '' OR positionCaseInsensitive(query, {text:String}) > 0)"
    same = range_link(p)
    if view == "running":
        panels = [await c.each("Running now", RUNNING, {"Elapsed": "duration", "Memory": "size", "Rows read": "count", "Progress": "percent", "Query": "code"}, forms=kill_form(c), ttl=5, empty="No query is running, except those of this console")]
    elif view == "patterns":
        panels = [await c.panel("Queries grouped by pattern", """SELECT count() AS Queries, countIf(exception_code != 0) AS Failed, sum(query_duration_ms) AS "Total time", avg(query_duration_ms) AS Average, quantile(0.95)(query_duration_ms) AS "95 % faster than",
            sum(read_bytes) AS Read, max(memory_usage) AS "Highest memory", uniqExact(user) AS Users, toString(normalized_query_hash) AS _pattern, substring(replaceRegexpAll(normalizeQuery(any(query)), '\\\\s+', ' '), 1, 300) AS Query """ + source +
            """ GROUP BY normalized_query_hash ORDER BY "Total time" DESC LIMIT 100""", NUMBERS, {"Query": lambda r: link("/pattern", hash=r["_pattern"], **same)}, ttl=LOG, empty="No query in this period", note="Literals are replaced by ?. The order is by total time: the first rows cost the cluster most.", **flt)]
    elif view == "users":
        panels = [await c.panel("Load per user", """SELECT user AS User, count() AS Queries, countIf(exception_code != 0) AS Failed, quantile(0.95)(query_duration_ms) AS "95 % faster than", sum(query_duration_ms) AS "Total time", sum(read_bytes) AS Read,
            sum(written_rows) AS "Rows written", max(memory_usage) AS "Highest memory", max(event_time) AS "Last query" """ + source + """ GROUP BY user ORDER BY "Total time" DESC LIMIT 100""", NUMBERS,
            {"User": lambda r: link("/queries", view="patterns", user=r["User"], **same)}, ttl=LOG, **flt)]
    elif view == "tables":
        panels = [await c.panel("Load per table", """SELECT arrayJoin(tables) AS _table, splitByChar('.', _table)[1] AS Database, substring(_table, length(Database) + 2) AS Table, count() AS Queries, uniqExact(user) AS Users, countIf(query_kind = 'Insert') AS Inserts,
            sum(query_duration_ms) AS "Total time", sum(read_bytes) AS Read, max(event_time) AS "Last query" """ + source + """ AND notEmpty(tables) GROUP BY _table ORDER BY Read DESC LIMIT 200""", NUMBERS, {"Table": table_url}, ttl=LOG,
            note="A query over several tables counts for each of them.", **flt)]
    else:
        panels = [await c.panel(dict(VIEWS)[view] + " queries", """SELECT event_time AS Time, hostname AS Host, user AS User, if(exception_code = 0, 'ok:finished', concat('bad:', errorCodeToName(exception_code))) AS Result, query_duration_ms AS Duration,
            memory_usage AS Memory, read_rows AS "Rows read", read_bytes AS Read, query_id AS _id, substring(replaceRegexpAll(query, '\\\\s+', ' '), 1, 200) AS Query """ + source + " AND " + ORDER[view] + " LIMIT 100", NUMBERS, {"Query": lambda r: link("/query", id=r["_id"])},
            ttl=LOG, empty="No query matches", **flt)]
    return c.render("queries.html", title="Queries", panels=panels, view=view, views=VIEWS, p=p, periods=PERIODS, user=user, text=text, same=same, refresh=10 if view == "running" else LOG)


@router.get("/pattern")
async def pattern(c: Context = Depends(reader)):
    p, number = period(c), c.field("hash")
    if not re.fullmatch(r"\d{1,20}", number):
        raise Invalid("Unknown pattern")
    source = "FROM clusterAllReplicas({cluster:String}, system.query_log) WHERE type != 'QueryStart' AND " + p["sql"] + " AND is_initial_query AND normalized_query_hash = {hash:UInt64}"
    more = {"cluster": c.settings.cluster, "hash": number, "ttl": LOG}
    text, runs, users = await asyncio.gather(
        c.rows("SELECT normalizeQuery(any(query)) AS q " + source + " HAVING count() > 0", **more),
        c.panel("Slowest runs", """SELECT event_time AS Time, hostname AS Host, user AS User, if(exception_code = 0, 'ok:finished', concat('bad:', errorCodeToName(exception_code))) AS Result, query_duration_ms AS Duration, memory_usage AS Memory,
            read_rows AS "Rows read", read_bytes AS Read, query_id AS "Query ID" """ + source + " ORDER BY query_duration_ms DESC LIMIT 50", NUMBERS, {"Query ID": query_url}, **more),
        c.panel("Who runs it", """SELECT user AS User, count() AS Queries, countIf(exception_code != 0) AS Failed, avg(query_duration_ms) AS Average, max(event_time) AS "Last query" """ + source + " GROUP BY user ORDER BY Queries DESC LIMIT 50", NUMBERS, **more))
    return c.render("pattern.html", title="Query pattern", crumbs=[("Queries", link("/queries", view="patterns", **range_link(p)))], sql=text[0]["q"] if text else "", panels=[runs, users])


@router.get("/query")
async def query_detail(c: Context = Depends(reader)):
    crumbs = [("Queries", "/queries")]
    rows = await c.rows("""SELECT event_time, hostname, toString(type) AS type, user, toString(address) AS address, query_duration_ms, memory_usage, read_rows, read_bytes, written_rows, result_rows, query, exception, toString(normalized_query_hash) AS hash,
        current_database, tables, client_name, http_user_agent, log_comment, peak_threads_usage, ProfileEvents, Settings, used_functions, partitions FROM clusterAllReplicas({cluster:String}, system.query_log)
        WHERE event_date >= today() - 14 AND query_id = {id:String} AND type != 'QueryStart' ORDER BY is_initial_query DESC LIMIT 1""", ttl=LOG, cluster=c.settings.cluster, id=c.field("id"))
    if not rows:
        return c.render("message.html", 404, title="Query", crumbs=crumbs, message="This query is not in the log. New queries appear after a few seconds.", back="/queries")
    r = rows[0]
    r["events"] = sorted((r.pop("ProfileEvents") or {}).items())
    r["settings"] = sorted((r.pop("Settings") or {}).items())
    r["partitions"] = len(r["partitions"])
    return c.render("query.html", title="Query", crumbs=crumbs, r=r, id=c.field("id"), size=size, count=count, ms=lambda v: duration(v / 1000))


# ---- storage ----

@router.get("/storage")
async def storage(c: Context = Depends(reader)):
    database, everything, view = c.field("database"), c.field("system") == "1", c.field("view") if c.field("view") in ("unused", "detached") else "tables"
    scope = "NOT is_temporary AND lower(database) != 'information_schema' AND ({system:UInt8} OR database != 'system') AND ({database:String} = '' OR database = {database:String})"
    given = {"cluster": c.settings.cluster, "database": database, "system": int(everything)}
    jobs = [c.each("Disks", """SELECT name AS Disk, type AS Type, multiIf(is_broken, 'bad:broken', free_space < 0.12 * total_space, 'bad:almost full', free_space < 0.25 * total_space, 'warn:filling up', 'ok:enough space') AS State,
                total_space - free_space AS Used, free_space AS Free, keep_free_space AS Reserved, total_space AS Size, if(total_space = 0, 0, 100 * (1 - free_space / total_space)) AS "Used %" FROM system.disks WHERE NOT is_remote""",
                   {"State": "state", "Used": "size", "Free": "size", "Reserved": "size", "Size": "size", "Used %": "percent"}, ttl=30, shared=True), growth(c)]
    if view == "unused":
        jobs.append(c.panel("Tables without a query in 7 days", """SELECT database AS Database, name AS Table, engine AS Engine, total_rows AS Rows, total_bytes AS Size, metadata_modification_time AS "Definition changed" FROM system.tables
            WHERE """ + scope + """ AND total_bytes > 0 AND database || '.' || name NOT IN (SELECT DISTINCT arrayJoin(tables) FROM clusterAllReplicas({cluster:String}, system.query_log) WHERE """ + period_sql(168) + " AND type = 'QueryFinish' AND " + OWN + """)
            ORDER BY total_bytes DESC LIMIT 200""", {"Rows": "count", "Size": "size"}, {"Table": table_url}, ttl=600, empty="Every table was used", note="Tables behind a materialized view also count as used. Check before you drop something.", **given))
    elif view == "detached":
        jobs.append(c.each("Detached parts", """SELECT database AS Database, table AS Table, if(reason = '', 'warn:detached by a person', concat('bad:', reason)) AS Reason, count() AS Parts, sum(bytes_on_disk) AS Size, max(modification_time) AS Latest, any(name) AS Example
            FROM system.detached_parts GROUP BY database, table, reason ORDER BY Size DESC LIMIT 200""", {"Reason": "state", "Size": "size", "Parts": "count"}, {"Table": table_url}, ttl=120, empty="No detached parts. That is good", note="Detached parts are not part of the table but use disk space."))
    else:
        jobs.append(c.panel("Tables" + (" in " + database if database else ""), """SELECT database AS Database, name AS Table, any(engine) AS Engine, sum(total_rows) AS Rows, sum(total_bytes) AS Size, sum(total_bytes_uncompressed) AS Uncompressed,
            round(sum(total_bytes_uncompressed) / nullIf(sum(total_bytes), 0), 1) AS Compression, sum(active_parts) AS Parts, if(any(engine) NOT LIKE '%MergeTree', '', if(any(engine_full) LIKE '% TTL %', 'yes', 'no')) AS TTL
            FROM cluster({cluster:String}, system.tables) WHERE """ + scope + " GROUP BY database, name ORDER BY Size DESC, database, name LIMIT 500", {"Rows": "count", "Size": "size", "Uncompressed": "size", "Parts": "count", "Compression": "number"}, {"Table": table_url,
            "Database": lambda r: link("/storage", database=r["Database"], system=1 if r["Database"] == "system" else "")}, ttl=60, note="Sum over all shards, one replica each. The 500 largest tables.", **given))
    return c.render("storage.html", title="Storage", panels=await asyncio.gather(*jobs), database=database, everything=everything, view=view, refresh=60)


async def growth(c):
    """New parts minus removed parts from part_log. Only table data, so it is a forecast, not a promise."""
    p = await c.each("Growth and forecast", """SELECT g.change AS "Change per day", d.free_space AS Free, if(g.change > 0, toInt64(d.free_space / g.change), NULL) AS _days, g.days AS _span,
        multiIf(g.days < 1, 'needs one day of history', g.change <= 0, 'ok:not growing', _days < 14, concat('bad:full in ', toString(_days), ' days'), _days < 60, concat('warn:full in ', toString(_days), ' days'), _days > 3650, 'ok:more than 10 years', concat('ok:full in ', toString(_days), ' days')) AS Forecast
        FROM (SELECT dateDiff('hour', min(event_time), now()) / 24 AS days, sum(multiIf(event_type IN ('NewPart', 'MergeParts', 'DownloadPart', 'MutatePart'), toInt64(size_in_bytes), event_type = 'RemovePart', -toInt64(size_in_bytes), 0)) / greatest(days, 0.04) AS change
              FROM system.part_log WHERE error = 0 AND """ + period_sql(168) + """) AS g CROSS JOIN (SELECT free_space FROM system.disks WHERE name = 'default') AS d""",
                     {"Forecast": "state", "Change per day": "size", "Free": "size"}, ttl=600, note="From part_log, at most 7 days. A single large load or a DROP distorts it.")
    return p


async def table_info(c, database, table, fresh=False):
    """The facts that decide how a table may be changed."""
    ask = c.fresh if fresh else c.rows
    rows = await ask("""SELECT t.database AS database, t.name AS table, t.engine AS engine, coalesce(formatQueryOrNull(t.create_table_query), t.create_table_query) AS ddl, t.engine_full AS engine_full, t.partition_key AS partition_key,
        t.sorting_key AS sorting_key, d.engine = 'Replicated' AS replicated_db, t.comment AS comment, t.total_rows AS total_rows, t.total_bytes AS total_bytes, t.active_parts AS active_parts, toString(t.metadata_modification_time) AS changed
        FROM system.tables AS t LEFT JOIN system.databases AS d ON d.name = t.database WHERE t.database = {database:String} AND t.name = {table:String}""", database=database, table=table)
    if not rows:
        raise Invalid("The table %s.%s does not exist, or you may not see it" % (database, table))
    return rows[0]


@router.get("/table")
async def table(c: Context = Depends(reader)):
    database, name, view = c.field("database"), c.field("table"), c.field("view") if c.field("view") in ("parts", "definition", "change") else "columns"
    t = await table_info(c, database, name)
    where = {"database": database, "table": name}
    changeable = c.on("tables") and database.lower() not in ("system", "information_schema")
    if view == "change" and not changeable:
        view = "columns"
    mergetree, jobs = t["engine"].endswith("MergeTree"), []
    if view == "columns":
        jobs = [c.panel("Columns", """SELECT name AS Column, type AS Type, trim(concat(if(is_in_primary_key, 'primary key ', ''), if(is_in_partition_key, 'partition key ', ''), if(is_in_sorting_key AND NOT is_in_primary_key, 'sorting key', ''))) AS Role,
                concat(default_kind, if(default_kind = '', '', ' '), default_expression) AS Default, compression_codec AS Codec, data_compressed_bytes AS Compressed, data_uncompressed_bytes AS Uncompressed,
                round(data_uncompressed_bytes / nullIf(data_compressed_bytes, 0), 1) AS Compression, comment AS Comment FROM system.columns WHERE database = {database:String} AND table = {table:String} ORDER BY position LIMIT 2000""",
                        {"Compressed": "size", "Uncompressed": "size", "Type": "code", "Compression": "number"}, ttl=60, **where),
                c.panel("Indexes and projections", """SELECT 'index' AS Kind, name AS Name, type_full AS Type, expr AS Definition, data_compressed_bytes AS Size FROM system.data_skipping_indices WHERE database = {database:String} AND table = {table:String}
                UNION ALL SELECT 'projection', name, toString(type), query, NULL FROM system.projections WHERE database = {database:String} AND table = {table:String}""", {"Size": "size", "Definition": "code"}, ttl=60, empty="None", **where)]
    elif view == "parts":
        act = lambda label, kind: lambda r: button(label, "/tables/partition", partition=r["Partition ID"], action=kind, **where)
        jobs = [c.panel("Partitions", """SELECT partition AS Partition, partition_id AS "Partition ID", count() AS Parts, sum(rows) AS Rows, sum(bytes_on_disk) AS Size, min(modification_time) AS Oldest, max(modification_time) AS Newest
                FROM cluster({cluster:String}, system.parts) WHERE active AND database = {database:String} AND table = {table:String} GROUP BY partition, partition_id ORDER BY partition DESC LIMIT 500""",
                        {"Rows": "count", "Size": "size", "Parts": "count"}, forms=[act("Detach", "detach"), act("Drop", "drop")] if changeable else [], ttl=30, cluster=c.settings.cluster, empty="The table has no parts", **where),
                c.each("Largest parts", """SELECT name AS Part, partition AS Partition, rows AS Rows, bytes_on_disk AS Size, level AS Level, disk_name AS Disk, modification_time AS Modified, if(delete_ttl_info_max = 0, '', toString(delete_ttl_info_max)) AS "TTL ends"
                FROM system.parts WHERE active AND database = {database:String} AND table = {table:String} ORDER BY bytes_on_disk DESC LIMIT 20""", {"Rows": "count", "Size": "size"}, ttl=30, empty="The table has no parts", **where),
                c.each("Detached parts", """SELECT name AS Part, partition_id AS "Partition ID", if(reason = '', 'warn:detached by a person', concat('bad:', reason)) AS Reason, bytes_on_disk AS Size, modification_time AS Modified
                FROM system.detached_parts WHERE database = {database:String} AND table = {table:String} LIMIT 100""", {"Reason": "state", "Size": "size"}, forms=[lambda r: button("Attach", "/tables/partition", partition=r["Partition ID"], action="attach", node=r["Node"], **where) if r["Reason"].startswith("warn:") else None] if changeable else [], ttl=30, empty="None", **where),
                c.each("Unfinished mutations", """SELECT mutation_id AS Mutation, substring(command, 1, 200) AS Command, create_time AS Created, parts_to_do AS "Parts to do", latest_fail_reason AS Error
                FROM system.mutations WHERE NOT is_done AND database = {database:String} AND table = {table:String} LIMIT 50""", ttl=15, empty="None", **where)]
    elif view == "change":
        jobs = [c.panel("", "SELECT name, type FROM system.columns WHERE database = {database:String} AND table = {table:String} ORDER BY position", ttl=60, **where),
                c.panel("", "SELECT 'index' AS kind, name FROM system.data_skipping_indices WHERE database = {database:String} AND table = {table:String} UNION ALL SELECT 'projection', name FROM system.projections WHERE database = {database:String} AND table = {table:String}", ttl=60, **where)]
    panels = await asyncio.gather(*jobs)
    names = [r["name"] for r in panels[0].data] if view == "change" else []
    dates = [r["name"] for r in panels[0].data if r["type"].startswith("Date")] if view == "change" else []
    ttl = t["engine_full"].partition(" TTL ")[2].partition(" SETTINGS ")[0]
    return c.render("table.html", title="%s.%s" % (database, name), crumbs=[("Storage", "/storage"), (database, link("/storage", database=database))], t=t, ttl=ttl, view=view, dates=dates, columns=names, parts=panels[1].data if view == "change" else [],
                    changeable=changeable, panels=panels if view not in ("change", "definition") else [], mergetree=mergetree, size=size, count=count)


@router.get("/merges")
async def merges(c: Context = Depends(reader)):
    kill = [lambda r: button("Cancel", "/operations/kill-mutation", database=r["Database"], table=r["Table"], mutation=r["Mutation"], node=r["Node"])] if c.on("operations") else []
    panels = await asyncio.gather(
        c.each("Running merges and mutations", """SELECT database AS Database, table AS Table, if(is_mutation, 'mutation', lower(merge_type)) AS Type, elapsed AS Elapsed, 100 * progress AS Progress, if(progress > 0.01, elapsed / progress - elapsed, NULL) AS "Time left",
            num_parts AS Parts, total_size_bytes_compressed AS Size, memory_usage AS Memory FROM system.merges ORDER BY elapsed DESC LIMIT 100""",
               {"Elapsed": "duration", "Time left": "duration", "Progress": "percent", "Size": "size", "Memory": "size"}, {"Table": table_url}, ttl=8, empty="No merge is running. That is normal when nothing is inserted"),
        c.each("Unfinished mutations", """SELECT database AS Database, table AS Table, mutation_id AS Mutation, if(latest_fail_reason = '', 'warn:running', concat('bad:failing, ', latest_fail_error_code_name)) AS State, create_time AS Created, parts_to_do AS "Parts to do",
            substring(command, 1, 200) AS Command, substring(latest_fail_reason, 1, 300) AS Error FROM system.mutations WHERE NOT is_done ORDER BY create_time LIMIT 100""",
               {"State": "state", "Command": "code"}, {"Table": table_url}, forms=kill, ttl=15, empty="No mutation is waiting"),
        c.each("Tables with the most parts in one partition", """SELECT database AS Database, table AS Table, partition AS Partition, count() AS Parts, (SELECT toUInt64(value) FROM system.merge_tree_settings WHERE name = 'parts_to_delay_insert') AS "Slower from",
            (SELECT toUInt64(value) FROM system.merge_tree_settings WHERE name = 'parts_to_throw_insert') AS "Refused from", multiIf(Parts >= "Slower from", 'bad:INSERTs are slowed', Parts >= 0.4 * "Slower from", 'warn:INSERTs too small or merges too slow', 'ok:normal') AS State,
            sum(bytes_on_disk) AS Size FROM system.parts WHERE active GROUP BY database, table, partition ORDER BY Parts DESC LIMIT 10""", {"State": "state", "Size": "size", "Slower from": "count", "Refused from": "count", "Parts": "count"}, {"Table": table_url}, ttl=60),
        c.each("Moves between disks", "SELECT database AS Database, table AS Table, part_name AS Part, target_disk_name AS \"To disk\", part_size AS Size, elapsed AS Elapsed FROM system.moves LIMIT 50", {"Size": "size", "Elapsed": "duration"}, ttl=15, empty="None"),
        c.each("Waiting asynchronous INSERTs", """SELECT database AS Database, table AS Table, count() AS Batches, sum(total_bytes) AS Size, min(first_update) AS Oldest, sum(length(`entries.query_id`)) AS Inserts FROM system.asynchronous_inserts GROUP BY database, table LIMIT 50""",
               {"Size": "size"}, {"Table": table_url}, ttl=8, empty="Nothing waits in memory"))
    return c.render("panels.html", title="Merges and mutations", panels=panels, refresh=15)


# ---- replication and Keeper ----

@router.get("/replication")
async def replication(c: Context = Depends(reader)):
    repair = [lambda r: button("Restart", "/operations/replica", node=r["Node"], database=r["Database"], table=r["Table"], action="restart") if r["State"] != "ok:in sync" else None] if c.on("operations") else []
    panels = await asyncio.gather(
        c.each("Replicated tables", """SELECT database AS Database, table AS Table, multiIf(is_readonly, 'bad:read-only', absolute_delay > 60, 'warn:behind', active_replicas < total_replicas, 'warn:replica missing', 'ok:in sync') AS State,
            concat(toString(active_replicas), ' of ', toString(total_replicas)) AS Replicas, absolute_delay AS Delay, queue_size AS Queue, lost_part_count AS "Lost parts", coalesce(nullIf(zookeeper_exception, ''), last_queue_update_exception) AS Error
            FROM system.replicas ORDER BY is_readonly DESC, absolute_delay DESC, queue_size DESC, database, table LIMIT 300""",
               {"State": "state", "Delay": "duration", "Queue": "count", "Lost parts": "count"}, {"Table": table_url}, forms=repair, ttl=20, empty="No replicated tables are visible for you"),
        c.each("Waiting replication tasks", """SELECT database AS Database, table AS Table, type AS Type, create_time AS Created, num_tries AS Tries, new_part_name AS Part, substring(coalesce(nullIf(last_exception, ''), postpone_reason), 1, 300) AS Reason
            FROM system.replication_queue ORDER BY last_exception = '', create_time LIMIT 100""", links={"Table": table_url}, ttl=15, empty="The queue is empty"),
        c.each("Running fetches", """SELECT database AS Database, table AS Table, result_part_name AS Part, source_replica_hostname AS "From", elapsed AS Elapsed, 100 * progress AS Progress, total_size_bytes_compressed AS Size FROM system.replicated_fetches LIMIT 100""",
               {"Elapsed": "duration", "Progress": "percent", "Size": "size"}, ttl=8, empty="No replica is copying parts"),
        c.each("Replicated databases", """SELECT database AS Database, shard_name AS Shard, replica_name AS Replica, if(is_readonly, 'bad:read-only', if(max_log_ptr - log_ptr > 10, 'warn:behind', 'ok:in sync')) AS State, max_log_ptr - log_ptr AS "Definitions behind"
            FROM system.database_replicas ORDER BY database""", {"State": "state"}, ttl=20))
    return c.render("panels.html", title="Replication", panels=panels, refresh=20)


@router.get("/keeper")
async def keeper(c: Context = Depends(reader)):
    panels = await asyncio.gather(
        c.panel("Keeper servers", """SELECT concat(host, ':', toString(port)) AS Keeper, if(is_connected, concat('ok:', coalesce(server_state, 'connected')), 'bad:down') AS State, version AS Version, avg_latency AS "Average latency (ms)", max_latency AS "Highest latency (ms)",
            outstanding_requests AS "Waiting requests", znode_count AS Entries, watch_count AS Watches, ephemerals_count AS "Session entries", approximate_data_size AS Data, followers AS Followers, synced_followers AS "Synced followers",
            last_log_idx - last_committed_idx AS "Not committed" FROM system.zookeeper_info ORDER BY host""", {"State": "state", "Data": "size", "Entries": "count", "Watches": "count", "Average latency (ms)": "number", "Highest latency (ms)": "number", "Waiting requests": "number"},
                ttl=20, shared=True, note="A majority must be up, otherwise all replicated tables are read-only. A latency above 100 ms usually means a slow disk."),
        c.each("Connection of each node", """SELECT concat(host, ':', toString(port)) AS Keeper, if(is_expired, 'bad:session expired', 'ok:connected') AS State, connected_time AS Since, session_uptime_elapsed_seconds AS Age FROM system.zookeeper_connection""",
               {"State": "state", "Age": "duration"}, ttl=20, shared=True, empty="This node has no Keeper connection"),
        c.panel("Unfinished ON CLUSTER statements", """SELECT query_create_time AS Created, host AS Host, status AS Status, substring(query, 1, 200) AS Query, exception_text AS Error
            FROM system.distributed_ddl_queue WHERE (status != 'Finished' OR exception_code != 0) AND query_create_time > now() - INTERVAL 7 DAY ORDER BY query_create_time DESC LIMIT 100""", {"Query": "code"}, ttl=30, empty="Nothing is waiting and nothing failed"))
    return c.render("panels.html", title="Keeper", panels=panels, refresh=20)


# ---- views, dictionaries, backups ----

@router.get("/objects")
async def objects(c: Context = Depends(reader)):
    reload = [lambda r: button("Reload", "/operations/system", command="reload_dictionary", database=r["Database"], name=r["Table"], node=r["Node"])] if c.on("operations") else []
    refresh = [lambda r: button("Refresh now", "/operations/system", command="refresh_view", database=r["Database"], name=r["Table"], node=r["Node"])] if c.on("operations") else []
    panels = await asyncio.gather(
        c.panel("Materialized views", """SELECT database AS Database, name AS Table, extract(create_table_query, ' TO ([^ (]+)') AS "Writes to", arrayStringConcat(arrayMap((d, t) -> concat(d, '.', t), loading_dependencies_database, loading_dependencies_table), ', ') AS "Depends on", metadata_modification_time AS Changed
            FROM system.tables WHERE engine = 'MaterializedView' ORDER BY database, name LIMIT 300""", links={"Table": table_url}, ttl=60, empty="No materialized views", note="Errors in a view stop the INSERT into its source table. They are on the page Errors."),
        c.each("Refreshable views", """SELECT database AS Database, view AS Table, if(exception = '', 'ok:', 'bad:') || lower(status) AS State, last_success_time AS "Last success", last_success_duration_ms AS Took, next_refresh_time AS Next, retry AS Retries, substring(exception, 1, 300) AS Error
            FROM system.view_refreshes ORDER BY exception = '', next_refresh_time LIMIT 200""", {"State": "state", "Took": "ms"}, {"Table": table_url}, forms=refresh, ttl=20, empty="No refreshable views"),
        c.each("Dictionaries", """SELECT database AS Database, name AS Table, multiIf(status IN ('FAILED', 'FAILED_AND_RELOADING'), 'bad:', status = 'LOADED', 'ok:', 'warn:') || replaceAll(lower(toString(status)), '_', ' ') AS State, element_count AS Entries, bytes_allocated AS Memory,
            100 * found_rate AS "Found", last_successful_update_time AS "Last update", substring(last_exception, 1, 300) AS Error FROM system.dictionaries ORDER BY last_exception = '', name LIMIT 200""",
               {"State": "state", "Entries": "count", "Memory": "size", "Found": "percent"}, forms=reload, ttl=30, empty="No dictionaries", note="Not loaded is normal until the first use."))
    return c.render("panels.html", title="Views and dictionaries", panels=panels, refresh=30)


async def restorable(c, ttl=60):
    """Data backups that finished, newest first, with the base they need. Only the node that ran a backup has it in its log."""
    p = await c.each("", "SELECT event_time AS time, " + BACKUP_NAME.format("name") + " AS backup, " + BACKUP_NAME.format("base_backup_name") + " AS base, base_backup_name != '' AS has_base FROM system.backup_log"
                     " WHERE event_date > today() - 90 AND status = 'BACKUP_CREATED' AND backup != '' AND position(name, {own:String}) > 0 ORDER BY time DESC LIMIT 200", order="time", ttl=ttl, own=c.settings.backup_collection)
    return list({b["backup"]: b for b in p.data}.values()), p.errors


@router.get("/backups")
async def backups(c: Context = Depends(reader)):
    kinds = {"State": "state", "Took": "duration", "Size": "size", "Files": "count"}
    own = """replaceRegexpOne(name, '^S3\\\\([^,]+, \\'(.*)\\'\\\\)$', '\\\\1') AS Backup, """ + BACKUP_NAME.format("base_backup_name") + ' AS "Needs", '
    stop = [lambda r: button("Cancel", "/backups/cancel", node=r["Node"], id=r["_id"]) if r["State"].startswith("warn:") else None] if c.on("backups") else []
    running, log, (choices, problems) = await asyncio.gather(
        c.each("Running and recent, from memory", "SELECT start_time AS Started, " + BACKUP_STATE + " AS State, " + own + "dateDiff('second', start_time, if(end_time < start_time, now64(), end_time)) AS Took, total_size AS Size, " + SHORT_ERROR.format("error") +
               " AS Error, id AS _id FROM system.backups ORDER BY start_time DESC LIMIT 20", kinds, forms=stop, ttl=5, empty="Nothing since the last restart"),
        c.each("History", "SELECT event_time AS Time, " + BACKUP_STATE + " AS State, " + own + "dateDiff('second', start_time, end_time) AS Took, num_files AS Files, total_size AS Size, " + SHORT_ERROR.format("error") +
               " AS Error FROM system.backup_log WHERE event_date > today() - 90 AND status NOT IN ('CREATING_BACKUP', 'RESTORING') ORDER BY event_time_microseconds DESC LIMIT 100", kinds, order="Time", ttl=30,
               empty="No backup in the log", note="The names full-, incr- and access- come from scripts/backup.sh, manual- from this console. An incremental backup needs the full backup in the column Needs."),
        restorable(c))
    last = choices[0] if choices else None
    return c.render("backups.html", title="Backups", panels=[running, log], choices=choices, last=last, problems=problems, refresh=15)


# ---- users ----

def principal(kind):
    return lambda r: link("/" + kind, name=r[kind.capitalize()])


HOSTS = "arrayConcat(host_ip, host_names, host_names_regexp, host_names_like)"


@router.get("/users")
async def users(c: Context = Depends(reader)):
    edit, view = c.on("users"), c.field("view") if c.field("view") in ("grants", "limits", "activity", "add") else "users"
    drop = lambda kind, column, **more: [lambda r: button("Drop", "/users/drop", kind=kind, name=r[column], **{k: r[v] for k, v in more.items()}) if r["Stored in"] != "users_xml" else None] if edit else []
    jobs = []
    if view == "users":
        jobs = [c.panel("Users", """SELECT name AS User, if(storage = 'users_xml', 'XML file', 'SQL') AS "Defined by", arrayStringConcat(arrayMap(x -> toString(x), auth_type), ', ') AS "Log in with",
                if(has(host_ip, '::/0'), 'warn:any address', arrayStringConcat(""" + HOSTS + """, ', ')) AS "Allowed from", if(default_roles_all, 'all granted', arrayStringConcat(default_roles_list, ', ')) AS "Default roles",
                if(empty(arrayFilter(x -> toUnixTimestamp64Milli(x) > 0, valid_until)), '', if(arrayMax(valid_until) < now(), 'bad:expired', concat('ok:', toString(toDate(arrayMax(valid_until)))))) AS "Valid until" FROM system.users ORDER BY name""",
                        {"Allowed from": "state", "Valid until": "state"}, {"User": principal("user")}, ttl=20),
                c.panel("Roles", """SELECT r.name AS Role, if(r.storage = 'users_xml', 'XML file', 'SQL') AS "Defined by", arraySort(groupArrayIf(coalesce(g.user_name, g.role_name, ''), g.granted_role_name != '')) AS "Granted to"
                FROM system.roles AS r LEFT JOIN system.role_grants AS g ON g.granted_role_name = r.name GROUP BY ALL ORDER BY Role""", links={"Role": principal("role")}, ttl=20, empty="No roles yet. docs/USERS.md has a starting set")]
    elif view == "grants":
        jobs = [c.panel("Powerful rights", """SELECT coalesce(user_name, role_name) AS Name, if(user_name IS NULL, 'role', 'user') AS Kind, arrayStringConcat(arraySort(groupArray(toString(access_type))), ', ') AS Rights, max(grant_option) AS _option, if(_option, 'yes', 'no') AS "May pass them on"
                FROM system.grants WHERE database IS NULL AND NOT is_partial_revoke AND (access_type IN ('ALL', 'ACCESS MANAGEMENT', 'CREATE USER', 'ALTER USER', 'DROP USER', 'ROLE ADMIN', 'SYSTEM', 'DROP', 'ALTER', 'TRUNCATE', 'INSERT', 'SELECT', 'BACKUP', 'NAMED COLLECTION ADMIN', 'SOURCES', 'IMPERSONATE')
                OR grant_option) GROUP BY user_name, role_name ORDER BY Kind DESC, Name""", links={"Name": lambda r: link("/" + r["Kind"], name=r["Name"])}, ttl=60, empty="Nobody has rights on everything", note="Rights on all databases. Review this list every few months."),
                c.panel("All direct rights", """SELECT coalesce(user_name, role_name) AS Name, if(user_name IS NULL, 'role', 'user') AS Kind, concat(coalesce(database, '*'), '.', coalesce(table, '*'), if(is_wildcard, '*', '')) AS On,
                arrayStringConcat(arraySort(groupUniqArray(concat(if(is_partial_revoke, 'NOT ', ''), toString(access_type), if(column IS NULL, '', concat('(', column, ')'))))), ', ') AS Rights FROM system.grants GROUP BY user_name, role_name, database, table, is_wildcard
                ORDER BY Kind DESC, Name, On LIMIT 1000""", links={"Name": lambda r: link("/" + r["Kind"], name=r["Name"])}, ttl=60)]
    elif view == "limits":
        jobs = [c.panel("Settings profiles", """SELECT p.name AS Profile, p.storage AS "Stored in", if(p.apply_to_all, 'everybody', arrayStringConcat(p.apply_to_list, ', ')) AS "Applies to", arraySort(groupArrayIf(concat(e.setting_name, ' = ', coalesce(e.value, ''),
                if(e.min IS NULL, '', concat(' MIN ', e.min)), if(e.max IS NULL, '', concat(' MAX ', e.max)), if(e.writability IS NULL, '', concat(' ', toString(e.writability)))), e.setting_name != '')) AS Settings
                FROM system.settings_profiles AS p LEFT JOIN system.settings_profile_elements AS e ON e.profile_name = p.name GROUP BY ALL ORDER BY Profile""", {"Settings": "code"}, forms=drop("settings profile", "Profile"), ttl=20),
                c.panel("Quotas", """SELECT q.name AS Quota, q.storage AS "Stored in", l.duration AS Interval, l.max_queries AS Queries, l.max_errors AS Errors, l.max_read_bytes AS Read, l.max_execution_time AS "Execution time",
                if(q.apply_to_all, 'everybody', arrayStringConcat(q.apply_to_list, ', ')) AS "Applies to" FROM system.quotas AS q LEFT JOIN system.quota_limits AS l ON l.quota_name = q.name ORDER BY q.name SETTINGS join_use_nulls = 1""" if c.session.login.readonly != 1 else "SELECT name AS Quota, storage AS \"Stored in\" FROM system.quotas",
                        {"Interval": "duration", "Read": "size", "Queries": "count", "Errors": "count", "Execution time": "duration"}, forms=drop("quota", "Quota"), ttl=20),
                c.panel("Row policies", """SELECT short_name AS Policy, database AS Database, table AS Table, storage AS "Stored in", select_filter AS Condition, if(is_restrictive, 'restrictive', 'permissive') AS Type,
                if(apply_to_all, if(empty(apply_to_except), 'everybody', concat('everybody except ', arrayStringConcat(apply_to_except, ', '))), arrayStringConcat(apply_to_list, ', ')) AS "Applies to"
                FROM system.row_policies ORDER BY database, table, short_name""", {"Condition": "code"}, {"Table": table_url}, forms=drop("row policy", "Policy", database="Database", table="Table"), ttl=20)]
    elif view == "activity":
        jobs = [c.each("Active now", """SELECT user AS User, count() AS Queries, sum(memory_usage) AS Memory, max(elapsed) AS "Longest query", arrayStringConcat(arraySort(groupUniqArray(replaceOne(toString(address), '::ffff:', ''))), ', ') AS "From" FROM system.processes
                WHERE is_initial_query AND NOT is_internal AND query_id NOT LIKE 'console-panel-%' GROUP BY user ORDER BY Memory DESC""", {"Memory": "size", "Longest query": "duration"}, {"User": principal("user")}, ttl=5, empty="Nobody runs a query"),
                c.each("Quota usage", """SELECT quota_name AS Quota, quota_key AS Key, end_time AS "Interval ends", queries AS Queries, max_queries AS "Of", errors AS Errors, read_bytes AS Read, execution_time AS "Execution time"
                FROM system.quotas_usage WHERE queries > 0 ORDER BY queries DESC LIMIT 100""", {"Queries": "count", "Of": "count", "Errors": "count", "Read": "size", "Execution time": "duration"}, ttl=15, note="Counted per node."),
                c.panel("Last use in 7 days", """SELECT u.name AS User, max(l.latest) AS _t, if(_t = toDateTime(0), 'warn:not used', toString(_t)) AS "Last query", sum(l.n) AS Queries, arrayStringConcat(arraySort(arrayDistinct(arrayFlatten(groupArray(l.addresses)))), ', ') AS "From"
                FROM system.users AS u LEFT JOIN (SELECT user, max(event_time) AS latest, count() AS n, groupUniqArray(10)(replaceOne(toString(address), '::ffff:', '')) AS addresses FROM clusterAllReplicas({cluster:String}, system.query_log)
                WHERE """ + period_sql(168) + """ AND type != 'QueryStart' AND is_initial_query AND query_id NOT LIKE 'console-panel-%' GROUP BY user) AS l ON l.user = u.name GROUP BY u.name ORDER BY _t DESC""", {"Last query": "state", "Queries": "count"}, {"User": principal("user")}, ttl=300, cluster=c.settings.cluster,
                note="ClickHouse has no list of open logins here, because session_log is off. Every query counts, also a health check.")]
    elif edit:
        jobs = [c.panel("", "SELECT name FROM system.roles ORDER BY name", ttl=10), c.panel("", "SELECT name FROM system.settings_profiles ORDER BY name", ttl=10)]
    panels = await asyncio.gather(*jobs)
    adding = view == "add" and edit
    return c.render("users.html", title="Users and roles", panels=[] if view == "add" else panels, view=view, edit=edit, roles=[r["name"] for r in panels[0].data] if adding else [], profiles=[r["name"] for r in panels[1].data] if adding else [],
                    refresh=15 if view == "activity" else 0)


async def rights(c, kind, name, editable):
    revoke = [lambda r: None if r["_partial"] or r["_special"] else button("Revoke", "/users/revoke-row", name=name, kind=kind, access=r["Privilege"], database=r["_database"] or "", table=r["_table"] or "", column=r["Column"] or "")]
    member = [lambda r: button("Revoke", "/users/revoke-role", name=name, kind=kind, role=r["Role"])]
    column = "user_name" if kind == "user" else "role_name"
    return await asyncio.gather(
        c.panel("Roles of this " + kind, "SELECT granted_role_name AS Role, if(granted_role_is_default, 'yes', 'no') AS \"Active at login\", if(with_admin_option, 'yes', 'no') AS \"May pass it on\" FROM system.role_grants WHERE " + column +
                " = {name:String} ORDER BY 1", links={"Role": principal("role")}, forms=member if editable else [], name=name, empty="No roles"),
        c.panel("Direct privileges", "SELECT toString(access_type) AS Privilege, concat(coalesce(database, '*'), '.', coalesce(table, '*'), if(is_wildcard, '*', '')) AS On, column AS Column, access_object AS Object,"
                " if(is_partial_revoke, 'taken away', 'granted') AS State, database AS _database, table AS _table, is_partial_revoke AS _partial, is_wildcard OR access_object != '' AS _special FROM system.grants WHERE " + column +
                " = {name:String} ORDER BY database, table, access_type", forms=revoke if editable else [], name=name, empty="None. Rights should come from roles"))


async def principal_info(c, kind, name, fresh=False):
    fields = "*" if kind == "role" else "name, storage, host_ip, " + HOSTS + " AS hosts, default_roles_all, default_roles_list, arrayMap(x -> toString(x), auth_type) AS auth, arrayMap(x -> if(toUnixTimestamp64Milli(x) > 0, toString(toDate(x)), ''), valid_until) AS until"
    rows = await (c.fresh if fresh else c.rows)("SELECT %s FROM system.%ss WHERE name = {name:String}" % (fields, kind), name=name)
    if not rows:
        raise Invalid("The %s %s does not exist, or you may not see it" % (kind, name))
    return rows[0]


@router.get("/user")
async def user(c: Context = Depends(reader)):
    name = c.field("name")
    u = await principal_info(c, "user", name)
    editable = c.on("users") and u["storage"] != "users_xml"
    panels, effective = await asyncio.gather(rights(c, "user", name, editable), c.panel("Everything this user may do", "SHOW GRANTS FOR %s FINAL" % ident(name)))
    effective.columns = [("Statement", "code")] if effective.columns else []
    return c.render("user.html", title="User " + name, crumbs=[("Users", "/users")], u=u, editable=editable, panels=[*panels, effective])


@router.get("/role")
async def role(c: Context = Depends(reader)):
    name = c.field("name")
    r = await principal_info(c, "role", name)
    editable = c.on("users") and r["storage"] != "users_xml"
    panels, members, profile = await asyncio.gather(
        rights(c, "role", name, editable),
        c.panel("Who has this role", "SELECT if(user_name IS NULL, 'role', 'user') AS Kind, coalesce(user_name, role_name) AS Name FROM system.role_grants WHERE granted_role_name = {name:String} ORDER BY 1, 2",
                links={"Name": lambda r: link("/" + r["Kind"], name=r["Name"])}, name=name, empty="Nobody"),
        c.panel("Settings of this role", "SELECT coalesce(inherit_profile, setting_name) AS Name, if(inherit_profile IS NULL, 'setting', 'profile') AS Kind, value AS Value, min AS Lowest, max AS Highest FROM system.settings_profile_elements WHERE role_name = {name:String} ORDER BY index", name=name, empty="None"))
    return c.render("role.html", title="Role " + name, crumbs=[("Users", "/users")], r=r, editable=editable, panels=[*panels, members, profile], privileges=PRIVILEGES)


# ---- errors, server, features ----

@router.get("/errors")
async def errors(c: Context = Depends(reader)):
    panels = await asyncio.gather(
        c.panel("Failed queries in the last 24 hours, by reason", """SELECT errorCodeToName(exception_code) AS Error, count() AS Queries, uniqExact(user) AS Users, max(event_time) AS Latest, substring(argMax(exception, event_time), 1, 300) AS Example,
            argMax(query_id, event_time) AS "Query ID" FROM clusterAllReplicas({cluster:String}, system.query_log) WHERE exception_code != 0 AND type != 'QueryStart' AND """ + period_sql(24) + " AND is_initial_query AND " + OWN + """
            GROUP BY exception_code ORDER BY Queries DESC LIMIT 50""", {"Queries": "count"}, {"Query ID": query_url}, ttl=LOG, cluster=c.settings.cluster, empty="No query failed"),
        c.each("Server warnings", "SELECT message AS Warning FROM system.warnings LIMIT 100", ttl=60, empty="No warnings"),
        c.each("Crashes", "SELECT event_time AS Time, signal AS Signal, version AS Version, query_id AS \"Query ID\", arrayStringConcat(arraySlice(trace_full, 1, 3), ' / ') AS Trace FROM system.crash_log ORDER BY event_time DESC LIMIT 20", {"Trace": "code"}, {"Query ID": query_url}, ttl=60,
               empty="No crash is recorded", note="The complete trace is in the server log. Update ClickHouse and report it with the query."),
        c.each("Error counters since the last restart", """SELECT name AS Error, value AS Count, if(remote, 'other node', 'this node') AS Origin, last_error_time AS Latest, query_id AS "Query ID", substring(last_error_message, 1, 300) AS Message
            FROM system.errors WHERE last_error_time > now() - INTERVAL 7 DAY ORDER BY last_error_time DESC LIMIT 40""", {"Count": "count"}, {"Query ID": query_url}, ttl=30, note="Many of these are harmless and were handled by the server. Look for high counts and new names."))
    return c.render("panels.html", title="Errors", panels=panels, refresh=60)


async def compare(c, title, sql, note="", kinds=None):
    """One row per name, one column per node, and whether the nodes agree. The query returns name, value and any other columns."""
    p, rows, reached, other = Panel(title, note=note, empty="Nothing differs from the default"), {}, [], []
    for n, a in (await c.every(sql, 60)).items():
        if isinstance(a, ClickHouseError):
            p.errors.append("%s: %s" % (n, explain(a)))
            continue
        reached.append(n)
        other = [x for x in a.columns if x not in ("Name", "value")]
        for r in a.dicts():
            row = rows.setdefault(r["Name"], {"Name": r["Name"], "_v": {}, **{o: r[o] for o in other}})
            row["_v"][n] = r["value"]
    out = []
    for r in sorted(rows.values(), key=lambda r: r["Name"]):
        values = [r["_v"].get(n, "not set") for n in reached]
        same = len(set(values)) == 1
        out.append({"Name": r["Name"], "Nodes": "ok:same" if same else "warn:different", "Value": values[0] if same else "; ".join("%s: %s" % x for x in zip(reached, values)), **{o: r[o] for o in other}})
    out.sort(key=lambda r: r["Nodes"] == "ok:same")
    return p.fill(["Name", "Nodes", "Value", *other], out, {"Nodes": "state", **(kinds or {})})


@router.get("/server")
async def server(c: Context = Depends(reader)):
    view = c.field("view") if c.field("view") in ("server", "tables", "session") else "cluster"
    if view == "server":
        jobs = [c.each("Obsolete settings that are still set", """SELECT 'server' AS Kind, name AS Name, value AS Value FROM system.server_settings WHERE is_obsolete AND changed UNION ALL SELECT 'MergeTree', name, value FROM system.merge_tree_settings WHERE is_obsolete AND changed
                    UNION ALL SELECT 'your user', name, value FROM system.settings WHERE is_obsolete AND changed""", ttl=60, empty="None. The configuration is clean", note="They have no effect and can stop the server after an upgrade. Remove them from the XML files."),
                compare(c, "Server settings that differ from the default", "SELECT name AS Name, value, default AS Default, if(changeable_without_restart = 'Yes', 'no', 'yes') AS \"Needs a restart\", description AS Description FROM system.server_settings WHERE changed ORDER BY name LIMIT 500",
                        "Change them in clickhouse/config.d and deploy node by node. docs/CONFIG_REFERENCE.md explains them.")]
    elif view == "tables":
        jobs = [compare(c, "MergeTree settings that differ from the default", "SELECT name AS Name, value, description AS Description FROM system.replicated_merge_tree_settings WHERE changed ORDER BY name LIMIT 500", "Defaults for all tables. A table can have its own values, see its definition.")]
    elif view == "session":
        jobs = [compare(c, "Settings of your own user that differ from the default", "SELECT name AS Name, value, default AS Default, description AS Description FROM system.settings WHERE changed AND name NOT IN "
                        "('max_threads', 'priority', 'log_comment', 'max_execution_time', 'max_result_rows', 'max_result_bytes', 'result_overflow_mode', 'skip_unavailable_shards', 'cancel_http_readonly_queries_on_client_close') ORDER BY name LIMIT 500",
                        "They come from profiles. The limits that the console sends with its own queries are left out; max_memory_usage shows the limit of the console.")]
    else:
        jobs = [c.each("Versions", "SELECT version() AS Version, uptime() AS Up, hostName() AS Host, timezone() AS \"Time zone\", toString(now()) AS \"Clock\" ", {"Up": "duration"}, ttl=30, shared=True, note="Different versions are normal only during an upgrade. The clocks must agree within a second or two."),
                c.panel("Cluster definition", "SELECT cluster AS Cluster, shard_num AS Shard, replica_num AS Replica, host_name AS Host, port AS Port, if(errors_count > 0, concat('warn:', toString(errors_count), ' connection errors'), 'ok:no errors') AS State FROM system.clusters WHERE cluster NOT IN (SELECT name FROM system.databases) ORDER BY cluster, shard_num, replica_num LIMIT 300", {"State": "state"}, ttl=30),
                compare(c, "Macros", "SELECT macro AS Name, substitution AS value FROM system.macros", "replica must be different on every node of a shard, everything else equal within the shard."),
                c.each("Storage policies", "SELECT policy_name AS Policy, volume_name AS Volume, disks AS Disks, move_factor AS \"Move factor\" FROM system.storage_policies", ttl=300),
                c.each("Named collections", "SELECT name AS Name FROM system.named_collections", ttl=300, empty="None", note="Only the names. They hold passwords for other systems.")]
    return c.render("server.html", title="Server", panels=await asyncio.gather(*jobs), view=view)


@router.get("/flags")
async def flags(c: Context = Depends(reader)):
    cache = c.ch.cache
    return c.render("flags.html", title="Features", flags=FLAGS, settings=c.settings, load=[("Logged in", str(len(c.request.app.state.sessions.all))), ("Cached answers", "%d, %s" % (len(cache.items), size(cache.size))),
                    ("Answers from the cache", "%s of %s" % (count(cache.hits), count(cache.hits + cache.misses))), ("Monitor account", "in use" if c.ch.monitor_ready and c.ch.monitor_ready[1] else "configured, not usable" if c.ch.monitor_ready else "configured" if c.ch.monitor else "not configured")])


# ---- search and suggestions ----

SETTINGS_LIST = "SELECT name FROM system.settings ORDER BY name"
SIMPLE = {"databases": ("SELECT name FROM system.databases ORDER BY name", 60), "users": ("SELECT name FROM system.users ORDER BY name", 60), "roles": ("SELECT name FROM system.roles ORDER BY name", 30),
          "profiles": ("SELECT name FROM system.settings_profiles ORDER BY name", 30), "settings": (SETTINGS_LIST, 3600), "query_users": ("SELECT name FROM system.users ORDER BY name", 60)}
MOST = 5000


async def table_names(c, database="", q=""):
    """One cached list for all key strokes. Only with very many tables the search goes to ClickHouse."""
    rows = await c.rows("SELECT database, name, engine FROM system.tables WHERE NOT is_temporary AND lower(database) != 'information_schema' ORDER BY database = 'system', database, name LIMIT %d" % MOST, ttl=60)
    if len(rows) == MOST and (database or q):
        rows = await c.rows("SELECT database, name, engine FROM system.tables WHERE NOT is_temporary AND ({d:String} = '' OR database = {d:String}) AND positionCaseInsensitive(concat(database, '.', name), {q:String}) > 0 ORDER BY database, name LIMIT 200", ttl=60, d=database, q=q[:100])
    return [r for r in rows if (not database or r["database"] == database) and q.lower() in (r["database"] + "." + r["name"]).lower()]


def ranked(names, q, most=50):
    q = q.lower()
    return sorted((n for n in names if q in n["value"].lower()), key=lambda n: (not n["value"].lower().startswith(q), len(n["value"]) if q else 0))[:most]


async def suggestions(c, kind):
    q, database, table = c.field("q")[:100], c.field("database"), c.field("table")
    if kind in SIMPLE:
        sql, ttl = SIMPLE[kind]
        return ranked([{"value": r["name"]} for r in await c.rows(sql, ttl=ttl)], q)
    if kind == "tables":
        return ranked([{"value": r["name"], "note": r["engine"] if database else r["database"], "database": r["database"]} for r in await table_names(c, database, q)], q)
    if kind == "columns" and table:
        return ranked([{"value": r["name"], "note": r["type"]} for r in await c.rows("SELECT name, type FROM system.columns WHERE database = {d:String} AND table = {t:String} ORDER BY position LIMIT 2000", ttl=60, d=database, t=table)], q)
    if kind == "partitions" and table:
        return ranked([{"value": r["partition_id"], "note": "%s, %s rows" % (r["partition"], count(r["n"]))} for r in await c.rows("""SELECT partition_id, any(partition) AS partition, sum(rows) AS n FROM system.parts WHERE active AND database = {d:String} AND table = {t:String}
            GROUP BY partition_id ORDER BY partition_id DESC LIMIT 1000""", ttl=30, d=database, t=table)], q)
    if kind == "privileges":
        return ranked([{"value": p} for p in PRIVILEGES], q)
    if kind == "nodes":
        return ranked([{"value": n} for n in c.settings.nodes], q)
    return []


@router.get("/suggest")
async def suggest(c: Context = Depends(reader)):
    """Lists for the input fields. The browser asks after a pause and gets at most 50 entries."""
    try:
        return found(await suggestions(c, c.field("kind")))
    except ClickHouseError as e:
        return Response(json.dumps({"items": [], "error": explain(e)[:200]}), media_type="application/json")


def found(items):
    return Response(json.dumps({"items": items}, separators=(",", ":")), media_type="application/json")


@router.get("/suggest/sql")
async def suggest_sql(c: Context = Depends(reader)):
    """Keywords and functions for the SQL page. Loaded once per page view, kept for an hour."""
    c.need("sql_read", "sql_write")
    words, functions = await asyncio.gather(c.rows("SELECT keyword AS k FROM system.keywords WHERE NOT match(keyword, '^_|[^A-Z ]') ORDER BY k", ttl=3600), c.rows("SELECT name AS k FROM system.functions WHERE NOT match(name, '^_') ORDER BY k", ttl=3600))
    return Response(json.dumps({"keywords": [w["k"] for w in words], "functions": [f["k"] for f in functions]}, separators=(",", ":")), media_type="application/json")


async def search_all(c, q, most):
    q = q.strip()[:100]
    out = [{"group": "Pages", "text": title, "url": url} for _, items in MENU for url, title, keys in items if (not keys or any(c.on(k) for k in keys)) and q.lower() in title.lower()]
    if len(q) < 2:
        return out
    if re.fullmatch(r"[0-9a-f]{8}-[0-9a-f-]{27}|console-[0-9a-f]{24}", q):
        out.append({"group": "Queries", "text": "Query " + q, "url": link("/query", id=q)})
    tables, names, roles = await asyncio.gather(table_names(c, "", q), c.rows(SIMPLE["users"][0], ttl=60), c.rows(SIMPLE["roles"][0], ttl=30), return_exceptions=True)
    for group, rows, make in (("Tables", tables, lambda r: (r["database"] + "." + r["name"], link("/table", database=r["database"], table=r["name"]))), ("Users", names, lambda r: (r["name"], link("/user", name=r["name"]))),
                              ("Roles", roles, lambda r: (r["name"], link("/role", name=r["name"])))):
        if isinstance(rows, ClickHouseError):
            continue        # no rights for this list
        if isinstance(rows, BaseException):
            raise rows
        out += [{"group": group, "text": text, "url": url} for text, url in map(make, rows) if q.lower() in text.lower()][:most]
    return out


@router.get("/search")
async def search(c: Context = Depends(reader)):
    results = await search_all(c, c.field("q"), 10 if c.field("json") else 200)
    if c.field("json"):
        return found(results)
    if c.field("go") and len(results) == 1:
        return RedirectResponse(results[0]["url"], 303)
    return c.render("search.html", title="Search", q=c.field("q"), results=results)
