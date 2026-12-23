"""Everything that changes something. A route only proposes a change; confirm() below is the single place that executes one."""
import asyncio
import hashlib
import json
import re
import secrets
import time

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response, StreamingResponse

from . import sqlgen as gen
from .clickhouse import ClickHouseError, new_id
from .read import principal_info, restorable, table_info
from .sqlgen import Invalid, ident, lit
from .web import Context, duration, explain, link, reader, size, writer

router = APIRouter()
SYSTEM_DATABASES = ("system", "information_schema")
READS = re.compile(r"\s*(\(\s*)*(SELECT|WITH|SHOW|DESCRIBE|DESC|EXPLAIN|EXISTS|FROM)\b", re.I)
DESTROYS = re.compile(r"\b(DROP|TRUNCATE|DELETE|DETACH|REPLACE|UPDATE|CLEAR|REVOKE|RESET)\b", re.I)


# ---- confirm and execute ----

def waiting(c, key):
    action = c.session.peek(key)
    if not action or not c.on(action.feature):      # the flag is checked again here
        raise HTTPException(404, "This change was already executed, has expired (10 minutes) or is not enabled")
    return action


def about(action):
    return {"a": action, "statements": list(zip(action.statements, action.display()))}


@router.get("/confirm/{key}")
async def preview(key: str, c: Context = Depends(reader)):
    return c.render("confirm.html", title="Confirm", **about(waiting(c, key)), key=key, error="")


@router.post("/confirm/{key}")
async def confirm(key: str, c: Context = Depends(writer)):
    action = waiting(c, key)
    if action.word and c.field("word") != action.word:
        return c.render("confirm.html", 400, title="Confirm", **about(action), key=key, error="The name does not match. Nothing was changed")
    async with c.ch.slot("change"):
        if not c.session.take(key):     # from here on the ID is used up, whatever happens
            raise HTTPException(404, "This change was already executed")
        done, failed = [], False
        for (node, sql), shown in zip(action.statements, action.display()):
            item = {"sql": shown, "node": node or "", "state": "skipped", "text": "", "result": None}
            done.append(item)
            if failed and not action.independent:
                continue
            query_id = new_id()
            what = {"sha256": hashlib.sha256(sql.encode()).hexdigest()} if action.free_text else {"sql": shown}
            try:
                result = await c.ch.query(c.session.login, sql, node, settings=action.settings, query_id=query_id, comment="console:change", seconds=c.settings.change_max_seconds)
                item.update(state="ok", node=result.node, result=result, text=result.text.strip())
                c.audit("change", feature=action.feature, result="ok", node=result.node, query_id=query_id, **what)
            except ClickHouseError as e:
                if e.name == "NOTHING_TO_KILL" and not action.free_text:     # an error since 26.12; the query runs on one node, but every node is asked
                    item.update(state="ok", text="Nothing to stop on this node")
                    c.audit("change", feature=action.feature, result=e.name, node=node or "", query_id=query_id, **what)
                    continue
                failed = True
                item.update(state="unknown" if e.name == "NO_ANSWER" else "failed", text="%s Query ID: %s" % (explain(e), query_id))
                c.audit("change", feature=action.feature, result=e.name, node=node or "", query_id=query_id, **what)
    for user in {c.session.user, c.settings.monitor_user}:
        c.ch.cache.clear(user)      # the person must see the new state at once
    return c.render("done.html", title="Result", a=action, done=done, failed=failed, cell=cell,
                    reveal=action.reveal if any(d["state"] in ("ok", "unknown") for d in done) else "")


# ---- helpers ----

async def shard_nodes(c):
    """One reachable node per shard. Partition operations and OPTIMIZE are not distributed to other shards."""
    async def ask(node):
        try:
            return node, (await c.fresh("SELECT getMacro('shard') AS shard", node))[0]["shard"]
        except ClickHouseError as e:
            if e.name != "NO_NODE":
                raise
            return node, None
    answers = await asyncio.gather(*(ask(n) for n in c.settings.nodes))
    found = {}
    for node, shard in answers:
        if shard is not None:
            found.setdefault(shard, node)
    total = (await c.fresh("SELECT uniqExact(shard_num) AS n FROM system.clusters WHERE cluster = {cluster:String}", cluster=c.settings.cluster))[0]["n"]
    if total > len(found):
        raise Invalid("Only %d of %d shards have a reachable node in config.json. The change would be incomplete" % (len(found), total))
    return found


async def part_targets(c, t):
    if not t["engine"].endswith("MergeTree"):
        raise Invalid("%s tables have no parts. Choose the table that stores the data, for a Distributed table usually <name>_local" % t["engine"])
    if t["engine"].startswith(("Replicated", "Shared")):
        return list((await shard_nodes(c)).values())
    return list(c.settings.nodes)       # not replicated: every node has its own parts


