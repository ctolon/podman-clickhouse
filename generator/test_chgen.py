#!/usr/bin/env python3
"""Checks the calculations over thousands of machine sizes and layouts: ./generator/test_chgen.py"""
import itertools
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from xml.etree import ElementTree

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import chgen  # noqa: E402
from chgen import GIB, MIB, REPO, SpecError, build_cluster, plan_node, render_node  # noqa: E402

RAM = [6000, 7800, 7936, 11930, 11950, 12288, 15900, 16384, 24000, 31800, 48000, 64000, 96000, 128000, 257000, 515000, 1031000]
CPUS = [1, 2, 3, 4, 5, 6, 7, 8, 10, 12, 16, 24, 32, 48, 64, 96, 128]
DISK = [20, 50, 100, 250, 500, 1000, 2000, 8000, 30000]


def spec(**kw):
    return dict({"ram_gb": 12, "cpus": 4, "disk_gb": 500}, **kw)


class Calculations(unittest.TestCase):
    def test_reference_machine(self):
        """Hand-calculated values for 12 GB / 4 CPU / 500 GB."""
        p = plan_node(11943, 4, 500)
        expected = dict(keeper_mb=2048, server_mb=8704, os_mb=1191, limit=7 * GIB, merges_soft_limit=2560 * MIB,
                        app_query=3 * GIB, app_user=4 * GIB, app_spill=1536 * MIB, admin_query=4 * GIB, admin_user=6 * GIB,
                        admin_spill=2 * GIB, mark_cache=512 * MIB, primary_index_cache=256 * MIB, index_mark_cache=128 * MIB,
                        text_tokens_cache=64 * MIB, text_postings_cache=128 * MIB, keeper_soft_limit=1536 * MIB, pool=28, ratio=1,
                        slots=28, free_mutation=24, free_optimize=26, keep_free=50 * GIB, max_merge=80 * GIB, max_temp=60 * GIB,
                        max_concurrent_queries=150, insert_quorum=2)
        self.assertEqual({k: p[k] for k in expected}, expected)

    def test_large_machine(self):
        """Hand-calculated values for 64000 MiB / 16 CPU / 2000 GB."""
        p = plan_node(64000, 16, 2000)
        # Keeper: 10880 -> capped 4096. OS: 6080. Server: 53824 // 256 * 256 = 53760. Limit: 53760 * 14 / 17 = 44272.9
        expected = dict(keeper_mb=4096, server_mb=53760, os_mb=6144, limit=44272 * MIB, app_query=18973 * MIB, app_user=25298 * MIB,
                        pool=32, ratio=1, slots=32, free_lower_max_merge=16, free_optimize=24, max_concurrent_queries=600,
                        keep_free=200 * GIB, max_merge=150 * GIB, max_temp=240 * GIB)
        self.assertEqual({k: p[k] for k in expected}, expected)

    def test_invariants(self):
        checked = 0
        for ram, cpus, disk, keeper, replicas in itertools.product(RAM, CPUS, DISK, (True, False), (1, 2, 3, 5)):
            p = plan_node(ram, cpus, disk, True, keeper, replicas)
            with self.subTest(ram=ram, cpus=cpus, disk=disk, keeper=keeper, replicas=replicas):
                # memory adds up, and the OS keeps its share
                self.assertEqual(p["server_mb"] + p["keeper_mb"] + p["os_mb"], ram)
                self.assertGreaterEqual(p["os_mb"], max(1024, min(ram * 0.095, 16384)))
                self.assertLessEqual(p["os_mb"], max(1024, min(ram * 0.095 + 1, 16384)) + 256)
                self.assertLess(p["limit"], p["server_mb"] * MIB * 0.8236)
                self.assertLess(p["app_spill"], p["app_query"])
                self.assertLess(p["app_query"], p["app_user"])
                self.assertLess(p["app_user"], p["admin_user"])
                self.assertLess(p["admin_user"], p["limit"])
                self.assertLessEqual(p["admin_query"], p["admin_user"])
                self.assertLessEqual(p["merges_soft_limit"], p["limit"] * 0.36)
                caches = sum(p[k] for k in p if k.endswith("_cache") and not k.startswith("keeper"))
                self.assertLessEqual(caches, p["limit"] * 0.2)
                for key in ("limit", "app_query", "app_user", "app_spill", "mark_cache", "keep_free", "max_merge"):
                    self.assertIsInstance(p[key], int)
                    self.assertGreater(p[key], 0)
                # ClickHouse refuses to start, or to create projections, when these do not hold
                self.assertGreaterEqual(p["slots"], 25)
                self.assertEqual(p["ratio"], 1)       # more slots than threads can stop replication
                for key in ("free_lower_max_merge", "free_mutation", "free_optimize"):
                    self.assertTrue(0 < p[key] < p["slots"])
                self.assertGreater(p["free_optimize"], p["free_mutation"] - 1)
                # no workload can use up all query slots
                self.assertGreater(p["max_concurrent_queries"], p["langfuse_concurrency"] + p["rw_concurrency"] + p["ro_concurrency"])
                # one merge, the temporary data and the reserve fit on the disk together
                self.assertLessEqual(p["keep_free"] + p["max_merge"] + p["max_temp"], disk * GIB * 0.39)
                # quorum: never above the majority that survives one failure
                if p["insert_quorum"]:
                    self.assertLessEqual(p["insert_quorum"], replicas - 1)
                if keeper:
                    self.assertLess(p["keeper_soft_limit"], p["keeper_mb"] * MIB)
                    self.assertGreaterEqual(p["keeper_soft_limit"], 1152 * MIB)
                    self.assertLess(p["keeper_latest_logs_cache"], p["keeper_soft_limit"] / 3)
            checked += 1
        self.assertGreater(checked, 20000)

    def test_more_hardware_never_gives_less(self):
        for a, b in zip(RAM, RAM[1:]):
            x, y = plan_node(a, 8, 500), plan_node(b, 8, 500)
            for key in ("server_mb", "limit", "app_query", "mark_cache", "merges_soft_limit"):
                self.assertLessEqual(x[key], y[key], (a, b, key))
        for a, b in zip(CPUS, CPUS[1:]):
            x, y = plan_node(64000, a, 500), plan_node(64000, b, 500)
            for key in ("max_threads", "pool", "max_concurrent_queries", "fetch_pool"):
                self.assertLessEqual(x[key], y[key], (a, b, key))

    def test_too_small(self):
        for args in ((3900, 2, 100), (12000, 4, 10), (12000, 0, 100)):
            self.assertRaises(SpecError, plan_node, *args)
        self.assertRaises(SpecError, plan_node, 12000, 4, 500, server_mem_mb=11000)
        self.assertRaises(SpecError, plan_node, 12000, 4, 500, replicas=2, insert_quorum=3)


