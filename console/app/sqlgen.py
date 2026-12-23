"""Builds statements from form fields. Identifiers and values are always quoted here, never in a route."""
import hashlib
import ipaddress
import re
import secrets
from datetime import datetime

PRIVILEGES = ("SELECT", "INSERT", "SHOW", "ALTER UPDATE", "ALTER DELETE", "ALTER COLUMN", "ALTER TTL", "CREATE TABLE", "CREATE VIEW",
              "DROP TABLE", "DROP VIEW", "TRUNCATE", "OPTIMIZE")
WORK = {"MERGES": "merges", "TTL MERGES": "deletes by TTL", "MOVES": "moves between disks", "FETCHES": "fetches from other replicas", "REPLICATED SENDS": "sending parts to other replicas", "REPLICATION QUEUES": "the replication queue"}
# key -> (statement, title, warning)
COMMANDS = {
    "flush_logs": ("FLUSH LOGS", "Write the system logs to their tables now", ""),
    "flush_async": ("FLUSH ASYNC INSERT QUEUE", "Write waiting asynchronous INSERTs now", ""),
    "reload_config": ("RELOAD CONFIG", "Read the configuration files again", "The server also does this by itself when a file changes. Settings that need a restart stay as they are."),
    "reload_dictionaries": ("RELOAD DICTIONARIES", "Load all dictionaries again that are in use", "This queries the sources of the dictionaries."),
    "drop_mark": ("DROP MARK CACHE", "Empty the mark cache", "Queries read from disk and are slower until the cache is warm again."),
    "drop_primary": ("DROP PRIMARY INDEX CACHE", "Empty the primary index cache", "Queries are slower until the cache is warm again."),
    "drop_uncompressed": ("DROP UNCOMPRESSED CACHE", "Empty the uncompressed cache", "Queries are slower until the cache is warm again."),
    "drop_query": ("DROP QUERY CACHE", "Empty the query cache", ""),
    "drop_condition": ("DROP QUERY CONDITION CACHE", "Empty the query condition cache", ""),
    "drop_compiled": ("DROP COMPILED EXPRESSION CACHE", "Empty the cache of compiled expressions", ""),
    "drop_page": ("DROP PAGE CACHE", "Empty the userspace page cache", "Queries read from disk until the cache is warm again."),
    "drop_files": ("DROP FILESYSTEM CACHE", "Empty the cache for remote disks", "Queries read from S3 until the cache is warm again."),
    "drop_dns": ("DROP DNS CACHE", "Empty the DNS cache", ""),
}


class Invalid(ValueError):
    """Shown to the user next to the form."""


def ident(name):
    name = (name or "").strip()
    if not name or len(name) > 200 or any(ord(c) < 32 for c in name):
        raise Invalid("A name is missing or contains control characters")
    return "`%s`" % name.replace("\\", "\\\\").replace("`", "\\`")


def lit(value):
    if "\0" in value:
        raise Invalid("The value contains a control character")
    return "'%s'" % value.replace("\\", "\\\\").replace("'", "\\'")