async def own_table(c):
    database, table = c.field("database"), c.field("table")
    if database.lower() in SYSTEM_DATABASES:
        raise Invalid("System tables cannot be changed here")
    t = await table_info(c, database, table, True)
    t["name"] = gen.target(database, table)
    t["back"] = link("/table", database=database, table=table)
    t["note"] = "Langfuse owns this database. Changes can break Langfuse. " if database == "langfuse" else ""
    t["cluster"] = gen.on_cluster(c.settings.cluster, t["replicated_db"])
    return t


async def editable(c, kind, name):
    p = await principal_info(c, kind, name, True)
    if p["storage"] == "users_xml":
        raise Invalid("%s is defined in an XML file. Change it there and deploy" % name)
    return p


def everywhere(statements):
    return [(None, s) for s in statements]      # users, roles, ON CLUSTER and Replicated databases reach all nodes by themselves


def feature(*keys):
    async def check(c: Context = Depends(writer)):
        c.need(*keys)
        return c
    return check


users, operations, tables, backups, recovery, sql_read, sql_write = (feature(k) for k in ("users", "operations", "tables", "backups", "recovery", "sql_read", "sql_write"))
any_sql = feature("sql_read", "sql_write")


# ---- users and roles ----

@router.post("/users/create")
async def create_user(c: Context = Depends(users)):
    name, typed = c.field("name"), c.secret("password")
    password = typed or secrets.token_urlsafe(24)
    sql = gen.create_user(name, password, c.field("hosts"), c.fields("roles"), c.field("until"))
    return c.propose(title="Create user " + name, feature="users", statements=everywhere(sql), shown=[gen.hide(s) for s in sql], back=link("/user", name=name),
                     reveal="" if typed else password)


@router.post("/users/password")
async def user_password(c: Context = Depends(users)):
    name, typed, keep = c.field("name"), c.secret("password"), c.field("mode") != "replace"
    await editable(c, "user", name)
    value = typed or secrets.token_urlsafe(24)
    sql = gen.set_password(name, value, keep, c.field("until"))
    return c.propose(title="New password for " + name, feature="users", statements=everywhere([sql]), shown=[gen.hide(sql)], back=link("/user", name=name), reveal="" if typed else value,
                     warning="The old password stays valid until you remove it on the user page." if keep else "The old password stops working at once.")


@router.post("/users/password-finish")
async def password_finish(c: Context = Depends(users)):
    name = c.field("name")
    u = await editable(c, "user", name)
    if len(u["auth"]) < 2:
        raise Invalid("%s has only one password" % name)
    return c.propose(title="Remove the old passwords of " + name, feature="users", statements=everywhere(["ALTER USER %s RESET AUTHENTICATION METHODS TO NEW" % ident(name)]),
                     back=link("/user", name=name), warning="Only the newest password works afterwards. Applications that still use an old one can no longer log in.", word=name)


@router.post("/users/hosts")
async def user_hosts(c: Context = Depends(users)):
    name = c.field("name")
    await editable(c, "user", name)
    return c.propose(title="Allowed addresses of " + name, feature="users", statements=everywhere(["ALTER USER %s %s" % (ident(name), gen.hosts(c.field("hosts")))]),
                     back=link("/user", name=name), warning="This replaces the whole list. Include every address the user connects from.")


@router.post("/users/drop")
async def drop(c: Context = Depends(users)):
    kind, name = c.field("kind"), c.field("name")
    on, warning = None, ""
    if kind in ("user", "role"):
        await editable(c, kind, name)
        warning = "Running queries continue. Stop them on the Operations page." if kind == "user" else "Everybody who has the role loses its rights at once."
    elif kind == "row policy":
        on = (c.field("database"), c.field("table"))
        warning = "A role that is excluded from the policy for everybody else sees no rows when its own policy is gone. If this is the only policy of the table, everybody with SELECT sees all rows."
    elif kind == "settings profile":
        warning = "Everybody who has this profile loses its limits at once."
    return c.propose(title="Drop %s %s" % (kind, name), feature="users", statements=everywhere([gen.drop(kind.upper(), name, on)]), back="/users" if kind in ("user", "role") else "/users?view=limits", warning=warning, word=name)


@router.post("/users/create-role")
async def create_role(c: Context = Depends(users)):
    name = gen.new_name(c.field("name"))
    sql = ["CREATE ROLE " + ident(name) + (" SETTINGS PROFILE " + lit(c.field("profile")) if c.field("profile") else "")]
    if c.field("remote"):
        sql.append("GRANT REMOTE ON *.* TO " + ident(name))
    return c.propose(title="Create role " + name, feature="users", statements=everywhere(sql), back=link("/role", name=name))


@router.post("/users/grant-role")
async def grant_role(c: Context = Depends(users)):
    kind, name, role = "role" if c.field("kind") == "role" else "user", c.field("name"), c.field("role")
    p = await editable(c, kind, name)
    sql = ["GRANT %s TO %s" % (ident(role), ident(name))]
    if kind == "user" and not p["default_roles_all"]:
        sql.append("ALTER USER %s DEFAULT ROLE %s" % (ident(name), gen.idents(dict.fromkeys([*p["default_roles_list"], role]))))
    return c.propose(title="Give the role %s to %s" % (role, name), feature="users", statements=everywhere(sql), back=link("/" + kind, name=name))


