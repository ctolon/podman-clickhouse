#!/usr/bin/env python3
"""ClickHouse cluster configuration generator.

Calculates every hardware dependent setting from RAM, CPUs and disk, and writes a ready-to-deploy project
for each node, for any number of shards and replicas:

    ./generator/chgen.py plan   --shards 1 --replicas 3 --ram-gb 12 --cpus 4 --disk-gb 500
    ./generator/chgen.py render --spec cluster.json --out build/

Standard library only (Python 3.9+), no network access. docs/SIZING.md explains every formula.
Ansible uses this module too, so there is exactly one implementation of the calculations.

The files in clickhouse/, keeper/ and compose.yml stay the single source of truth. They are read as they
are and only the calculated values are replaced. A value that can no longer be found is an error.
"""
import argparse
import ipaddress
import json
import math
import pathlib
import re
import shutil
import sys
from xml.dom import minidom

REPO = pathlib.Path(__file__).resolve().parent.parent
MIB = 1024 ** 2
GIB = 1024 ** 3
# The kernel and firmware keep part of the nominal RAM: a "12 GB" VM reports about 11950 MiB
USABLE_RAM = 0.972
# ClickHouse checks tables with a PROJECTION against its built-in thresholds (20 and 25 free slots)
MIN_MERGE_SLOTS = 28


class SpecError(ValueError):
    """The requested cluster is not possible or not safe."""


# ---------------------------------------------------------------- calculations

def clamp(value, low, high):
    return max(low, min(high, value))


def mib_floor(value):
    """Rounds a byte value down to a whole MiB."""
    return int(value) // MIB * MIB


