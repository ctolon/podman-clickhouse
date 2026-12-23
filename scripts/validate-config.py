#!/usr/bin/env python3
"""Checks the configuration before it is deployed. Python 3.9+, no packages. See docs/VALIDATION.md

  ./scripts/validate-config.py            files only: a second, needs nothing, changes nothing
  ./scripts/validate-config.py --start    also starts ClickHouse and Keeper from these files in throwaway containers
                                          without network, and checks what the server really uses
Exit code: 0 no errors, 1 errors, 2 the check itself could not run.
"""
import argparse
import hashlib
import ipaddress
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

MIB, GIB = 1024 ** 2, 1024 ** 3
USERS = ("ADMIN", "APP_RW", "APP_RO", "LANGFUSE", "BACKUP", "MONITOR")
SECRETS = ("CLUSTER_SECRET", "INTERSERVER_PASSWORD", "KEEPER_IDENTITY", "S3_ACCESS_KEY", "S3_SECRET_KEY")

# Keeper does not report these itself. Add names from the release notes
KEEPER_OBSOLETE = {"commit_logs_cache_size_threshold"}


class Report:
    def __init__(self):
        self.errors = self.warnings = self.passed = 0

    def check(self, ok, good, bad="", warn=False):
        if ok:
            self.passed += 1
            print("  OK    " + good)
        elif warn:
            self.warnings += 1
            print("  WARN  " + (bad or good))
        else:
            self.errors += 1
            print("  FAIL  " + (bad or good))
        return bool(ok)