@router.post("/users/revoke-role")
async def revoke_role(c: Context = Depends(users)):
    kind, name, role = "role" if c.field("kind") == "role" else "user", c.field("name"), c.field("role")
    await editable(c, kind, name)
    return c.propose(title="Take the role %s from %s" % (role, name), feature="users", statements=everywhere(["REVOKE %s FROM %s" % (ident(role), ident(name))]), back=link("/" + kind, name=name))


@router.post("/users/grant")
async def grant(c: Context = Depends(users)):
    role = c.field("name")
    await editable(c, "role", role)
    sql = gen.grant(role, c.fields("privileges"), c.field("database"), c.field("table"), c.field("columns"))
    return c.propose(title="Grant to role " + role, feature="users", statements=everywhere([sql]), back=link("/role", name=role))


@router.post("/users/revoke-row")
async def revoke_row(c: Context = Depends(users)):
    kind, name = "role" if c.field("kind") == "role" else "user", c.field("name")
    await editable(c, kind, name)
    rows = await c.fresh("SELECT toString(access_type) AS access_type, access_object, database, table, column, is_partial_revoke, is_wildcard FROM system.grants WHERE " + kind + """_name = {name:String}
        AND toString(access_type) = {access:String} AND coalesce(database, '') = {database:String} AND coalesce(table, '') = {table:String} AND coalesce(column, '') = {column:String}
        AND NOT is_partial_revoke""", name=name, access=c.field("access"), database=c.field("database"), table=c.field("table"), column=c.field("column"))
    if not rows:
        raise Invalid("This grant does not exist any more")
    return c.propose(title="Revoke from " + name, feature="users", statements=everywhere([gen.revoke_row(rows[0], name)]), back=link("/" + kind, name=name))


@router.post("/users/quota")
async def quota(c: Context = Depends(users)):
    sql = gen.quota(c.field("name"), c.field("role"), c.field("hours"), c.field("queries"), c.field("read_gb"), c.field("seconds"))
    return c.propose(title="Create quota " + c.field("name"), feature="users", statements=everywhere([sql]), back="/users?view=limits", warning="The limit counts per user and per node.")


@router.post("/users/policy")
async def policy(c: Context = Depends(users)):
    database, table = c.field("database"), c.field("table")
    await table_info(c, database, table, True)
    existing = await c.fresh("SELECT * FROM system.row_policies WHERE database = {database:String} AND table = {table:String}", database=database, table=table)
    sql = gen.row_policy(c.field("name"), database, table, c.field("condition"), c.field("role"), existing)
    return c.propose(title="Row policy on %s.%s" % (database, table), feature="users", statements=everywhere(sql), back="/users?view=limits",
                     warning="The role then sees only rows that match the condition. Users who have this role and no other policy are limited too.")


@router.post("/users/profile")
async def profile(c: Context = Depends(users)):
    names = c.form.getlist("setting")
    columns = [c.form.getlist(k) for k in ("value", "low", "high", "rule")]
    if any(len(v) != len(names) or any(not isinstance(x, str) for x in v) for v in columns):
        raise Invalid("The form is not complete")
    rows = [(n.strip(), *(x.strip() for x in rest)) for n, *rest in zip(names, *columns) if n.strip()]
    sql = gen.create_profile(c.field("name"), rows, c.field("parent"), c.field("role"))
    return c.propose(title="Create settings profile " + c.field("name"), feature="users", statements=everywhere([sql]), back="/users?view=limits", warning="The settings apply to new queries of everybody who has the profile.")


@router.post("/users/profile-setting")
async def profile_setting(c: Context = Depends(users)):
    name = c.field("name")
    found = await c.fresh("SELECT storage FROM system.settings_profiles WHERE name = {name:String}", name=name)
    if not found or found[0]["storage"] == "users_xml":
        raise Invalid("Choose a profile that was created with SQL. Profiles in XML files are changed there")
    if c.field("action") == "remove":
        what = "DROP SETTING " + gen.setting(c.field("setting"), "x").split(" ")[0]
    else:
        what = "MODIFY SETTING " + gen.setting(c.field("setting"), c.field("value"), c.field("low"), c.field("high"), c.field("rule"))
    return c.propose(title="Change settings profile " + name, feature="users", statements=everywhere(["ALTER SETTINGS PROFILE %s %s" % (ident(name), what)]), back="/users?view=limits",
                     warning="This applies to new queries of everybody who has the profile. Tell the owners of the applications first.")


@router.post("/users/role-profile")
async def role_profile(c: Context = Depends(users)):
    name = c.field("name")
    await editable(c, "role", name)
    return c.propose(title="Settings profile of role " + name, feature="users", statements=everywhere(["ALTER ROLE %s ADD PROFILE %s" % (ident(name), lit(c.field("profile")))]), back=link("/role", name=name),
                     warning="The limits of the profile then apply to everybody with this role.")