def plan_node(ram_mb, cpus, disk_gb, server=True, keeper=True, replicas=3,
              server_mem_mb=None, keeper_mem_mb=None, insert_quorum=None):
    """All settings that depend on one machine. ram_mb is the RAM the OS reports (MiB). Memory values are bytes."""
    ram_mb, cpus, disk_gb = int(ram_mb), int(cpus), int(disk_gb)
    if not (server or keeper):
        raise SpecError("a node needs at least one role")
    if cpus < 1:
        raise SpecError("cpus must be at least 1")

    keeper_mb = 0
    if keeper:
        keeper_mb = int(keeper_mem_mb or clamp(round(ram_mb * 0.17 / 256) * 256, 1536, 4096))
        if keeper_mb < 1536:
            raise SpecError("Keeper needs at least 1536 MiB")
    os_mb = clamp(math.ceil(ram_mb * 0.095), 1024 if server else 512, 16384)
    p = {"ram_mb": ram_mb, "cpus": cpus, "disk_gb": disk_gb, "server": server, "keeper": keeper,
         "keeper_mb": keeper_mb, "server_mb": 0}

    if keeper:
        p["keeper_soft_limit"] = keeper_mb * MIB * 3 // 4
        p["keeper_latest_logs_cache"] = keeper_mb * MIB // 8
    if not server:
        p["os_mb"] = ram_mb - keeper_mb
        if p["os_mb"] < os_mb:
            raise SpecError("%d MiB RAM is too small for a Keeper node" % ram_mb)
        return p

    server_mb = int(server_mem_mb or (ram_mb - keeper_mb - os_mb) // 256 * 256)
    p["server_mb"] = server_mb
    p["os_mb"] = ram_mb - keeper_mb - server_mb
    if server_mb < 2048:
        raise SpecError("%d MiB RAM leaves only %d MiB for the server (minimum 2048)" % (ram_mb, server_mb))
    if p["os_mb"] < 1024:
        raise SpecError("only %d MiB would be left for the operating system (minimum 1024)" % p["os_mb"])
    if disk_gb < 20:
        raise SpecError("the data disk needs at least 20 GB")

    # Memory: the container limit includes allocator overhead and page cache, hence 14/17 (82%)
    limit = mib_floor(server_mb * MIB * 14 // 17)

    def part(numerator, denominator, cap=None):
        value = limit * numerator // denominator
        return mib_floor(min(value, cap) if cap else value)

    p.update({
        "limit": limit,
        "merges_soft_limit": part(5, 14),
        "admin_query": part(4, 7), "admin_user": part(6, 7), "admin_spill": part(2, 7),
        "app_query": part(3, 7), "app_user": part(4, 7), "app_spill": part(3, 14),
        "monitor_query": min(512 * MIB, part(1, 7)),
        # Caches: caps are the ClickHouse defaults
        "mark_cache": part(1, 14, 5 * GIB), "primary_index_cache": part(1, 28, 5 * GIB),
        "index_mark_cache": part(1, 56, 5 * GIB), "text_tokens_cache": part(1, 112, GIB),
        "text_header_cache": part(1, 112, GIB), "text_postings_cache": part(1, 56, 2 * GIB),
        "vector_cache": part(1, 56, 5 * GIB), "parquet_cache": part(1, 112, 512 * MIB),
    })

    # CPU
    load = clamp(cpus / 4, 1, 4)
    # One thread per slot (ratio 1). A replicated merge can wait for other merges that already have a slot.
    # With more slots than threads, those may never get a thread, and replication stops until a restart
    large_merges = clamp(cpus, 2, 16)
    slots = max(MIN_MERGE_SLOTS, 2 * large_merges)
    p.update({
        "max_threads": cpus, "load": load,
        "langfuse_concurrency": int(60 * load), "rw_concurrency": int(40 * load), "ro_concurrency": int(30 * load),
        "max_concurrent_queries": int(150 * load), "max_thread_pool": int(2000 * load),
        "pool": slots, "ratio": 1, "slots": slots, "large_merges": large_merges,
        "fetch_pool": clamp(cpus, 4, 16),
        # With more than `large_merges` merges running only smaller merges start, and mutations wait
        "free_lower_max_merge": slots - large_merges, "free_mutation": slots - large_merges, "free_optimize": slots - large_merges // 2,
    })

    # Disk. The largest merge needs its own size again as free space
    p.update({
        "keep_free": mib_floor(min(disk_gb * 0.10, 200) * GIB),
        "max_merge": mib_floor(min(disk_gb * 0.16, 150) * GIB),
        "max_temp": mib_floor(disk_gb * 0.12 * GIB),
    })

    # Losing one replica must not lose acknowledged data (2 copies) and must not stop writes (needs 3 replicas)
    p["insert_quorum"] = int(insert_quorum) if insert_quorum is not None else (2 if replicas >= 3 else 0)
    if p["insert_quorum"] > replicas:
        raise SpecError("insert_quorum %d is higher than the number of replicas (%d)" % (p["insert_quorum"], replicas))
    return p


# ---------------------------------------------------------------- file adaptation

def _sub(pattern, repl, text, what, flags=0):
    out, n = re.subn(pattern, repl, text, flags=flags)
    if not n:
        raise SpecError("%s not found in the source file: the generator must be updated" % what)
    return out


def repeat_nodes(text, ids):
    """Repeats every block of three NODE1..NODE3 lines once per node id."""
    block = "".join(r"[^\n]*NODE%d_IP[^\n]*\n" % i for i in (1, 2, 3))

    def expand(m):
        first = m.group(0).split("\n")[0]
        return "".join(first.replace("NODE1_IP", "NODE%d_IP" % i).replace("<id>1</id>", "<id>%d</id>" % i) + "\n"
                       for i in ids)

    return _sub(block, expand, text, "the NODE1_IP..NODE3_IP block")


def inside(text, tag, func):
    return _sub(r"<%s\b.*?</%s>" % (tag, tag), lambda m: func(m.group(0)), text, "<%s>" % tag, re.S)


def set_values(text, values):
    for name, value in values.items():
        text = _sub(r"(<%s>)[0-9.]+(</%s>)" % (name, name), lambda m, v=value: m.group(1) + str(v) + m.group(2),
                    text, "<%s>" % name)
    return text


def drop_langfuse(text):
    """Removes the langfuse user and profile, and the 'default' alias of the cluster."""
    text = re.sub(r"[ \t]*<!-- Grants follow the Langfuse[^\n]*\n", "", text)
    text = re.sub(r"[ \t]*<langfuse\b.*?</langfuse>\n\n?", "", text, flags=re.S)
    return re.sub(r"[ \t]*<!-- Same nodes under the name Langfuse[^\n]*\n[ \t]*<default>.*?</default>\n", "", text,
                  flags=re.S)


def _source(name):
    return (REPO / name).read_text(encoding="utf-8")


def render_cluster_xml(shards, shard_no, keeper_ids, langfuse):
    text = _source("clickhouse/config.d/20-cluster.xml")
    if not langfuse:
        text = drop_langfuse(text)
    text = _sub("<shard>01</shard>", "<shard>%02d</shard>" % shard_no, text, "the shard macro")

    def servers(section):
        return _sub(r"[ \t]*<shard>\n.*?</shard>\n",
                    lambda m: "".join(repeat_nodes(m.group(0), ids) for ids in shards), section, "<shard>", re.S)

    text = inside(text, "remote_servers", servers)
    return inside(text, "zookeeper", lambda s: repeat_nodes(s, keeper_ids))


def render_profiles_xml(p, langfuse, sharded):
    text = _source("clickhouse/users.d/10-profiles.xml")

    def profile(name, query, user, spill, concurrency):
        def apply(s):
            values = {"max_memory_usage": query}
            if user:
                values["max_memory_usage_for_user"] = user
            if spill:
                values["max_bytes_before_external_group_by"] = spill
                values["max_bytes_before_external_sort"] = spill
            if concurrency:
                values["max_concurrent_queries_for_user"] = concurrency
            s = set_values(s, values)
            if "<max_memory_usage><max>" in s:
                s = _sub(r"(<max_memory_usage><max>)[0-9]+", lambda m: m.group(1) + str(query), s, "the constraint")
            if "GiB per query" in s:
                s = re.sub(r": 3 GiB per query, 4 GiB per user",
                           ": %s per query, %s per user" % (human(query), human(user)), s)
            return s
        return inside(text, name, apply)

    text = profile("default", p["admin_query"], p["admin_user"], p["admin_spill"], None)
    text = profile("app_rw", p["app_query"], p["app_user"], p["app_spill"], p["rw_concurrency"])
    text = profile("app_ro", p["app_query"], p["app_user"], p["app_spill"], p["ro_concurrency"])
    text = profile("langfuse", p["app_query"], p["app_user"], p["app_spill"], p["langfuse_concurrency"])
    text = profile("monitor", p["monitor_query"], None, None, None)
    text = set_values(text, {"max_threads": p["max_threads"], "insert_quorum": p["insert_quorum"]})
    if p["insert_quorum"] != 2:
        text = re.sub(r"[ \t]*<!-- INSERT is acknowledged once 2 of 3[^\n]*\n", "", text)
    if sharded:
        # INSERT into a Distributed table returns only after the shards have the rows
        text = _sub(r"([ \t]*)<insert_quorum>", lambda m: "%s<distributed_foreground_insert>1</distributed_foreground_insert>\n%s"
                    % (m.group(1), m.group(0)), text, "<insert_quorum>")
    return drop_langfuse(text) if not langfuse else text


def render_resources_xml(p):
    text = set_values(_source("clickhouse/config.d/30-resources.xml"), {
        "max_server_memory_usage": p["limit"],
        "merges_mutations_memory_usage_soft_limit": p["merges_soft_limit"],
        "mark_cache_size": p["mark_cache"],
        "primary_index_cache_size": p["primary_index_cache"],
        "index_mark_cache_size": p["index_mark_cache"],
        "text_index_tokens_cache_size": p["text_tokens_cache"],
        "text_index_header_cache_size": p["text_header_cache"],
        "text_index_postings_cache_size": p["text_postings_cache"],
        "vector_similarity_index_cache_size": p["vector_cache"],
        "parquet_metadata_cache_size": p["parquet_cache"],
        "max_concurrent_queries": p["max_concurrent_queries"],
        "max_thread_pool_size": p["max_thread_pool"],
        "background_pool_size": p["pool"],
        "background_merges_mutations_concurrency_ratio": p["ratio"],
        "background_fetches_pool_size": p["fetch_pool"],
    })
    if not is_reference(p):
        text = _sub(r"<!-- 4 CPU / 12 GiB VM:.*?-->", "<!-- %s -->" % summary(p), text, "the size comment")
        text = _sub(r"app_rw 40, app_ro 30, langfuse 60",
                    "app_rw %(rw_concurrency)d, app_ro %(ro_concurrency)d, langfuse %(langfuse_concurrency)d" % p, text, "the limits comment")
        text = _sub(r"The defaults \(1 to 5 GiB each\) do not fit in 7 GiB\.", "Sized for this machine.", text, "the cache comment")
        text = _sub(r"28 threads x ratio 1 = 28 merge/mutation slots",
                    "%(pool)d threads x ratio %(ratio)d = %(slots)d merge/mutation slots" % p, text, "the pool comment")
        text = _sub(r"keep large merges at about 4 at a time", "keep large merges at about %(large_merges)d at a time" % p, text, "the merge comment")
    return text


def render_merge_tree_xml(p):
    text = set_values(_source("clickhouse/config.d/50-merge-tree.xml"), {
        "number_of_free_entries_in_pool_to_lower_max_size_of_merge": p["free_lower_max_merge"],
        "number_of_free_entries_in_pool_to_execute_mutation": p["free_mutation"],
        "number_of_free_entries_in_pool_to_execute_optimize_entire_partition": p["free_optimize"],
        "max_bytes_to_merge_at_max_space_in_pool": p["max_merge"],
        "keep_free_space_bytes": p["keep_free"],
        "max_temporary_data_on_disk_size": p["max_temp"],
    })
    if not is_reference(p):
        text = _sub(r"Free slots out of 28: with more than 4 merges", "Free slots out of %(slots)d: with more than %(large_merges)d merges" % p, text, "the slots comment")
        text = _sub(r"cap at 80 GiB on a 500 GB disk", "cap at %s on a %d GB disk" % (human(p["max_merge"]), p["disk_gb"]), text, "the merge size comment")
        text = _sub(r"spilled to disk: 60 GiB", "spilled to disk: %s" % human(p["max_temp"]), text, "the temporary data comment")
    return text


def render_keeper_xml(p, keeper_ids):
    text = inside(_source("keeper/keeper_config.xml"), "raft_configuration", lambda s: repeat_nodes(s, keeper_ids))
    text = set_values(text, {
        "max_memory_usage_soft_limit": p["keeper_soft_limit"],
        "latest_logs_cache_size_threshold": p["keeper_latest_logs_cache"],
    })
    if p["keeper_mb"] != 2048:
        text = _sub(r"Container limit is 2 GiB\.", "Container limit is %s." % human(p["keeper_mb"] * MIB), text, "the Keeper comment")
    return text


def render_compose(p, node_ids, langfuse=True, registry="docker.io", selinux=False):
    text = repeat_nodes(_source("compose.yml"), node_ids)
    keeper = re.search(r"  keeper:\n.*?(?=  clickhouse:\n)", text, re.S)
    server = re.search(r"  clickhouse:\n.*", text, re.S)
    anchor = re.search(r"    logging: &logging\n((?:      .*\n)+)", text)
    if not (keeper and server and anchor):
        raise SpecError("compose.yml has an unexpected structure: the generator must be updated")
    keeper_text = _sub(r"mem_limit: \S+", "mem_limit: %s" % mem_limit(p["keeper_mb"]), keeper.group(0), "mem_limit")
    server_text = _sub(r"mem_limit: \S+", "mem_limit: %s" % mem_limit(p["server_mb"]), server.group(0), "mem_limit")
    if not p["keeper"]:
        server_text = server_text.replace("    logging: *logging\n", "    logging:\n" + anchor.group(1))
    if not langfuse:
        server_text = re.sub(r"      LANGFUSE_[^\n]*\n", "", server_text)
    text = (text[:keeper.start()] + (keeper_text if p["keeper"] else "") + (server_text if p["server"] else "")).rstrip("\n") + "\n"
    text = text.replace("image: docker.io/", "image: %s/" % registry.rstrip("/"))
    if selinux:
        text = re.sub(r"(      - \./\S+:ro)\n", r"\1,z\n", text)
        text = re.sub(r"(      - \$\{DATA_ROOT:\?\}\S+)\n", r"\1:Z\n", text)
    return text


def mem_limit(mb):
    return "%dg" % (mb // 1024) if mb % 1024 == 0 else "%dm" % mb


def human(value):
    return "%g GiB" % round(value / GIB, 2) if value >= GIB else "%d MiB" % (value // MIB)


def is_reference(p):
    """True when the result equals the values and comments in the repository (12 GB, 4 CPU, 500 GB)."""
    return (p["server_mb"], p["cpus"], p["disk_gb"]) == (8704, 4, 500)


def summary(p):
    out = "%d CPU, %s RAM:" % (p["cpus"], human(p["ram_mb"] * MIB))
    if p["server"]:
        out += " server container %s, server limit %s," % (human(p["server_mb"] * MIB), human(p["limit"]))
    if p["keeper"]:
        out += " Keeper %s," % human(p["keeper_mb"] * MIB)
    return out + " %s left for the OS" % human(p["os_mb"] * MIB)


STATIC = ("clickhouse/config.d/10-network.xml", "clickhouse/config.d/40-logging.xml",
          "clickhouse/config.d/41-system-logs.xml", "clickhouse/config.d/60-security.xml",
          "clickhouse/config.d/70-backup.xml", "clickhouse/config.d/80-prometheus.xml",
          "clickhouse/users.d/30-quotas.xml")


def render_node(p, shards, shard_no, keeper_ids, langfuse=True, registry="docker.io", selinux=False):
    """Returns {relative path: content} with every configuration file of one node. shards: list of node id lists."""
    server_ids = [i for ids in shards for i in ids]
    known = set(STATIC) | {"clickhouse/config.d/%s.xml" % n for n in ("20-cluster", "30-resources", "50-merge-tree")} \
        | {"clickhouse/users.d/%s.xml" % n for n in ("10-profiles", "20-users")}
    extra = {str(f.relative_to(REPO)) for d in ("config.d", "users.d") for f in (REPO / "clickhouse" / d).glob("*.xml")} - known
    files = {"compose.yml": render_compose(p, sorted(set(server_ids) | set(keeper_ids)), langfuse, registry, selinux)}
    if p["server"]:
        for name in sorted(set(STATIC) | extra):     # files you add yourself are copied unchanged
            files[name] = _source(name)
        files["clickhouse/config.d/20-cluster.xml"] = render_cluster_xml(shards, shard_no, keeper_ids, langfuse)
        files["clickhouse/config.d/30-resources.xml"] = render_resources_xml(p)
        files["clickhouse/config.d/50-merge-tree.xml"] = render_merge_tree_xml(p)
        files["clickhouse/users.d/10-profiles.xml"] = render_profiles_xml(p, langfuse, len(shards) > 1)
        users = repeat_nodes(_source("clickhouse/users.d/20-users.xml"), server_ids)
        files["clickhouse/users.d/20-users.xml"] = users if langfuse else drop_langfuse(users)
    if p["keeper"]:
        files["keeper/keeper_config.xml"] = render_keeper_xml(p, keeper_ids)
    for name, content in files.items():
        if name.endswith(".xml"):
            minidom.parseString(content.encode())
    return files


def node_env(p, node_id, shard_no, replicas, shards):
    """Values for node.env, read by the scripts on the node."""
    return {"NODE_ID": node_id, "SHARD": "%02d" % shard_no, "REPLICAS": replicas, "SHARDS": shards,
            "HAS_SERVER": int(p["server"]), "HAS_KEEPER": int(p["keeper"]), "SERVER_MEM_BYTES": p["server_mb"] * MIB}


# ---------------------------------------------------------------- cluster specification

def build_cluster(spec):
    """Validates a specification and returns {"nodes": [...], "shards": [[id]], "keeper_ids": [id], "warnings": [...]}."""
    allowed = {"shards", "replicas", "nodes", "ram_gb", "ram_mb", "cpus", "disk_gb", "keepers", "keeper_nodes", "langfuse",
               "insert_quorum", "registry", "selinux", "env", "server_mem_mb", "keeper_mem_mb", "name"}
    unknown = set(spec) - allowed
    if unknown:
        raise SpecError("unknown field(s): %s" % ", ".join(sorted(unknown)))
    n_shards, n_replicas = int(spec.get("shards", 1)), int(spec.get("replicas", 3))
    if n_shards < 1 or n_replicas < 1:
        raise SpecError("shards and replicas must be at least 1")
    if "ram_gb" in spec and "ram_mb" in spec:
        raise SpecError("set either ram_gb or ram_mb, not both")
    n_servers = n_shards * n_replicas
    nodes = [dict(n) for n in spec.get("nodes") or [{} for _ in range(n_servers)]]
    if len(nodes) != n_servers:
        raise SpecError("%d shard(s) x %d replica(s) need %d nodes, %d given" % (n_shards, n_replicas, n_servers, len(nodes)))
    keeper_only = [dict(n) for n in spec.get("keeper_nodes") or []]
    langfuse = bool(spec.get("langfuse", False))
    warnings = []

    for index, node in enumerate(nodes + keeper_only):
        bad = set(node) - {"id", "ip", "ram_gb", "ram_mb", "cpus", "disk_gb", "server_mem_mb", "keeper_mem_mb", "shard"}
        if bad:
            raise SpecError("node %d: unknown field(s): %s" % (index + 1, ", ".join(sorted(bad))))
        node["id"] = int(node.get("id", index + 1))
        node["ip"] = str(node.get("ip", "10.0.0.%d" % (10 + node["id"])))
        try:
            ipaddress.ip_address(node["ip"])
        except ValueError as e:
            raise SpecError("node %d: %s" % (node["id"], e)) from None
        node["server"] = index < n_servers
        for key in ("ram_gb", "ram_mb", "cpus", "disk_gb", "server_mem_mb", "keeper_mem_mb"):
            if key not in node and key in spec and (node["server"] or key not in ("server_mem_mb",)):
                if key == "ram_mb" and "ram_gb" in node or key == "ram_gb" and "ram_mb" in node:
                    continue
                node[key] = spec[key]
    everyone = nodes + keeper_only
    for key in ("id", "ip"):
        if len({n[key] for n in everyone}) != len(everyone):
            raise SpecError("every node needs a unique %s" % key)
    if min(n["id"] for n in everyone) < 1:
        raise SpecError("node ids start at 1")

    # Replicas of a shard are consecutive unless a node names its shard
    if any("shard" in n for n in nodes):
        if not all("shard" in n for n in nodes):
            raise SpecError("set 'shard' on every node or on none")
        layout = [[n["id"] for n in nodes if int(n["shard"]) == s] for s in range(1, n_shards + 1)]
        if any(len(ids) != n_replicas for ids in layout):
            raise SpecError("every shard needs exactly %d node(s)" % n_replicas)
    else:
        layout = [[n["id"] for n in nodes[s * n_replicas:(s + 1) * n_replicas]] for s in range(n_shards)]

    if keeper_only:
        keeper_ids = [n["id"] for n in keeper_only]
        if spec.get("keepers") not in (None, 0):
            raise SpecError("use either 'keepers' (on ClickHouse nodes) or 'keeper_nodes' (separate machines)")
    else:
        count = int(spec.get("keepers") or (3 if n_servers >= 3 else 1))
        if count > n_servers:
            raise SpecError("%d Keepers do not fit on %d node(s)" % (count, n_servers))
        # Spread over the shards: first replica of each shard, then second replicas...
        keeper_ids = sorted([ids[r] for r in range(n_replicas) for ids in layout][:count])
    if len(keeper_ids) not in (1, 3, 5):
        raise SpecError("the number of Keepers must be 1, 3 or 5 (an even number adds no fault tolerance)")
    if langfuse and n_shards > 1:
        raise SpecError("Langfuse does not support more than one shard")

    if len(keeper_ids) == 1:
        warnings.append("One Keeper: when its machine is down, all replicated tables are read-only.")
    if n_replicas == 1:
        warnings.append("One replica: a lost machine loses its data since the last backup.")
    elif n_replicas == 2:
        warnings.append("Two replicas: INSERTs are acknowledged by one replica only. A machine lost right after an INSERT can lose it.")
    if n_shards > 1:
        warnings.append("Sharded: create a Distributed table over every ReplicatedMergeTree table (docs/SIZING.md).")
    elif n_replicas > 5:
        warnings.append("More than 5 replicas: every replica writes everything. More shards may fit better.")

    result = []
    for node in everyone:
        for key in ("cpus", "disk_gb"):
            if key not in node:
                raise SpecError("node %d: %s is missing" % (node["id"], key))
        if ("ram_gb" in node) == ("ram_mb" in node):
            raise SpecError("node %d: set exactly one of ram_gb and ram_mb" % node["id"])
        ram_mb = int(node["ram_mb"]) if "ram_mb" in node else int(float(node["ram_gb"]) * 1024 * USABLE_RAM)
        try:
            p = plan_node(ram_mb, node["cpus"], node["disk_gb"], node["server"], node["id"] in keeper_ids, n_replicas,
                          node.get("server_mem_mb"), node.get("keeper_mem_mb"), spec.get("insert_quorum"))
        except SpecError as e:
            raise SpecError("node %d: %s" % (node["id"], e)) from None
        shard_no = next((s + 1 for s, ids in enumerate(layout) if node["id"] in ids), 0)
        result.append({"id": node["id"], "ip": node["ip"], "shard": shard_no, "plan": p})
    return {"nodes": result, "shards": layout, "keeper_ids": keeper_ids, "replicas": n_replicas, "langfuse": langfuse,
            "registry": spec.get("registry", "docker.io"), "selinux": bool(spec.get("selinux", False)),
            "env": dict(spec.get("env") or {}), "warnings": warnings}


ENV_DEFAULTS = {"APP_CIDR": "10.0.1.0/24", "LANGFUSE_CIDR": "10.0.4.0/24", "ADMIN_CIDR": "10.0.2.0/24",
                "MONITORING_CIDR": "10.0.3.0/24", "DATA_ROOT": "/srv/clickhouse", "S3_HOST": "10.0.0.20:9100",
                "S3_SCHEME": "http", "S3_BUCKET": "clickhouse-backups", "BACKUP_NODE_ID": "", "ALERT_WEBHOOK_URL": "",
                "CLICKHOUSE_VERSION": ""}


def cluster_env(cluster):
    env = dict(ENV_DEFAULTS)
    env["CLICKHOUSE_VERSION"] = re.search(r"^CLICKHOUSE_VERSION=(\S+)", _source("cluster.env.example"), re.M).group(1)
    servers = [n["id"] for n in cluster["nodes"] if n["plan"]["server"]]
    env["BACKUP_NODE_ID"] = servers[-1]
    unknown = set(cluster["env"]) - set(env)
    if unknown:
        raise SpecError("env: unknown name(s): %s" % ", ".join(sorted(unknown)))
    env.update(cluster["env"])
    if int(env["BACKUP_NODE_ID"]) not in servers:
        raise SpecError("BACKUP_NODE_ID must be a ClickHouse node")
    env["LANGFUSE_ENABLED"] = str(cluster["langfuse"]).lower()
    if not cluster["langfuse"]:
        env["LANGFUSE_CIDR"] = "127.0.0.1"
    lines = ["# Generated by generator/chgen.py. Identical on every node"]
    lines += ["NODE%d_IP=%s" % (n["id"], n["ip"]) for n in cluster["nodes"]]
    lines += ["%s=%s" % kv for kv in env.items()]
    return "\n".join(lines) + "\n"


def write_cluster(cluster, out):
    out = pathlib.Path(out).resolve()
    if out == REPO or out in REPO.parents:
        raise SpecError("--out must be a new directory, not the project itself")
    if out.exists() and any(out.iterdir()) and not (out / ".chgen").exists():
        raise SpecError("%s is not empty and was not created by chgen" % out)
    out.mkdir(parents=True, exist_ok=True)
    (out / ".chgen").write_text("generated by chgen; everything here except secrets.env is replaced on the next run\n")
    env = cluster_env(cluster)
    for node in cluster["nodes"]:
        p, target = node["plan"], out / ("node-%d" % node["id"])
        for name in ("clickhouse", "keeper"):
            shutil.rmtree(target / name, ignore_errors=True)
        files = render_node(p, cluster["shards"], node["shard"], cluster["keeper_ids"], cluster["langfuse"],
                            cluster["registry"], cluster["selinux"])
        files["cluster.env"] = env
        files["node.env"] = "# Generated by generator/chgen.py for this node only\n" + "".join(
            "%s=%s\n" % kv for kv in node_env(p, node["id"], node["shard"], cluster["replicas"], len(cluster["shards"])).items())
        for name, content in files.items():
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        for name in ("scripts", "systemd"):
            shutil.copytree(REPO / name, target / name, dirs_exist_ok=True)
    return out


def format_plan(cluster):
    groups = {}
    for node in cluster["nodes"]:
        groups.setdefault(json.dumps(node["plan"], sort_keys=True), []).append(node)
    lines = ["Shards:  %s" % "  ".join("%02d=[%s]" % (i + 1, ", ".join("node %d" % n for n in ids)) for i, ids in enumerate(cluster["shards"])),
             "Keepers: %s" % ", ".join("node %d" % n for n in cluster["keeper_ids"])]
    for nodes in groups.values():
        p = nodes[0]["plan"]
        lines += ["", "Node %s: %s" % (", ".join(str(n["id"]) for n in nodes), summary(p))]
        if not p["server"]:
            continue
        rows = [
            ("max_server_memory_usage", human(p["limit"])), ("merges soft limit", human(p["merges_soft_limit"])),
            ("application: per query / per user / spill", " / ".join(human(p[k]) for k in ("app_query", "app_user", "app_spill"))),
            ("admin: per query / per user / spill", " / ".join(human(p[k]) for k in ("admin_query", "admin_user", "admin_spill"))),
            ("mark cache", human(p["mark_cache"])), ("max_threads", p["max_threads"]),
            ("concurrent queries: total / rw / ro / langfuse", "%(max_concurrent_queries)d / %(rw_concurrency)d / %(ro_concurrency)d / %(langfuse_concurrency)d" % p),
            ("merge threads x ratio = slots", "%(pool)d x %(ratio)d = %(slots)d" % p),
            ("disk: keep free / largest merge / temporary", " / ".join(human(p[k]) for k in ("keep_free", "max_merge", "max_temp"))),
            ("insert_quorum", p["insert_quorum"] or "off"),
        ]
        lines += ["  %-48s %s" % row for row in rows]
    lines += [""] + ["WARNING: %s" % w for w in cluster["warnings"]] if cluster["warnings"] else []
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="ClickHouse cluster configuration generator", epilog="See docs/GENERATOR.md")
    sub = ap.add_subparsers(dest="command", required=True)
    for name, text in (("plan", "show the calculated values"), ("render", "write one project directory per node")):
        s = sub.add_parser(name, help=text)
        s.add_argument("--spec", help="JSON file; the options below override it")
        s.add_argument("--shards", type=int)
        s.add_argument("--replicas", type=int, help="per shard")
        s.add_argument("--ram-gb", type=float, help="nominal RAM of each machine")
        s.add_argument("--cpus", type=int)
        s.add_argument("--disk-gb", type=int, help="size of the data disk")
        s.add_argument("--ips", help="comma separated, shard by shard")
        s.add_argument("--keepers", type=int, help="1, 3 or 5, on the ClickHouse nodes")
        s.add_argument("--langfuse", action="store_true", default=None)
        s.add_argument("--json", action="store_true", help="print the plan as JSON")
        if name == "render":
            s.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    try:
        spec = json.loads(pathlib.Path(args.spec).read_text()) if args.spec else {}
        for key in ("shards", "replicas", "ram_gb", "cpus", "disk_gb", "keepers", "langfuse"):
            if getattr(args, key) is not None:
                spec[key] = getattr(args, key)
        if args.ips:
            spec["nodes"] = [{"ip": ip.strip()} for ip in args.ips.split(",")]
        cluster = build_cluster(spec)
        cluster_env(cluster)
        print(json.dumps(cluster, indent=2) if args.json else format_plan(cluster))
        if args.command == "render":
            print("\nWritten: %s" % write_cluster(cluster, args.out))
    except (SpecError, OSError, json.JSONDecodeError) as e:
        print("ERROR: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