def new_name(name):
    """Names created here stay simple, so that they need no quoting elsewhere."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,62}", name or ""):
        raise Invalid("Use letters, digits, _ . - and start with a letter (at most 63 characters)")
    return name


def idents(names):
    return ", ".join(ident(n) for n in names)


def split(text):
    return [t for t in re.split(r"[\s,]+", text or "") if t]


def password_clause(password):
    """The password leaves this process only as a salted hash."""
    if len(password) < 16:
        raise Invalid("The password needs at least 16 characters. Leave the field empty to generate one")
    salt = secrets.token_hex(32).upper()
    digest = hashlib.sha256((password + salt).encode()).hexdigest().upper()
    return "IDENTIFIED WITH sha256_hash BY '%s' SALT '%s'" % (digest, salt)


def hide(sql):
    return re.sub(r"BY '[0-9A-F]{64}' SALT '[0-9A-F]{64}'", "BY '[hidden]'", sql)


def hosts(text):
    out = []
    for h in split(text):
        try:
            net = ipaddress.ip_network(h, strict=False)
        except ValueError:
            raise Invalid("%s is not an IP address or network such as 10.0.2.0/24" % h) from None
        if net.prefixlen == 0:
            raise Invalid("0.0.0.0/0 would allow every address")
        out.append(lit(str(net)))
    if not out:
        raise Invalid("Enter at least one address or network. Without it the user could log in from anywhere")
    return "HOST IP " + ", ".join(out)


def until(text):
    if not text:
        return ""
    try:
        return " VALID UNTIL '%s'" % datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise Invalid("The date must look like 2027-03-31") from None


def create_user(name, password, host_text, roles, valid_until=""):
    if not roles:
        raise Invalid("Choose at least one role. Rights belong to roles, not to users")
    user = ident(new_name(name))
    return ["CREATE USER %s %s%s %s" % (user, password_clause(password), until(valid_until), hosts(host_text)),
            "GRANT %s TO %s" % (idents(roles), user), "ALTER USER %s DEFAULT ROLE %s" % (user, idents(roles))]


def set_password(name, password, keep_old, valid_until=""):
    return "ALTER USER %s %s%s%s" % (ident(name), "ADD " if keep_old else "", password_clause(password), until(valid_until))


def target(database, table):
    if not database or database == "*":
        raise Invalid("Choose a database. Rights on all databases would include system tables and access management")
    return "%s.%s" % (ident(database), ident(table) if table and table != "*" else "*")


def grant(role, privileges, database, table, columns="", revoke=False):
    if not privileges or set(privileges) - set(PRIVILEGES):
        raise Invalid("Choose at least one of the listed privileges")
    cols = split(columns)
    if cols and (set(privileges) - {"SELECT", "INSERT"} or not table or table == "*"):
        raise Invalid("Columns work only with SELECT and INSERT on one table")
    rights = ", ".join(p + ("(%s)" % idents(cols) if cols else "") for p in privileges)
    return "%s %s ON %s %s %s" % ("REVOKE" if revoke else "GRANT", rights, target(database, table), "FROM" if revoke else "TO", ident(role))


def number(text, name, low=1, high=10**15):
    try:
        value = int(text)
    except (TypeError, ValueError):
        raise Invalid("%s must be a whole number" % name) from None
    if not low <= value <= high:
        raise Invalid("%s must be between %d and %d" % (name, low, high))
    return value


def quota(name, role, hours, queries, read_gb, seconds):
    limits = []
    if queries:
        limits.append("queries = %d" % number(queries, "Queries"))
    if read_gb:
        limits.append("read_bytes = %d" % (number(read_gb, "Read volume", 1, 10**6) * 10**9))
    if seconds:
        limits.append("execution_time = %d" % number(seconds, "Execution time"))
    if not limits:
        raise Invalid("Enter at least one limit")
    return "CREATE QUOTA %s KEYED BY user_name FOR INTERVAL %d hour MAX %s TO %s" % (ident(new_name(name)), number(hours, "Hours", 1, 720), ", ".join(limits), ident(role))


def row_policy(name, database, table, condition, role, existing=()):
    """Permissive policies add up, so exactly one policy may show all rows to everybody else, and it must exclude every restricted role.
    existing: rows of system.row_policies for this table. The condition cannot be quoted: it is shown before it runs."""
    condition = condition.strip()
    if not condition or re.search(r";|--|/\*|#[ !]|[\r\n]", condition):
        raise Invalid("Enter one condition on one line without comments or semicolons, for example: country = 'TR'")
    if not table or table == "*":
        raise Invalid("Choose a table")
    where, name, out = target(database, table), new_name(name), []
    general = [p for p in existing if p["apply_to_all"] and not p["is_restrictive"]]
    limited = {r for p in existing if not p["apply_to_all"] for r in p["apply_to_list"]}
    for p in general:
        if p["storage"] == "users_xml":
            raise Invalid("The policy %s comes from an XML file and also applies to this role. Change it there" % p["short_name"])
        out.append("ALTER ROW POLICY %s ON %s TO ALL EXCEPT %s" % (ident(p["short_name"]), where, idents(sorted({*p["apply_to_except"], role}))))
    if not general:
        out.append("CREATE ROW POLICY %s ON %s USING 1 TO ALL EXCEPT %s" % (ident(name + "_others"), where, idents(sorted({*limited, role}))))
    return out + ["CREATE ROW POLICY %s ON %s USING (%s) TO %s" % (ident(name), where, condition, ident(role))]


def drop(kind, name, on=None):
    if kind not in ("USER", "ROLE", "QUOTA", "ROW POLICY", "SETTINGS PROFILE"):
        raise Invalid("Unknown object")
    return "DROP %s %s%s" % (kind, ident(name), " ON %s" % target(*on) if on else "")


def revoke_row(row, grantee):
    """Takes back exactly one row of system.grants."""
    if not re.fullmatch(r"[A-Za-z0-9_ ]+", row["access_type"] or ""):
        raise Invalid("Unknown privilege")
    if row.get("access_object"):
        raise Invalid("This grant has a special scope (%s). Revoke it with SQL" % row["access_object"])
    where = "%s.%s" % (ident(row["database"]) if row["database"] else "*", ident(row["table"]) if row["table"] else "*")
    if row["is_partial_revoke"]:
        raise Invalid("This row is already a revoke")
    return "REVOKE %s%s ON %s FROM %s" % (row["access_type"], "(%s)" % ident(row["column"]) if row["column"] else "", where, ident(grantee))


def on_cluster(cluster, replicated_db):
    """A Replicated database distributes DDL itself and refuses ON CLUSTER."""
    return "" if replicated_db else " ON CLUSTER " + ident(cluster)


def partition_id(text):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", text or ""):
        raise Invalid("Choose a partition ID from the list on the table page")
    return "PARTITION ID '%s'" % text


def backup_name(text):
    if not re.fullmatch(r"(full|incr|manual)-[0-9TZ]+", text or ""):
        raise Invalid("Choose a backup from the list")
    return lit(text)


def restore(collection, cluster, name, base, source, new, many_shards):
    """The same statements as scripts/restore.sh: only ever into a database that does not exist yet."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", new or ""):
        raise Invalid("The new database name may contain letters, digits and _")
    where = "S3(%s, %%s)" % ident(collection)
    options = "create_database = 'if-not-exists', allow_different_database_def = true"
    if base:
        options += ", base_backup = " + where % backup_name(base)
    return ["CREATE DATABASE %s ON CLUSTER %s ENGINE = Replicated('/clickhouse/databases/%s', '{shard}', '{replica}')" % (ident(new), ident(cluster), new),
            "RESTORE DATABASE %s AS %s%s FROM %s SETTINGS %s ASYNC" % (ident(source), ident(new), " ON CLUSTER " + ident(cluster) if many_shards else "",
                                                                      where % backup_name(name), options)]


def ttl(database, table, column, days, cluster=""):
    """DateTime ends in 2106 and then starts again in 1970: a very long TTL would delete everything at once."""
    return "ALTER TABLE %s%s MODIFY TTL toDateTime(%s) + INTERVAL %d DAY" % (target(database, table), cluster, ident(column), number(days, "Days", 1, 10000))


def setting(name, value, low="", high="", rule=""):
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,99}", name or ""):
        raise Invalid("Choose a setting from the list")
    if value == "" and not low and not high and not rule:
        raise Invalid("Enter a value or a limit for %s" % name)
    if rule not in ("", "CONST", "CHANGEABLE_IN_READONLY"):
        raise Invalid("Unknown rule")
    return name + (" = " + lit(value) if value else "") + (" MIN " + lit(low) if low else "") + (" MAX " + lit(high) if high else "") + (" " + rule if rule else "")


def create_profile(name, settings, parent="", role=""):
    parts = (["INHERIT " + lit(parent)] if parent else []) + [setting(*s) for s in settings]
    if not parts:
        raise Invalid("Enter at least one setting")
    return "CREATE SETTINGS PROFILE %s SETTINGS %s%s" % (ident(new_name(name)), ", ".join(parts), " TO " + ident(role) if role else "")