# ---- operations ----

@router.get("/operations")
async def operations_page(c: Context = Depends(reader)):
    c.need("operations")
    return c.render("operations.html", title="Operations", database=c.field("database"), table=c.field("table"), work=gen.WORK, commands=gen.COMMANDS)


@router.post("/operations/kill")
async def kill(c: Context = Depends(operations)):
    if c.field("user"):
        what, where = "all queries of " + c.field("user"), "user = " + lit(c.field("user"))
    elif c.field("query_id"):
        what, where = "query " + c.field("query_id"), "query_id = " + lit(c.field("query_id"))
    else:
        raise Invalid("Enter a user or a query ID")
    return c.propose(title="Stop " + what, feature="operations", statements=[(n, "KILL QUERY WHERE %s ASYNC" % where) for n in c.node(everywhere=True)], back="/queries", independent=True,
                     warning="An INSERT that is stopped may already have written a part of its rows.")


@router.post("/operations/replica")
async def replica(c: Context = Depends(operations)):
    node, t = c.node(), await own_table(c)
    if not t["engine"].startswith("Replicated"):
        raise Invalid("This works only for Replicated tables")
    verb, end = {"sync": ("SYNC REPLICA", ""), "light": ("SYNC REPLICA", " LIGHTWEIGHT"), "restart": ("RESTART REPLICA", "")}.get(c.field("action"), ("", ""))
    if not verb:
        raise Invalid("Choose an action")
    return c.propose(title="%s on %s" % (verb.capitalize(), node), feature="operations", statements=[(node, "SYSTEM %s %s%s" % (verb, t["name"], end))], back="/replication",
                     settings={"receive_timeout": 300} if verb == "SYNC REPLICA" else {},
                     warning="Waits up to 5 minutes until this replica has caught up." if verb == "SYNC REPLICA" else "Builds the Keeper session of this table again. The table is read-only for a moment.")


@router.post("/operations/merges")
async def control_merges(c: Context = Depends(operations)):
    verb = {"stop": "STOP", "start": "START"}.get(c.field("action"))
    work = c.field("work") or "MERGES"
    if not verb or work not in gen.WORK:
        raise Invalid("Choose an action")
    nodes, name = c.node(everywhere=True), ""
    if c.field("table") or c.field("database"):
        name = " " + (await own_table(c))["name"]
    return c.propose(title="%s %s" % (verb.capitalize(), gen.WORK[work]), feature="operations", statements=[(n, "SYSTEM %s %s%s" % (verb, work, name)) for n in nodes], back="/merges", independent=True,
                     warning="" if verb == "START" else ("Parts pile up while this is stopped, and INSERTs are refused after a while. " if work == "MERGES" else "The replicas are no longer equal while this is stopped. " if work in ("FETCHES", "REPLICATED SENDS", "REPLICATION QUEUES")
                     else "") + "ClickHouse does not show that it is stopped, so write it down and start it again soon. A restart of the server also starts it.")


@router.post("/operations/optimize")
async def optimize(c: Context = Depends(operations)):
    t = await own_table(c)
    sql = "OPTIMIZE TABLE %s%s%s" % (t["name"], " " + gen.partition_id(c.field("partition")) if c.field("partition") else "", " FINAL" if c.field("final") else "")
    return c.propose(title="Optimize %(database)s.%(table)s" % t, feature="operations", statements=[(n, sql) for n in await part_targets(c, t)], back=t["back"], independent=True,
                     warning=t["note"] + ("FINAL rewrites all data of the table or partition. It needs free disk space and I/O for a long time." if c.field("final") else ""))


@router.post("/operations/kill-mutation")
async def kill_mutation(c: Context = Depends(operations)):
    t, number = await own_table(c), c.field("mutation")
    sql = "KILL MUTATION WHERE database = %s AND table = %s AND mutation_id = %s" % (lit(t["database"]), lit(t["table"]), lit(number))
    return c.propose(title="Cancel mutation %s of %s.%s" % (number, t["database"], t["table"]), feature="operations", statements=[(c.node(), sql)], back="/merges",
                     warning=t["note"] + "Parts that were already rewritten stay rewritten. The table may be half changed afterwards.")


@router.post("/operations/system")
async def system(c: Context = Depends(operations)):
    command = c.field("command")
    if command in ("reload_dictionary", "refresh_view"):
        name = "%s.%s" % (ident(c.field("database")), ident(c.field("name"))) if c.field("database") else ident(c.field("name"))
        sql, title, warning, back = {"reload_dictionary": ("RELOAD DICTIONARY " + name, "Load the dictionary %s again", "This queries its source.", "/objects"),
                                     "refresh_view": ("REFRESH VIEW " + name, "Refresh the view %s now", "This runs its query in the background.", "/objects")}[command]
        title = title % c.field("name")
    elif command in gen.COMMANDS:
        (sql, title, warning), back = gen.COMMANDS[command], "/operations"
    else:
        raise Invalid("Choose an action")
    return c.propose(title=title, feature="operations", statements=[(n, "SYSTEM " + sql) for n in c.node(everywhere=True)], back=back, independent=True, warning=warning)