class Layouts(unittest.TestCase):
    def test_defaults(self):
        c = build_cluster(spec())
        self.assertEqual((c["shards"], c["keeper_ids"]), ([[1, 2, 3]], [1, 2, 3]))

    def test_layouts(self):
        for shards, replicas in itertools.product(range(1, 9), range(1, 6)):
            c = build_cluster(spec(shards=shards, replicas=replicas))
            ids = [i for s in c["shards"] for i in s]
            self.assertEqual(sorted(ids), list(range(1, shards * replicas + 1)))
            self.assertIn(len(c["keeper_ids"]), (1, 3))
            self.assertEqual(len(set(c["keeper_ids"])), len(c["keeper_ids"]))
            if shards >= 3:   # Keepers on different shards
                self.assertEqual(len({n["shard"] for n in c["nodes"] if n["id"] in c["keeper_ids"]}), 3)

    def test_rejected(self):
        bad = [dict(keepers=2), dict(keepers=5), dict(shards=2, langfuse=True), dict(shards=0), dict(nodes=[{}]), dict(typo=1),
               dict(nodes=[{"ip": "10.0.0.1"}, {"ip": "10.0.0.1"}, {"ip": "10.0.0.2"}]), dict(nodes=[{"ip": "x"}, {}, {}]),
               dict(nodes=[{"id": 1}, {"id": 1}, {"id": 2}]), dict(ram_mb=12000), dict(keepers=3, keeper_nodes=[{"ram_gb": 2, "cpus": 1}])]
        for extra in bad:
            with self.subTest(extra), self.assertRaises(SpecError):
                build_cluster(spec(**extra))

    def test_separate_keepers(self):
        k = [{"ram_gb": 4, "cpus": 2, "disk_gb": 50}] * 3
        c = build_cluster(spec(replicas=2, keeper_nodes=k))
        self.assertEqual(c["keeper_ids"], [3, 4, 5])
        self.assertEqual([n["plan"]["server"] for n in c["nodes"]], [True, True, False, False, False])