def read_env(path):
    values = {}
    for number, line in enumerate(path.read_text().splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sign, value = line.partition("=")
        if not sign or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError("%s line %d is not KEY=value" % (path.name, number))
        values[key] = value.strip().strip("'\"")
    return values


def merge(base, extra):
    """The rules of ClickHouse for config.d: later files win, replace and remove are honoured."""
    for child in extra:
        old = [e for e in base if e.tag == child.tag]
        if child.get("remove"):
            for e in old:
                base.remove(e)
        elif not old or child.get("replace") or child.tag in ("host", "ip", "node", "replica", "shard", "listen_host", "server"):
            if child.get("replace"):
                for e in old:
                    base.remove(e)
            base.append(child)
        elif len(child):
            merge(old[0], child)
        else:
            base.remove(old[0])
            base.append(child)
    return base


def load_dir(path, report):
    root = ET.Element("clickhouse")
    files = sorted(path.glob("*.xml"))
    for f in files:
        try:
            tree = ET.parse(f).getroot()
        except ET.ParseError as e:
            report.check(False, "", "%s is not valid XML: %s" % (f.name, e))
            continue
        report.check(tree.tag == "clickhouse", "%s" % f.name, "%s: the outer element must be <clickhouse>" % f.name)
        merge(root, tree)
    return root, files


def number(root, path, default=None):
    text = root.findtext(path)
    try:
        return default if text is None else float(text)
    except ValueError:
        return default


def size(text):
    m = re.fullmatch(r"(\d+)([kmg]?)b?", text.lower())
    return int(m[1]) * {"": 1, "k": 1024, "m": MIB, "g": GIB}[m[2]]


# ---------------------------------------------------------------- files

def check_env(root, r):
    print("== cluster.env")
    path = root / "cluster.env"
    if not r.check(path.is_file(), "present", "cluster.env is missing: cp cluster.env.example cluster.env"):
        return {}
    env = read_env(path)
    node = read_env(root / "node.env") if (root / "node.env").is_file() else {}
    ips = {k: v for k, v in env.items() if re.fullmatch(r"NODE\d+_IP", k)}
    bad = []
    for k, v in ips.items():
        try:
            if ipaddress.ip_address(v).is_loopback:
                bad.append("%s=%s is a loopback address" % (k, v))
        except ValueError:
            bad.append("%s=%s is not an IP address" % (k, v))
    r.check(not bad and ips, "%d node addresses" % len(ips), "; ".join(bad) or "no NODE1_IP")
    r.check(len(set(ips.values())) == len(ips), "every node has its own address", "two nodes have the same address")
    for k in ("APP_CIDR", "LANGFUSE_CIDR", "ADMIN_CIDR", "MONITORING_CIDR"):
        try:
            net = ipaddress.ip_network(env.get(k, ""))
            r.check(net.prefixlen >= 8, "%s=%s" % (k, net), "%s=%s opens the cluster to everybody" % (k, net))
        except ValueError as e:
            r.check(False, "", "%s: %s" % (k, e))
    r.check(env.get("DATA_ROOT", "").startswith("/"), "DATA_ROOT is absolute", "DATA_ROOT must be an absolute path")
    r.check("NODE%s_IP" % env.get("BACKUP_NODE_ID") in ips, "BACKUP_NODE_ID is an existing node", "BACKUP_NODE_ID=%s does not exist: no backups would run" % env.get("BACKUP_NODE_ID"))
    r.check(re.fullmatch(r"\d+\.\d+\.\d+\.\d+", env.get("CLICKHOUSE_VERSION", "")), "CLICKHOUSE_VERSION is pinned", "CLICKHOUSE_VERSION must be a complete version, not a moving tag")
    r.check(re.fullmatch(r"[^/\s]+", env.get("S3_HOST", "")) and env.get("S3_SCHEME") in ("http", "https") and env.get("S3_BUCKET"), "backup storage is set", "S3_HOST (no http://), S3_SCHEME and S3_BUCKET are needed")
    env.update(node)
    return env


def check_secrets(root, r):
    print("== secrets.env")
    path = root / "secrets.env"
    if not r.check(path.is_file(), "present", "secrets.env is missing: ./scripts/gen-secrets.sh"):
        return {}
    s = read_env(path)
    r.check(not path.stat().st_mode & 0o077, "readable for the owner only", "others can read it: chmod 600 secrets.env")
    missing = [k for k in SECRETS + tuple(u + e for u in USERS for e in ("_PASSWORD", "_PASSWORD_SHA256")) if not s.get(k)]
    r.check(not missing, "complete", "missing: " + ", ".join(missing))
    # Values are never printed
    wrong = [u for u in USERS if s.get(u + "_PASSWORD") and hashlib.sha256(s[u + "_PASSWORD"].encode()).hexdigest() != s.get(u + "_PASSWORD_SHA256")]
    r.check(not wrong, "every hash belongs to its password", "the hash does not belong to the password: %s. The scripts could not log in" % ", ".join(wrong))
    short = [k for k in SECRETS[:3] + tuple(u + "_PASSWORD" for u in USERS) if 0 < len(s.get(k, "")) < 20]
    r.check(not short, "long passwords", "shorter than 20 characters: " + ", ".join(short), warn=True)
    values = [s[k] for k in s if k.endswith("_PASSWORD")]
    r.check(len(set(values)) == len(values), "no password is used twice", "a password is used twice", warn=True)
    r.check(re.fullmatch(r"[^:]+:.+", s.get("KEEPER_IDENTITY", "")), "KEEPER_IDENTITY has the form user:password", "KEEPER_IDENTITY must be user:password")
    return s


def check_xml(root, r):
    print("== XML files")
    config, config_files = load_dir(root / "clickhouse/config.d", r)
    users, user_files = load_dir(root / "clickhouse/users.d", r)
    keeper = ET.Element("clickhouse")
    blocks = re.split(r"\n  (?=\w+:\n)", (root / "compose.yml").read_text())
    has_keeper = any(b.startswith("keeper:") for b in blocks)      # with separate Keeper machines this node has none
    try:
        if has_keeper:
            keeper = ET.parse(root / "keeper/keeper_config.xml").getroot()
            r.check(True, "keeper_config.xml")
    except (OSError, ET.ParseError) as e:
        r.check(False, "", "keeper_config.xml: %s" % e)
    for name, files in (("clickhouse", config_files + user_files), ("keeper", [root / "keeper/keeper_config.xml"])):
        block = next((b for b in blocks if b.startswith(name + ":")), None)
        if block is None:
            continue
        given = set(re.findall(r"^      ([A-Z][A-Z0-9_]*):", block, re.M))
        used = {v for f in files if f.is_file() for v in re.findall(r'from_env="([^"]+)"', f.read_text())}
        r.check(used <= given, "all from_env variables reach the %s container" % name, "compose.yml does not pass to %s: %s" % (name, ", ".join(sorted(used - given))))
    wide = [f.name for f in config_files + user_files if not f.stat().st_mode & 0o004]
    r.check(not wide, "the container can read the files", "not readable for the container user: %s (deploy.sh repairs this)" % ", ".join(wide), warn=True)
    return config, users, keeper


def check_values(root, r, config, users, keeper, env):
    print("== Values that must fit together")
    compose = (root / "compose.yml").read_text()
    limits = {m[1]: size(m[2]) for m in re.finditer(r"\n  (\w+):\n(?:(?!\n  \w+:\n)[\s\S])*?\n    mem_limit: *(\w+)", compose)}

    # Merge pool
    threads, ratio = number(config, "background_pool_size", 16), number(config, "background_merges_mutations_concurrency_ratio", 2)
    slots = threads * ratio
    r.check(slots >= 25, "%d merge slots" % slots, "%d merge slots: tables with a PROJECTION need at least 25 (Langfuse has one)" % slots)
    r.check(ratio <= 1, "one thread per merge slot", "ratio %g: with more slots than threads, a node that fell behind can stop replicating (docs/SIZING.md)" % ratio)
    for name in ("lower_max_size_of_merge", "execute_mutation", "execute_optimize_entire_partition"):
        key = "number_of_free_entries_in_pool_to_" + name
        value = number(config, "merge_tree/" + key)
        if value is not None:
            r.check(value < slots, "%s %d < %d" % (key[len("number_of_free_entries_in_pool_to_"):], value, slots), "%s = %d, but there are only %d slots: the server does not start" % (key, value, slots))

    # Memory
    server = number(config, "max_server_memory_usage", 0)
    if server and limits.get("clickhouse"):
        share = server / limits["clickhouse"]
        r.check(share <= 0.9, "server memory is %.0f%% of the container limit" % (100 * share), "max_server_memory_usage is %.0f%% of mem_limit: the kernel would kill the server" % (100 * share))
        caches = sum(number(config, k, 0) for k in ("mark_cache_size", "uncompressed_cache_size", "primary_index_cache_size", "index_mark_cache_size", "text_index_tokens_cache_size",
                                                    "text_index_header_cache_size", "text_index_postings_cache_size", "vector_similarity_index_cache_size", "parquet_metadata_cache_size"))
        r.check(caches < server / 3, "caches use at most %.0f%% of it" % (100 * caches / server), "the caches may take %.0f%% of the server memory" % (100 * caches / server))
    soft = number(keeper, "keeper_server/max_memory_usage_soft_limit", 0)
    if soft and limits.get("keeper"):
        r.check(soft < limits["keeper"], "Keeper soft limit is below its container limit", "the Keeper soft limit is not below mem_limit")

    # Profiles
    profiles = users.find("profiles")
    total, query_limit = 0, number(config, "max_concurrent_queries", 0)
    for p in (profiles if profiles is not None else []):
        base = profiles.find(p.findtext("profile") or "default")
        per_query, per_user = (number(p, k) or number(base, k, 0) for k in ("max_memory_usage", "max_memory_usage_for_user"))
        r.check(not server or (per_query <= per_user or not per_user) and per_query < server and per_user < server, "profile %s: query <= user < server memory" % p.tag,
                "profile %s: %.1f GiB per query, %.1f per user, %.1f for the server" % (p.tag, per_query / GIB, per_user / GIB, server / GIB))
        top = number(p, "constraints/max_memory_usage/max")
        if top is not None:
            r.check(top == per_query, "profile %s: the constraint equals the limit" % p.tag, "profile %s: max_memory_usage and its constraint differ" % p.tag)
        spill = number(p, "max_bytes_before_external_group_by")
        if spill is not None:
            r.check(0 < spill < per_query, "profile %s: spills to disk before the memory limit" % p.tag, "profile %s: max_bytes_before_external_group_by must be below max_memory_usage" % p.tag)
        total += number(p, "max_concurrent_queries_for_user", 0)
    if query_limit:
        r.check(total < query_limit, "all users together stay below max_concurrent_queries", "the users may run %d queries, the server allows %d: one user can lock out admin" % (total, query_limit))
    quorum = number(users, "profiles/app_rw/insert_quorum", 0)
    replicas = max([len(s.findall("replica")) for s in config.findall("remote_servers/ch_cluster/shard")] or [0])
    r.check(quorum <= max(1, replicas - 1) if replicas > 2 else quorum <= max(replicas, 1), "insert_quorum %d of %d replicas" % (quorum, replicas), "insert_quorum %d with %d replicas: no node may fail" % (quorum, replicas))
    if replicas > 1:
        r.check(quorum > 1, "a confirmed INSERT is on more than one node", "insert_quorum is off: losing a node can lose confirmed rows", warn=True)

    # Cluster and Keeper
    hosts = lambda e, path: [h.get("from_env") or h.text for h in e.findall(path)]
    client, raft = hosts(config, "zookeeper/node/host"), hosts(keeper, "keeper_server/raft_configuration/server/hostname")
    if len(keeper):
        r.check(client and set(client) == set(raft), "server and Keeper list the same %d Keepers" % len(raft), "different Keeper lists: server %s, Keeper %s" % (client, raft))
    r.check(len(client) % 2 == 1, "odd number of Keepers", "%d Keepers: use 1, 3 or 5" % len(client))
    ids = [s.findtext("id") for s in keeper.findall("keeper_server/raft_configuration/server")]
    r.check(len(set(ids)) == len(ids), "Keeper IDs are unique", "a Keeper ID is used twice")
    r.check(number(config, "zookeeper/session_timeout_ms", 30000) <= number(keeper, "keeper_server/coordination_settings/session_timeout_ms", 100000), "session timeout fits to Keeper", "session_timeout_ms of the server is above the limit of Keeper")
    r.check(keeper.findtext("keeper_server/coordination_settings/force_sync", "true") == "true", "Keeper writes safely to disk", "force_sync is off: a power failure can lose metadata")
    r.check(config.findtext("zookeeper/prefer_local_availability_zone") == "true", "every server prefers its own Keeper", "a frozen machine can block the others for 30 s", warn=True)
    unknown = [h for h in hosts(config, "remote_servers/ch_cluster/shard/replica/host") if re.fullmatch(r"NODE\d+_IP", h or "") and env and h not in env]
    r.check(not unknown, "all replicas are in cluster.env", "not in cluster.env: " + ", ".join(unknown))

    # Security and logs
    r.check("0.0.0.0" not in hosts(config, "listen_host") and "::" not in hosts(config, "listen_host"), "listens only on its own address", "listen_host is open to every network")
    open_users = [u.tag for u in users.findall("users/*") if not (u.find("password_sha256_hex") is not None or u.find("password_double_sha1_hex") is not None or u.get("remove") or u.find("ssl_certificates") is not None)]
    r.check(not open_users, "every user has a hashed password", "without a hashed password: " + ", ".join(open_users))
    anywhere = [u.tag for u in users.findall("users/*") if any(i.text in ("::/0", "0.0.0.0/0") for i in u.findall("networks/ip"))]
    r.check(not anywhere, "every user is limited to networks", "can log in from everywhere: " + ", ".join(anywhere))
    logs = [e for e in config if e.tag.endswith("_log") and e.find("table") is not None]
    endless = [e.tag for e in logs if e.find("ttl") is None and "TTL" not in (e.findtext("engine") or "")]
    r.check(not endless, "all %d log tables have a TTL" % len(logs), "these log tables grow without end: " + ", ".join(endless))
    mixed = [e.tag for e in logs if e.find("engine") is not None and any(e.find(k) is not None for k in ("ttl", "partition_by", "order_by", "settings", "storage_policy"))]
    r.check(not mixed, "no log table mixes engine with ttl", "engine together with ttl/partition_by/settings, the server does not start: " + ", ".join(mixed))
    r.check(number(config, "logger/count") and config.findtext("logger/size") or config.find("logger/log") is None, "log files are rotated", "logger needs size and count")
    root_dir = Path(env.get("DATA_ROOT", "/nonexistent"))
    if root_dir.is_dir():
        disk, keep = shutil.disk_usage(root_dir), number(config, "storage_configuration/disks/default/keep_free_space_bytes", 0)
        r.check(keep < disk.total * 0.3, "reserved disk space fits to this disk", "keep_free_space_bytes is %.0f%% of this disk" % (100 * keep / disk.total))
        r.check(disk.free > keep, "enough free disk space", "less free space than keep_free_space_bytes: INSERTs would fail")


# ---------------------------------------------------------------- start

def outdated(root, r, config, query, keeper_conf):
    """Obsolete settings are accepted without a word and do nothing, so they have to be looked up."""
    users, _ = load_dir(root / "clickhouse/users.d", Quiet())
    profile = {e.tag for p in users.findall("profiles/*") for e in p if e.tag not in ("profile", "constraints", "readonly")}
    profile |= {e.tag for p in users.findall("profiles/*/constraints") for e in p}
    merge_tree = {e.tag for section in ("merge_tree", "replicated_merge_tree") for e in config.findall(section + "/*")}
    for title, table, names in (("profiles", "settings", profile), ("merge_tree", "merge_tree_settings", merge_tree), ("server", "server_settings", {e.tag for e in config if not len(e)})):
        known = dict(x.split("\t") for x in query("SELECT name, is_obsolete FROM system." + table).stdout.splitlines() if "\t" in x)
        old = sorted(n for n in names if known.get(n) == "1")
        r.check(known and not old, "%s: no obsolete settings" % title, "%s: obsolete, without effect, remove: %s" % (title, ", ".join(old) or "(could not be read)"), warn=True)
    # Keeper ignores unknown names. "conf" lists the names it knows
    coordination = {e.tag for e in ET.parse(root / "keeper/keeper_config.xml").getroot().findall("keeper_server/coordination_settings/*")}
    old = sorted(coordination & KEEPER_OBSOLETE)
    r.check(not old, "Keeper: no obsolete settings", "Keeper: obsolete, remove: " + ", ".join(old), warn=True)
    lost = sorted(n for n in coordination if not re.search(r"^%s=" % re.escape(n), keeper_conf, re.M))
    r.check(keeper_conf and not lost, "Keeper knows all its settings", "Keeper ignores, wrong or removed: " + (", ".join(lost) or "(could not be read)"))


def changed_defaults(root, query, old_version):
    print("== Defaults that changed after %s (information)" % old_version)
    text = "".join(f.read_text() for f in root.glob("clickhouse/*/*.xml"))
    number = "arrayMap(x -> toUInt32OrZero(x), splitByChar('.', %s))"
    rows = query("SELECT version, type, c.name, c.previous_value, c.new_value, c.reason FROM system.settings_changes ARRAY JOIN changes AS c WHERE %s > %s AND c.previous_value != c.new_value "
                 "ORDER BY %s, c.name FORMAT TSV" % (number % "version", number % ("'%s'" % old_version), number % "version")).stdout.splitlines()
    for row in rows:
        version, kind, name, before, after, reason = row.split("\t")
        print("  %-6s %-9s %s: %s -> %s%s  %s" % (version, kind, name, before or "''", after or "''", "  (set in our files)" if "<%s>" % name in text else "", reason[:90]))
    print("  %d changes. A setting in our files keeps our value" % len(rows))


def start(root, r, env, secrets, engine, old_version=None):
    print("== Start in throwaway containers (%s, no network)" % engine)
    version, tag = env["CLICKHOUSE_VERSION"], uuid.uuid4().hex[:8]
    names = ["chcheck-keeper-" + tag, "chcheck-server-" + tag]
    dummy = {k: "127.0.0.2" for k in env if re.fullmatch(r"NODE\d+_IP", k)}
    dummy.update(NODE_ID="1", NODE_IP="127.0.0.2", REPLICA_NAME="check", TZ="UTC", CLICKHOUSE_SKIP_USER_SETUP="1", KEEPER_IDENTITY="check:check", CLUSTER_SECRET="check", INTERSERVER_PASSWORD="check",
                 S3_HOST="127.0.0.1:1", S3_URL="http://127.0.0.1:1/check/", S3_ACCESS_KEY="check", S3_SECRET_KEY="check")
    dummy.update({k: env[k] for k in ("APP_CIDR", "LANGFUSE_CIDR", "ADMIN_CIDR", "MONITORING_CIDR")})
    password = uuid.uuid4().hex        # the real passwords are not used
    dummy.update({u + "_PASSWORD_SHA256": hashlib.sha256(password.encode()).hexdigest() for u in USERS})
    for name in re.findall(r'from_env="([^"]+)"', "".join(f.read_text() for f in root.glob("clickhouse/*/*.xml"))):
        dummy.setdefault(name, "check")

    def run(*args, **kw):
        return subprocess.run([engine, *args], capture_output=True, text=True, timeout=kw.pop("timeout", 60), **kw)

    def query(sql):
        return run("exec", "-e", "CLICKHOUSE_PASSWORD=" + password, names[1], "clickhouse-client", "--host", "127.0.0.1", "--user", "admin", "--query", sql)

    with tempfile.TemporaryDirectory(prefix="chcheck-") as tmp:
        tmp = Path(tmp)
        tmp.chmod(0o755)
        shutil.copytree(root / "clickhouse", tmp / "clickhouse")
        # One Keeper instead of three, otherwise there is no majority
        tree = ET.parse(root / "keeper/keeper_config.xml")
        raft = tree.getroot().find("keeper_server/raft_configuration")
        for s in raft.findall("server"):
            if s.findtext("id") != "1":
                raft.remove(s)
        tree.getroot().find("keeper_server/four_letter_word_white_list").text = "*"        # for "conf" below
        ET.SubElement(tree.getroot().find("logger"), "console").text = "1"
        tree.write(tmp / "keeper_config.xml")
        for p in [tmp / "clickhouse", *(tmp / "clickhouse").rglob("*"), tmp / "keeper_config.xml"]:
            p.chmod(0o755 if p.is_dir() else 0o644)
        # A small disk in memory: the reserve for the real disk would refuse every INSERT
        (tmp / "clickhouse/config.d/99-check.xml").write_text(
            "<clickhouse><logger><console>1</console></logger><storage_configuration><disks><default><keep_free_space_bytes>0</keep_free_space_bytes></default></disks></storage_configuration></clickhouse>")
        (tmp / "clickhouse/config.d/99-check.xml").chmod(0o644)
        common = ["run", "-d", "--user", "101:101", "--cap-drop", "ALL", "--tmpfs", "/tmp:mode=1777"] + [x for k, v in dummy.items() for x in ("-e", "%s=%s" % (k, v))]
        try:
            k = run(*common, "--name", names[0], "--network", "none", "--memory", "1g", "--tmpfs", "/var/lib/clickhouse-keeper:mode=1777", "--tmpfs", "/var/log/clickhouse-keeper:mode=1777",
                    "-v", "%s:/etc/clickhouse-keeper/keeper_config.xml:ro,z" % (tmp / "keeper_config.xml"), "docker.io/clickhouse/clickhouse-keeper:" + version, timeout=600)
            for _ in range(30):        # the server gives up when Keeper is not there yet
                if k.returncode or not run("exec", names[0], "wget", "-qO", "/dev/null", "http://127.0.0.1:9182/ready").returncode:
                    break
                time.sleep(1)
            if not k.returncode and run("inspect", "-f", "{{.State.Running}}", names[0]).stdout.strip() != "true":
                log = run("logs", names[0])
                r.check(False, "", "Keeper does not start")
                print("\n".join("        " + x[:400] for x in (log.stdout + log.stderr).splitlines()[-60:] if "<Error>" in x or "Code: " in x)[:1500])
                return 1
            s = run(*common, "--name", names[1], "--network", "container:" + names[0], "--memory", "3g", "--tmpfs", "/var/lib/clickhouse:mode=1777", "--tmpfs", "/var/log/clickhouse-server:mode=1777",
                    "-v", "%s:/etc/clickhouse-server/config.d:ro,z" % (tmp / "clickhouse/config.d"), "-v", "%s:/etc/clickhouse-server/users.d:ro,z" % (tmp / "clickhouse/users.d"),
                    "docker.io/clickhouse/clickhouse-server:" + version, timeout=600)
            if k.returncode or s.returncode:
                print("  cannot start containers: " + (k.stderr + s.stderr).strip()[-600:])
                return 2
            up = False
            for _ in range(60):
                up = query("SELECT 1").stdout.strip() == "1"
                if up or run("inspect", "-f", "{{.State.Running}}", names[1]).stdout.strip() != "true":
                    break
                time.sleep(1)
            if not r.check(up, "server and Keeper start", "the server does not start"):
                log = run("logs", "--tail", "200", names[1])
                lines = [x for x in (log.stdout + log.stderr).splitlines() if "Merging" not in x and "Processing" not in x]
                print("\n".join("        " + x[:400] for x in ([x for x in lines if ("<Error>" in x or "<Fatal>" in x) and "DNSResolver" not in x] or lines)[-4:]))
                return 1
            table = query("CREATE TABLE default.check_l (a UInt64, b UInt64, PROJECTION p (SELECT b, count() GROUP BY b)) ENGINE = ReplicatedMergeTree('/check', 'r') ORDER BY a")
            r.check(not table.returncode, "a replicated table with a PROJECTION can be created", "CREATE TABLE: " + table.stderr.strip()[:400])
            put = query("INSERT INTO default.check_l SELECT number, number FROM numbers(1000)")
            r.check(not put.returncode, "INSERT works", "INSERT: " + put.stderr.strip()[:300])
            effective = dict(x.split("\t") for x in query("SELECT name, value FROM system.server_settings").stdout.splitlines() if x.count("\t") == 1)
            config, _ = load_dir(root / "clickhouse/config.d", Quiet())
            different = ["%s: file %s, server %s" % (e.tag, e.text.strip(), effective[e.tag]) for e in config
                         if e.tag != "max_server_memory_usage" and e.tag in effective and not len(e) and e.text and re.fullmatch(r"[\d.]+", e.text.strip()) and float(e.text) != float(re.sub(r"[^\d.]", "", effective[e.tag]) or 0)]
            r.check(not different, "the server uses the numbers from the files", "different: " + "; ".join(different), warn=True)
            outdated(root, r, config, query, run("exec", names[0], "clickhouse-keeper-client", "-h", "127.0.0.1", "-p", "9181", "-q", "conf").stdout)
            if old_version:
                changed_defaults(root, query, old_version)
            query("SYSTEM FLUSH LOGS")
            endless = query("SELECT name FROM system.tables WHERE database = 'system' AND engine LIKE '%MergeTree' AND create_table_query NOT LIKE '% TTL %' FORMAT TSV").stdout.split()
            endless = [t for t in endless if t != "crash_log"]
            r.check(not endless, "every log table that exists has a TTL", "log tables without TTL: " + ", ".join(endless))
            log = run("logs", names[1])        # not with a shell in the container: newer images have none
            bad = "; ".join(sorted({x[:300] for x in (log.stdout + log.stderr).splitlines() if re.search("Unknown (element|setting)|obsolete", x, re.I)})[:5])
            r.check(not bad, "no unknown or obsolete settings in the log", bad[:600], warn=True)
        finally:
            run("rm", "-f", "-v", *reversed(names))
    return 0


class Quiet(Report):
    def check(self, ok, *a, **k):
        return bool(ok)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("project", nargs="?", type=Path, default=Path(__file__).resolve().parent.parent, help="project directory, default: this one")
    p.add_argument("--start", action="store_true", help="also start the configuration in throwaway containers")
    p.add_argument("--old-version", metavar="26.8", help="with --start: also list the defaults that changed since this version")
    p.add_argument("--engine", default="podman", help="podman (default) or docker")
    p.add_argument("--no-env", action="store_true", help="skip cluster.env and secrets.env, for a check in version control")
    args = p.parse_args()
    if args.old_version and not (args.start and re.fullmatch(r"\d+\.\d+", args.old_version)):
        p.error("--old-version needs --start and the form 26.8")
    root, r = args.project.resolve(), Report()
    if not (root / "compose.yml").is_file():
        print("no compose.yml in %s" % root)
        return 2
    broken = 0
    try:
        if args.no_env:
            env, secrets = read_env(next(f for f in (root / "cluster.env.example", root / "cluster.env") if f.is_file())), {}
        else:
            env, secrets = check_env(root, r), check_secrets(root, r)
        config, users, keeper = check_xml(root, r)
        check_values(root, r, config, users, keeper, env)
        if args.start and not r.errors and len(keeper):
            broken = start(root, r, env, secrets, args.engine, args.old_version)
        elif args.start:
            print("Not started: " + ("this node has no Keeper" if not r.errors else "see the errors above"))
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        print("ERROR: %s" % e)
        return 2
    print("%d passed, %d warnings, %d errors" % (r.passed, r.warnings, r.errors))
    return 1 if r.errors else broken


if __name__ == "__main__":
    sys.exit(main())