# ---- replica recovery ----

LOST = """SELECT database, table, replica_name, replica_path, zookeeper_path, is_readonly, zookeeper_exception, replica_is_active FROM system.replicas"""


@router.get("/recovery")
async def recovery_page(c: Context = Depends(reader)):
    c.need("recovery")
    panels = await asyncio.gather(
        c.each("Read-only tables", "SELECT database AS Database, table AS Table, replica_name AS Replica, zookeeper_exception AS Error FROM system.replicas WHERE is_readonly LIMIT 200", ttl=10, empty="No table is read-only, so nothing has to be restored"),
        c.each("Replicas that are not active", """SELECT database AS Database, table AS Table, arrayStringConcat(arrayFilter(x -> replica_is_active[x] = 0, mapKeys(replica_is_active)), ', ') AS "Not active" FROM system.replicas WHERE active_replicas < total_replicas LIMIT 200""",
               ttl=10, empty="All replicas are active", note="A node that is only down for a while appears here too. That is no reason to drop its replica."))
    return c.render("recovery.html", title="Replica recovery", panels=panels, database=c.field("database"), table=c.field("table"))


async def keeper_has(c, node, path):
    try:
        return bool(await c.fresh("SELECT 1 FROM system.zookeeper WHERE path = {path:String} AND name = {name:String}", node, path=path.rpartition("/")[0], name=path.rpartition("/")[2]))
    except ClickHouseError as e:
        if e.name == "KEEPER_EXCEPTION" and re.search("no node", str(e), re.I):
            return False
        raise


@router.post("/recovery/restore")
async def restore_replica(c: Context = Depends(recovery)):
    """Only for a replica that has its data but lost its metadata in Keeper."""
    node, t = c.node(), await own_table(c)
    rows = await c.fresh(LOST + " WHERE database = {database:String} AND table = {table:String}", node, database=t["database"], table=t["table"])
    if not rows:
        raise Invalid("%s has no replicated table %s.%s" % (node, t["database"], t["table"]))
    r = rows[0]
    if not r["is_readonly"]:
        raise Invalid("The table is not read-only on %s, so there is nothing to restore" % node)
    if not await c.fresh("SELECT 1 FROM system.zookeeper_connection WHERE NOT is_expired LIMIT 1", node):
        raise Invalid("%s has no connection to Keeper. Repair Keeper first: the tables usually recover by themselves" % node)
    if await keeper_has(c, node, r["replica_path"]):
        raise Invalid("The metadata of this replica still exists in Keeper. Use Operations: Restart its Keeper session")
    others = await keeper_has(c, node, r["zookeeper_path"])
    return c.propose(title="Restore the replica of %s.%s on %s" % (t["database"], t["table"], node), feature="recovery", statements=[(node, "SYSTEM RESTORE REPLICA " + t["name"])], back="/recovery", word=t["table"],
                     warning=t["note"] + "Ask the person responsible for the cluster first. This writes new metadata into Keeper from the parts on this node. " +
                     ("Other replicas are registered: parts that they do not know are detached here." if others else "No replica of this table is registered: the parts of THIS node become the truth. Start with the node that has the most complete data, and then restore the others one by one."))


@router.post("/recovery/drop")
async def drop_replica(c: Context = Depends(recovery)):
    """Removes a replica that will never come back from Keeper. The data of a machine is not touched."""
    node, name, database, table = c.node(), c.field("replica"), c.field("database"), c.field("table")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", name) or not database:
        raise Invalid("Enter the database and the name of the replica, for example replica-3")
    rows = await c.fresh(LOST + " WHERE database = {database:String} AND ({table:String} = '' OR table = {table:String}) LIMIT 5000", node, database=database, table=table)
    known = [r for r in rows if name in r["replica_is_active"]]
    if not known:
        raise Invalid("No replicated table there has a replica with the name " + name)
    if any(r["replica_name"] == name for r in known):
        raise Invalid("%s itself is this replica. Choose a node that is alive" % node)
    active = [r["table"] for r in known if r["replica_is_active"][name]]
    if active:
        raise Invalid("The replica %s is active for %d tables, for example %s. Only a replica that is gone for good may be dropped" % (name, len(active), active[0]))

    async def macro(n):
        try:
            return n, (await c.fresh("SELECT getMacro('replica') AS r, getMacro('shard') AS s", n))[0]
        except ClickHouseError as e:
            if e.name != "NO_NODE":
                raise
            return n, None
    macros = dict(await asyncio.gather(*(macro(n) for n in c.settings.nodes)))
    shard = macros[node]["s"] if macros[node] else ""
    alive = [n for n, m in macros.items() if m and m["r"] == name and m["s"] == shard]
    if alive:
        raise Invalid("%s runs and uses the name %s. Repair it instead of dropping its replica" % (alive[0], name))
    sql = ["SYSTEM DROP REPLICA %s FROM %s" % (lit(name), "TABLE " + gen.target(database, table) if table else "DATABASE " + ident(database))]
    if not table and await c.fresh("SELECT 1 FROM system.databases WHERE name = {database:String} AND engine = 'Replicated'", node, database=database):
        sql.append("SYSTEM DROP DATABASE REPLICA %s FROM DATABASE %s" % (lit("%s|%s" % (shard, name)), ident(database)))
    return c.propose(title="Drop the replica %s of %s" % (name, database + ("." + table if table else "")), feature="recovery", statements=[(node, s) for s in sql], back="/recovery", word=name,
                     warning="Ask the person responsible for the cluster first. Only do this when the machine is lost for good and will not come back with its old disk. %d tables are affected. %s" %
                     (len(known), "A machine that comes back afterwards has read-only tables and must be rebuilt." + (" Langfuse owns this database." if database == "langfuse" else "")))