class Files(unittest.TestCase):
    def render(self, cluster, index=0, **kw):
        n = cluster["nodes"][index]
        return render_node(n["plan"], cluster["shards"], n["shard"], cluster["keeper_ids"], cluster["langfuse"], **kw)

    def test_reference_equals_repository(self):
        c = build_cluster(spec(langfuse=True))
        for name, content in self.render(c).items():
            self.assertEqual(content, (REPO / name).read_text(), name)

    def test_written_values_match_the_plan(self):
        for ram, cpus, disk, shards, replicas, lf in ((8, 2, 100, 1, 3, True), (32, 8, 1000, 1, 5, True), (64, 16, 4000, 3, 2, False),
                                                      (256, 64, 8000, 2, 3, False), (12, 4, 500, 1, 1, False)):
            c = build_cluster(spec(ram_gb=ram, cpus=cpus, disk_gb=disk, shards=shards, replicas=replicas, langfuse=lf))
            for index, node in enumerate(c["nodes"]):
                p, files = node["plan"], self.render(c, index)
                root = {k: ElementTree.fromstring(v) for k, v in files.items() if k.endswith(".xml")}
                cl, res = root["clickhouse/config.d/20-cluster.xml"], root["clickhouse/config.d/30-resources.xml"]
                prof, users = root["clickhouse/users.d/10-profiles.xml"].find("profiles"), root["clickhouse/users.d/20-users.xml"].find("users")
                self.assertEqual(cl.findtext("macros/shard"), "%02d" % node["shard"])
                got = [[h.get("from_env") for h in s.iter("host")] for s in cl.findall("remote_servers/ch_cluster/shard")]
                self.assertEqual(got, [["NODE%d_IP" % i for i in ids] for ids in c["shards"]])
                self.assertEqual([h.get("from_env") for h in cl.findall("zookeeper/node/host")], ["NODE%d_IP" % i for i in c["keeper_ids"]])
                self.assertEqual(cl.find("remote_servers/default") is not None, lf)
                self.assertEqual(int(res.findtext("max_server_memory_usage")), p["limit"])
                self.assertEqual(int(res.findtext("background_pool_size")) * int(res.findtext("background_merges_mutations_concurrency_ratio")), p["slots"])
                self.assertEqual(int(prof.findtext("app_ro/max_memory_usage")), p["app_query"])
                self.assertEqual(int(prof.findtext("app_ro/constraints/max_memory_usage/max")), p["app_query"])
                self.assertEqual(int(prof.findtext("default/max_memory_usage")), p["admin_query"])
                self.assertEqual(int(prof.findtext("default/max_threads")), cpus)
                self.assertEqual(int(prof.findtext("app_rw/insert_quorum")), p["insert_quorum"])
                self.assertEqual(prof.find("app_rw/distributed_foreground_insert") is not None, shards > 1)
                self.assertEqual((prof.find("langfuse") is not None, users.find("langfuse") is not None), (lf, lf))
                for user in ("admin", "app_rw", "app_ro", "monitor"):
                    ips = [i.get("from_env") for i in users.findall(user + "/networks/ip") if (i.get("from_env") or "").startswith("NODE")]
                    self.assertEqual(ips, ["NODE%d_IP" % i for ids in c["shards"] for i in ids])
                compose = files["compose.yml"]
                self.assertIn("mem_limit: %s\n" % chgen.mem_limit(p["server_mb"]), compose)
                self.assertEqual("  keeper:\n" in compose, p["keeper"])
                self.assertEqual("*logging" in compose, "&logging" in compose)
                # every variable the XML reads is passed to the container
                for service, prefix in (("clickhouse", "clickhouse/"), ("keeper", "keeper/")):
                    wanted = {v for k, t in files.items() if k.startswith(prefix) for v in re.findall(r'from_env="(\w+)"', t)}
                    block = compose.split("  %s:\n" % service, 1)[-1].split("\n  clickhouse:\n")[0] if wanted else ""
                    self.assertEqual({v for v in wanted if not re.search(r"^      %s: " % v, block, re.M)}, set(), service)
                if p["keeper"]:
                    k = root["keeper/keeper_config.xml"]
                    self.assertEqual([int(s.findtext("id")) for s in k.findall("keeper_server/raft_configuration/server")], c["keeper_ids"])

    def test_every_layout_passes_the_validator(self):
        for ram, cpus, disk, shards, replicas, lf in ((8, 2, 100, 1, 3, True), (12, 4, 500, 1, 3, True), (64, 16, 4000, 3, 2, False), (256, 64, 8000, 2, 3, False), (12, 4, 500, 1, 1, False)):
            c = build_cluster(spec(ram_gb=ram, cpus=cpus, disk_gb=disk, shards=shards, replicas=replicas, langfuse=lf))
            for index in range(len(c["nodes"])):
                with tempfile.TemporaryDirectory() as tmp:
                    for name, content in self.render(c, index).items():
                        (pathlib.Path(tmp) / name).parent.mkdir(parents=True, exist_ok=True)
                        (pathlib.Path(tmp) / name).write_text(content)
                    (pathlib.Path(tmp) / "cluster.env").write_text("".join("NODE%d_IP=10.0.0.%d\n" % (i, i) for i in range(1, 30)))
                    r = subprocess.run([sys.executable, REPO / "scripts/validate-config.py", tmp, "--no-env"], capture_output=True, text=True)
                    self.assertEqual(r.returncode, 0, r.stdout[-3000:] + r.stderr)

    def test_load_balancer_document_shows_the_real_files(self):
        document = (REPO / "docs/LOAD_BALANCING.md").read_text()
        for name in ("haproxy/haproxy.cfg", "compose.yml", "keepalived.conf"):
            self.assertIn((REPO / "examples/load-balancer" / name).read_text().strip(), document, name)

    def test_options(self):
        c = build_cluster(spec())
        compose = self.render(c, registry="mirror.local/x", selinux=True)["compose.yml"]
        self.assertNotIn("docker.io", compose)
        self.assertIn("users.d:ro,z\n", compose)
        self.assertIn("/data:/var/lib/clickhouse:Z\n", compose)

    def test_command_line(self):
        with tempfile.TemporaryDirectory() as d:
            f = pathlib.Path(d, "spec.json")
            f.write_text(json.dumps(spec(shards=2, replicas=2, env={"DATA_ROOT": "/data"})))
            sys.stdout, old = open(pathlib.Path(d, "log"), "w"), sys.stdout
            try:
                self.assertEqual(chgen.main(["render", "--spec", str(f), "--out", d + "/o"]), 0)
                self.assertEqual(chgen.main(["render", "--spec", str(f), "--out", d + "/o"]), 0)
            finally:
                sys.stdout.close()
                sys.stdout = old
            self.assertEqual(sorted(x.name for x in pathlib.Path(d, "o").glob("node-*")), ["node-%d" % i for i in (1, 2, 3, 4)])
            self.assertIn("DATA_ROOT=/data\n", pathlib.Path(d, "o/node-4/cluster.env").read_text())
            self.assertIn("SHARD=02\n", pathlib.Path(d, "o/node-4/node.env").read_text())


if __name__ == "__main__":
    unittest.main()