# ---- tables ----

@router.post("/tables/drop")
async def drop_table(c: Context = Depends(tables)):
    t = await own_table(c)
    kind = {"View": "VIEW", "MaterializedView": "VIEW", "Dictionary": "DICTIONARY"}.get(t["engine"], "TABLE")
    return c.propose(title="Drop %(database)s.%(table)s" % t, feature="tables", statements=everywhere(["DROP %s IF EXISTS %s%s SYNC" % (kind, t["name"], t["cluster"])]),
                     back=link("/storage", database=t["database"]), word=t["table"], warning=t["note"] + "All data of the table is deleted on every node. Replicas are not a backup.")


@router.post("/tables/truncate")
async def truncate(c: Context = Depends(tables)):
    t = await own_table(c)
    if not t["engine"].endswith("MergeTree"):
        raise Invalid("Only MergeTree tables can be emptied here")
    return c.propose(title="Empty %(database)s.%(table)s" % t, feature="tables", statements=everywhere(["TRUNCATE TABLE %s%s" % (t["name"], t["cluster"])]), back=t["back"], word=t["table"],
                     warning=t["note"] + "All rows are deleted on every node. The table itself stays.")


@router.post("/tables/partition")
async def partition(c: Context = Depends(tables)):
    t, kind = await own_table(c), c.field("action") or "drop"
    texts = {"drop": ("DROP", "Drop", "All rows of this partition are deleted."),
             "detach": ("DETACH", "Detach", "Its rows disappear from queries at once. The files stay in the directory detached on every node and use disk space until somebody attaches or deletes them."),
             "attach": ("ATTACH", "Attach", "Its rows are visible again. If the same rows were inserted again in the meantime, they are there twice.")}
    if kind not in texts:
        raise Invalid("Choose an action")
    verb, title, warning = texts[kind]
    sql = "ALTER TABLE %s %s %s" % (t["name"], verb, gen.partition_id(c.field("partition")))
    targets = [c.node()] if kind == "attach" else await part_targets(c, t)      # attach reads the files of one node, replication does the rest
    return c.propose(title="%s partition %s of %s.%s" % (title, c.field("partition"), t["database"], t["table"]), feature="tables", statements=[(n, sql) for n in targets],
                     back=link("/table", database=t["database"], table=t["table"], view="parts"), word="" if kind == "attach" else t["table"], independent=True, warning=t["note"] + warning)


@router.post("/tables/materialize")
async def materialize(c: Context = Depends(tables)):
    t, (kind, _, name) = await own_table(c), c.field("what").partition(":")
    if kind not in ("ttl", "index", "projection") or not t["engine"].endswith("MergeTree"):
        raise Invalid("Choose what to apply")
    sql = "ALTER TABLE %s MATERIALIZE %s" % (t["name"], "TTL" if kind == "ttl" else "%s %s" % (kind.upper(), ident(name)))
    return c.propose(title="Apply %s to old data of %s.%s" % ("the TTL" if kind == "ttl" else "%s %s" % (kind, name), t["database"], t["table"]), feature="tables", statements=[(n, sql) for n in await part_targets(c, t)], back="/merges", independent=True,
                     word=t["table"] if kind == "ttl" else "", warning=t["note"] + ("Expired rows are deleted now. " if kind == "ttl" else "") + "This is a mutation: it rewrites parts in the background and needs disk space and I/O.")


@router.post("/tables/comment")
async def comment(c: Context = Depends(tables)):
    t, column = await own_table(c), c.field("column")
    sql = "ALTER TABLE %s%s %s %s" % (t["name"], t["cluster"], "COMMENT COLUMN " + ident(column) if column else "MODIFY COMMENT", lit(c.field("comment")))
    return c.propose(title="Comment on %s.%s%s" % (t["database"], t["table"], "." + column if column else ""), feature="tables", statements=everywhere([sql]), back=t["back"], warning=t["note"])


@router.post("/tables/ttl")
async def table_ttl(c: Context = Depends(tables)):
    t = await own_table(c)
    if c.field("action") == "remove":
        sql, warning = "ALTER TABLE %s%s REMOVE TTL" % (t["name"], t["cluster"]), "Old rows are kept from now on. Watch the disk."
    else:
        sql, warning = gen.ttl(t["database"], t["table"], c.field("column"), c.field("days"), t["cluster"]), "Rows that are older are deleted, also existing ones. This replaces the present table TTL."
    return c.propose(title="TTL of %(database)s.%(table)s" % t, feature="tables", statements=everywhere([sql]), back=t["back"], word=t["table"], warning=t["note"] + warning)


# ---- backups ----

@router.post("/backups/start")
async def start_backup(c: Context = Depends(backups)):
    many = len(await shard_nodes(c)) > 1
    what = "DATABASE " + ident(c.field("database")) if c.field("database") else "ALL EXCEPT DATABASES system, information_schema, INFORMATION_SCHEMA"
    name = time.strftime("manual-%Y%m%dT%H%M%SZ", time.gmtime())
    sql = "BACKUP %s%s TO S3(%s, '%s') ASYNC" % (what, " ON CLUSTER " + ident(c.settings.cluster) if many else "", ident(c.settings.backup_collection), name)
    return c.propose(title="Start backup " + name, feature="backups", statements=everywhere([sql]), back="/backups",
                     warning="This is a full backup. It runs in the background; the page Backups shows the result. Nothing deletes it later. SQL users are not included.")


@router.post("/backups/cancel")
async def cancel_backup(c: Context = Depends(backups)):
    node = c.node()
    rows = await c.fresh("SELECT query_id, name, toString(status) AS status FROM system.backups WHERE id = {id:String}", node, id=c.field("id"))
    if not rows or rows[0]["status"] not in ("CREATING_BACKUP", "RESTORING"):
        raise Invalid("This backup is not running any more")
    return c.propose(title="Cancel a running " + ("backup" if rows[0]["status"] == "CREATING_BACKUP" else "restore"), feature="backups", statements=[(node, "KILL QUERY WHERE query_id = %s ASYNC" % lit(rows[0]["query_id"]))], back="/backups",
                     warning="A cancelled backup cannot be used. A cancelled restore leaves an incomplete database, which you have to drop yourself.")


@router.post("/backups/restore")
async def restore(c: Context = Depends(backups)):
    name, source, new = c.field("backup"), c.field("source"), c.field("new")
    backup = next((b for b in (await restorable(c, 5))[0] if b["backup"] == name), None)
    if not backup:
        raise Invalid("Choose a backup from the list")
    if backup["has_base"] and not backup["base"]:
        raise Invalid("The base of this incremental backup has an unknown name. Use scripts/restore.sh")
    many = len(await shard_nodes(c)) > 1
    sql = gen.restore(c.settings.backup_collection, c.settings.cluster, name, backup["base"], source, new, many)
    if await c.fresh("SELECT 1 FROM system.databases WHERE name = {name:String}", name=new):
        raise Invalid("The database %s exists already. A restore only goes into a new database" % new)
    return c.propose(title="Restore %s into %s" % (name, new), feature="backups", statements=everywhere(sql), back="/backups",
                     warning="Existing data is not touched. The restore runs in the background; the page Backups shows the result." +
                             (" Restored Distributed tables still read the ORIGINAL database: check the _local tables." if many else ""))


# ---- SQL ----

def cell(value):
    return value if isinstance(value, str) else "NULL" if value is None else json.dumps(value, ensure_ascii=False)


def token(sql):
    return hashlib.sha256(sql.encode()).hexdigest()[:12]


def sql_page(c, status=200, **values):
    recent = [{"time": t, "sql": q, "outcome": o, "key": token(q)} for t, q, o in c.session.history]
    return c.render("sql.html", status, title="SQL", cell=cell, size=size, duration=duration, **{"sql": "", "node": "", "result": None, "error": "", "limits": c.settings, "recent": recent, "run": new_id(), "plan": "", **values})


def read_settings(c, rows):
    s = {"max_execution_time": c.settings.sql_max_seconds, "max_threads": c.settings.sql_max_threads, "max_memory_usage": c.settings.sql_max_memory_mb << 20, "priority": 5, "cancel_http_readonly_queries_on_client_close": 1, "limit": rows}
    if c.session.login.readonly == 0:
        s["readonly"] = 1       # a user with readonly = 2 cannot change it and cannot write anyway
    return s


async def read_sql(c, run, what="sql_read"):
    """readonly = 1 still permits BACKUP and KILL QUERY, therefore the first word is checked too."""
    sql, query_id, outcome = c.secret("sql"), c.field("run"), "ok"
    if not re.fullmatch(r"console-[0-9a-f]{24}", query_id) or query_id in c.session.runs:
        query_id = new_id()
    node = c.node() if c.field("node") else None
    try:
        if not READS.match(sql):
            raise Invalid("Read mode accepts SELECT, WITH, SHOW, DESCRIBE, EXPLAIN and EXISTS. Remove a comment at the beginning")
        c.session.runs[query_id] = node
        async with c.ch.slot("sql"):
            answer = await run(sql, node, query_id)
    except (Invalid, ClickHouseError) as e:
        outcome = getattr(e, "name", "INVALID")
        text = "You stopped this query." if outcome == "QUERY_WAS_CANCELLED" else explain(e) if isinstance(e, ClickHouseError) else str(e)
        answer = {"status": 400, "error": text}
    finally:
        c.session.runs.pop(query_id, None)
        c.audit(what, sha256=hashlib.sha256(sql.encode()).hexdigest(), query_id=query_id, result=outcome)
    c.session.remember(sql, outcome)
    return sql_page(c, sql=sql, node=c.field("node"), **answer) if isinstance(answer, dict) else answer


@router.get("/sql")
async def sql_form(c: Context = Depends(reader)):
    c.need("sql_read", "sql_write")
    sql = next((q for _, q, _ in c.session.history if token(q) == c.field("recent")), "") if c.field("recent") else c.field("sql")[:20000]
    return sql_page(c, sql=sql)


@router.post("/sql")
async def sql_run(c: Context = Depends(sql_read)):
    async def run(sql, node, query_id):
        most = c.settings.sql_max_rows
        result = await c.ch.query(c.session.login, sql, node, settings=read_settings(c, most + 1), query_id=query_id, comment="console:sql")
        result.truncated, result.rows = len(result.rows) > most, result.rows[:most]
        return {"result": result}
    return await read_sql(c, run)


async def plan(c, prefix, title):
    async def run(sql, node, query_id):
        if not re.match(r"[\s(]*(SELECT|WITH|FROM)\b", sql, re.I):
            raise Invalid("This works only for SELECT")
        result = await c.ch.query(c.session.login, prefix + sql, node, settings=read_settings(c, 5000), query_id=query_id, comment="console:sql")
        text = "\n".join(str(r[0]) for r in result.rows) if len(result.columns) == 1 else ""
        return {"result": result, "plan": title, "plan_text": text}
    return await read_sql(c, run)


@router.post("/sql/explain")
async def sql_explain(c: Context = Depends(sql_read)):
    return await plan(c, "EXPLAIN indexes = 1 ", "Plan")


@router.post("/sql/estimate")
async def sql_estimate(c: Context = Depends(sql_read)):
    return await plan(c, "EXPLAIN ESTIMATE ", "Estimate")


@router.post("/sql/format")
async def sql_format(c: Context = Depends(any_sql)):
    sql, error = c.secret("sql"), ""
    try:
        sql = (await c.fresh("SELECT formatQuery(%s) AS q" % lit(sql)))[0]["q"]
    except ClickHouseError as e:
        error = explain(e)
    return sql_page(c, 400 if error else 200, sql=sql, node=c.field("node"), error=error)


@router.post("/sql/cancel")
async def sql_cancel(c: Context = Depends(any_sql)):
    """The one statement without a confirmation: it stops a query that this very session is running."""
    query_id = c.field("run")
    if query_id not in c.session.runs:
        return Response("not running", 404, media_type="text/plain")
    node = c.session.runs[query_id]

    async def stop(n):
        try:
            await c.ch.query(c.session.login, "KILL QUERY WHERE query_id = %s ASYNC" % lit(query_id), n, seconds=10, comment="console:cancel")
        except ClickHouseError as e:
            return e.name
    answers = await asyncio.gather(*(stop(n) for n in ([node] if node else c.settings.nodes)))
    c.audit("sql_cancel", query_id=query_id, result=",".join(sorted({a or "ok" for a in answers})))
    return Response("ok", media_type="text/plain")


@router.post("/sql/csv")
async def sql_csv(c: Context = Depends(sql_read)):
    """Passed on piece by piece, so a large file does not fill the memory of the console."""
    async def run(sql, node, query_id):
        answer = await c.ch.stream(c.session.login, sql, node, read_settings(c, c.settings.csv_max_rows), "CSVWithNames", query_id, "console:csv")

        async def body():
            try:
                async for chunk in answer.aiter_bytes(65536):
                    yield chunk
            finally:
                await answer.aclose()
        return StreamingResponse(body(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="result.csv"'})
    return await read_sql(c, run)


@router.post("/sql/write")
async def sql_run_write(c: Context = Depends(sql_write)):
    sql = c.secret("sql").strip()
    if not sql:
        raise Invalid("Enter a statement")
    c.session.remember(sql, "proposed")
    return c.propose(title="Run a statement", feature="sql_write", statements=[(c.node() if c.field("node") else None, sql)], back="/sql", free_text=True, word="EXECUTE" if DESTROYS.search(sql) else "",
                     warning="This runs exactly as typed, with all your rights and without a row limit. Tables outside a Replicated database need ON CLUSTER.")
