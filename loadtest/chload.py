#!/usr/bin/env python3
"""Load and chaos test for this ClickHouse cluster. Python 3.9+, standard library only.

    ./loadtest/chload.py setup                      # database, tables and user "chload"
    ./loadtest/chload.py run   --duration 60        # mixed load, latency and throughput
    ./loadtest/chload.py ramp                       # raise the concurrency until the latency target breaks
    ./loadtest/chload.py chaos --exec 'ssh {ip} sudo -iu clickhouse' --yes-break-things
    ./loadtest/chload.py clean

Every INSERT gets an ID. After the test, every acknowledged INSERT must exist completely and exactly once on
every replica. See docs/LOADTEST.md.
"""
import argparse
import base64
import http.client
import json
import os
import pathlib
import random
import re
import secrets as pysecrets
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections import Counter, defaultdict

ROOT = pathlib.Path(__file__).resolve().parent.parent
DB, USER = "chload", "chload"
STATE = pathlib.Path(__file__).resolve().parent / ".state.json"


class QueryError(Exception):
    """The server answered with an error: the statement was not executed completely."""

    def __init__(self, text):
        found = re.findall(r"\(([A-Z][A-Z0-9_]+)\)", text)
        self.name = found[-1] if found else "UNKNOWN"
        super().__init__(text.strip()[:400])


class Unreachable(Exception):
    """No answer. For an INSERT the outcome is unknown."""


class Conn:
    """One keep-alive HTTP connection."""

    def __init__(self, ip, user, password, timeout=30):
        self.ip, self.timeout, self.http = ip, timeout, None
        self.headers = {"Authorization": "Basic " + base64.b64encode(("%s:%s" % (user, password)).encode()).decode()}

    def query(self, sql, body=b"", **settings):
        if self.http is None:
            self.http = http.client.HTTPConnection(self.ip, 8123, timeout=self.timeout)
        from urllib.parse import urlencode
        params = dict(settings, query=sql) if body else settings
        try:
            self.http.request("POST", "/?" + urlencode(params), body or sql.encode(), self.headers)
            answer = self.http.getresponse()
            text = answer.read().decode(errors="replace")
        except (OSError, http.client.HTTPException) as e:
            self.close()
            raise Unreachable("%s: %s" % (self.ip, e.__class__.__name__)) from None
        # After the headers are sent, an error can only appear in the body
        if answer.status != 200 or answer.getheader("X-ClickHouse-Exception-Code") or "\nCode: " in text[-2000:] and "DB::Exception" in text[-2000:]:
            self.close()
            raise QueryError(text)
        return text.strip()

    def close(self):
        if self.http:
            self.http.close()
        self.http = None


class Cluster:
    def __init__(self, project):
        env = {}
        for name in ("cluster.env", "node.env", ".env", "secrets.env"):
            path = pathlib.Path(project) / name
            if path.exists():
                for line in path.read_text().splitlines():
                    key, sep, value = line.partition("=")
                    if sep and not key.startswith("#"):
                        env[key.strip()] = value.strip()
        if "ADMIN_PASSWORD" not in env:
            sys.exit("ERROR: secrets.env not found in %s (use --project)" % project)
        self.env = env
        every = {int(m.group(1)): v for k, v in env.items() for m in [re.match(r"NODE(\d+)_IP$", k)] if m}
        self.admin_pw = env["ADMIN_PASSWORD"]
        self.all_nodes = dict(sorted(every.items()))
        self.nodes, self.shard = {}, {}
        for ip in every.values():
            try:
                rows = self.admin(ip, "SELECT host_address, shard_num FROM system.clusters WHERE cluster = 'ch_cluster' FORMAT TSV")
            except (Unreachable, QueryError):
                continue
            by_ip = dict(row.split("\t") for row in rows.splitlines())
            self.nodes = {i: a for i, a in self.all_nodes.items() if a in by_ip}
            self.shard = {i: int(by_ip[a]) for i, a in self.nodes.items()}
            break
        else:
            sys.exit("ERROR: no node answers as admin. Run this from a machine inside ADMIN_CIDR or from a node")
        self.shards = sorted(set(self.shard.values()))

    def admin(self, ip, sql, timeout=60, **settings):
        conn = Conn(ip, "admin", self.admin_pw, timeout)
        try:
            return conn.query(sql, **settings)
        finally:
            conn.close()

    def any_admin(self, sql, **kw):
        last = None
        for ip in self.nodes.values():
            try:
                return self.admin(ip, sql, **kw)
            except Unreachable as e:
                last = e
        raise last

    def healthy(self, node):
        """None when the node serves, otherwise the reason."""
        try:
            bad = self.admin(self.nodes[node], "SELECT countIf(is_readonly OR is_session_expired), max(absolute_delay), sum(queue_size) FROM system.replicas FORMAT TSV", timeout=5)
        except (Unreachable, QueryError) as e:
            return str(e)[:100]
        readonly, delay, queue = (int(x) for x in bad.split("\t"))
        if readonly:
            return "%d read-only tables" % readonly
        return None if delay < 5 and queue < 20 else "delay %ds, queue %d" % (delay, queue)

    def wait_healthy(self, limit):
        start = time.time()
        while True:
            bad = {n: r for n, r in ((n, self.healthy(n)) for n in self.nodes) if r}
            if not bad or time.time() - start > limit:
                return bad, time.time() - start
            time.sleep(1)


# ---------------------------------------------------------------- setup

COLUMNS = "ts DateTime, batch UInt64, seq UInt32, user_id UInt32, kind LowCardinality(String), value Float64, payload String"


def setup(c, _args):
    password = pysecrets.token_hex(24)
    c.any_admin("CREATE DATABASE IF NOT EXISTS %s ON CLUSTER ch_cluster ENGINE = Replicated('/clickhouse/databases/%s', '{shard}', '{replica}')" % (DB, DB), timeout=200)
    c.any_admin("CREATE TABLE IF NOT EXISTS %s.events (%s) ENGINE = ReplicatedMergeTree PARTITION BY toYYYYMMDD(ts) ORDER BY (user_id, ts)" % (DB, COLUMNS))
    # Same limits as app_rw, but without its hourly quota
    c.any_admin("CREATE USER OR REPLACE %s IDENTIFIED WITH sha256_password BY '%s' HOST ANY SETTINGS PROFILE 'app_rw', max_concurrent_queries_for_user = 1000" % (USER, password))
    c.any_admin("GRANT SELECT, INSERT, TRUNCATE ON %s.* TO %s" % (DB, USER))
    c.any_admin("GRANT REMOTE ON *.* TO %s" % USER)
    STATE.touch(mode=0o600)
    STATE.write_text(json.dumps({"password": password}))
    print("Created database %s and user %s." % (DB, USER))


def clean(c, _args):
    c.any_admin("DROP DATABASE IF EXISTS %s ON CLUSTER ch_cluster SYNC" % DB, timeout=200)
    c.any_admin("DROP USER IF EXISTS %s" % USER)
    STATE.unlink(missing_ok=True)
    print("Removed database %s and user %s." % (DB, USER))


def password():
    if not STATE.exists():
        sys.exit("ERROR: run 'chload.py setup' first")
    return json.loads(STATE.read_text())["password"]


# ---------------------------------------------------------------- load

QUERIES = {
    # name: (weight, SQL)
    "point": (6, "SELECT count(), max(value) FROM {db}.events WHERE user_id = {user}"),
    "range": (3, "SELECT kind, count(), avg(value) FROM {db}.events WHERE ts > now() - INTERVAL 10 MINUTE GROUP BY kind"),
    "heavy": (1, "SELECT user_id % 1000 AS g, uniq(payload), quantile(0.95)(value) FROM {db}.events GROUP BY g ORDER BY g LIMIT 10"),
}


class Load:
    """Writers and readers with client-side failover, like the applications should do it."""

    def __init__(self, c, args, readers=None):
        self.c, self.args = c, args
        self.readers = args.readers if readers is None else readers
        self.pw = password()
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.samples = defaultdict(list)       # operation -> [(end time, seconds)]
        self.errors = Counter()
        self.acknowledged, self.unknown = {}, {}    # batch -> (shard, rows)
        self.threads = []

    def _worker(self, index, work):
        # Every client prefers a node, but moves on when it fails
        order = list(self.c.nodes)
        order = order[index % len(order):] + order[:index % len(order)]
        conns = {n: Conn(self.c.nodes[n], USER, self.pw, self.args.timeout) for n in order}
        position = 0
        while not self.stop.is_set():
            node = order[position % len(order)]
            start = time.time()
            try:
                name = work(conns[node], node)
                with self.lock:
                    self.samples[name].append((time.time(), time.time() - start))
            except Unreachable:
                with self.lock:
                    self.errors["UNREACHABLE"] += 1
                position += 1
                self.stop.wait(0.05)
            except QueryError as e:
                with self.lock:
                    self.errors[e.name] += 1
                if e.name in ("TABLE_IS_READ_ONLY", "KEEPER_EXCEPTION", "TOO_FEW_LIVE_REPLICAS", "UNSATISFIED_QUORUM_FOR_PREVIOUS_WRITE"):
                    position += 1
                self.stop.wait(0.1)
        for conn in conns.values():
            conn.close()

    def _insert(self, rows, kind):
        rng = random.Random(pysecrets.randbits(64))

        def work(conn, node):
            batch = rng.getrandbits(63)
            now = int(time.time())
            body = "".join("%d\t%d\t%d\t%d\t%s\t%.4f\t%s\n" % (now, batch, i, rng.randrange(100000), "abcdefgh"[rng.randrange(8)],
                                                          rng.random() * 1000, "%032x" % rng.getrandbits(128)) for i in range(rows))
            record = (self.c.shard[node], rows)
            try:
                conn.query("INSERT INTO %s.events FORMAT TSV" % DB, body.encode(), async_insert=int(rows < 1000))
            except Unreachable:
                with self.lock:
                    self.unknown[batch] = record
                raise
            except QueryError:
                # Also unknown: with a quorum, a failed INSERT may already be on one replica
                with self.lock:
                    self.unknown[batch] = record
                raise
            with self.lock:
                self.acknowledged[batch] = record
            return kind
        return work

    def _read(self):
        rng = random.Random(pysecrets.randbits(64))
        names = list(QUERIES)
        weights = [QUERIES[n][0] for n in names]

        def work(conn, _node):
            name = rng.choices(names, weights)[0]
            conn.query(QUERIES[name][1].format(db=DB, user=rng.randrange(100000)))
            return name
        return work

    def start(self):
        a = self.args
        jobs = [self._insert(a.batch, "insert") for _ in range(a.writers)] + [self._insert(10, "small insert") for _ in range(a.small_writers)] \
            + [self._read() for _ in range(self.readers)]
        self.started = time.time()
        for i, job in enumerate(jobs):
            t = threading.Thread(target=self._worker, args=(i, job), daemon=True)
            t.start()
            self.threads.append(t)

    def finish(self):
        self.stop.set()
        self.ended = time.time()
        for t in self.threads:
            t.join(self.args.timeout + 5)

    def report(self):
        seconds = self.ended - self.started
        out = {"seconds": round(seconds, 1), "operations": {}, "errors": dict(self.errors)}
        for name, samples in sorted(self.samples.items()):
            lat = sorted(s for _, s in samples)
            pick = lambda q: round(lat[min(len(lat) - 1, int(len(lat) * q))] * 1000, 1)    # noqa: E731
            out["operations"][name] = {"count": len(lat), "per_second": round(len(lat) / seconds, 1),
                                       "p50_ms": pick(0.50), "p95_ms": pick(0.95), "p99_ms": pick(0.99), "max_ms": round(lat[-1] * 1000, 1)}
        out["rows_per_second"] = round(sum(r for _, r in self.acknowledged.values()) / seconds)
        return out

    def longest_gap(self, names, start, end):
        """Longest time without a single success, in seconds."""
        times = sorted(t for n in names for t, _ in self.samples[n] if start <= t <= end)
        points = [start] + times + [end]
        return max(b - a for a, b in zip(points, points[1:]))


def print_report(r):
    print("%-14s %8s %9s %9s %9s %9s %9s" % ("operation", "count", "per s", "p50 ms", "p95 ms", "p99 ms", "max ms"))
    for name, o in r["operations"].items():
        print("%-14s %8d %9.1f %9.1f %9.1f %9.1f %9.1f" % (name, o["count"], o["per_second"], o["p50_ms"], o["p95_ms"], o["p99_ms"], o["max_ms"]))
    print("rows/s written: %d    errors: %s" % (r["rows_per_second"], r["errors"] or "none"))


def server_stats(c, since):
    out = {}
    for node, ip in c.nodes.items():
        try:
            row = c.admin(ip, """SELECT (SELECT max(memory_usage) FROM system.query_log WHERE event_time >= toDateTime(%d) AND user = '%s'),
                (SELECT value FROM system.metrics WHERE metric = 'MemoryTracking'),
                (SELECT max(value) FROM system.asynchronous_metrics WHERE metric = 'MaxPartCountForPartition') FORMAT TSV""" % (since, USER))
            peak, memory, parts = row.split("\t")
            out["node %d" % node] = {"largest_query_mib": int(peak) >> 20, "server_memory_mib": int(memory) >> 20, "max_parts_in_partition": int(float(parts))}
        except (Unreachable, QueryError) as e:
            out["node %d" % node] = {"error": str(e)[:100]}
    return out


# ---------------------------------------------------------------- integrity

def verify(c, load, limit=180):
    """Compares what was acknowledged with what every single replica has."""
    bad, waited = c.wait_healthy(limit)
    if bad:
        return {"ok": False, "reason": "cluster did not recover: %s" % bad}
    result = {"ok": True, "waited_s": round(waited, 1), "acknowledged_batches": len(load.acknowledged), "unknown_batches": len(load.unknown),
              "lost": 0, "incomplete": 0, "duplicated": 0, "unknown_but_stored": 0, "replicas_differ": False}
    sums = defaultdict(set)
    for node, ip in c.nodes.items():
        c.admin(ip, "SYSTEM SYNC REPLICA %s.events" % DB, timeout=limit)
        found = {}
        rows = c.admin(ip, "SELECT batch, count(), uniqExact(seq) FROM %s.events GROUP BY batch FORMAT TSV" % DB, timeout=limit, max_memory_usage=0)
        for line in rows.splitlines():
            batch, count, distinct = map(int, line.split("\t"))
            found[batch] = (count, distinct)
        sums[c.shard[node]].add(c.admin(ip, "SELECT count(), sum(cityHash64(*)) FROM %s.events FORMAT TSV" % DB, timeout=limit))
        for batches, acknowledged in ((load.acknowledged, True), (load.unknown, False)):
            for batch, (shard, rows_sent) in batches.items():
                if shard != c.shard[node]:
                    continue
                count, distinct = found.get(batch, (0, 0))
                if count == 0:
                    result["lost"] += acknowledged
                    continue
                result["unknown_but_stored"] += not acknowledged
                result["incomplete"] += distinct < rows_sent
                result["duplicated"] += count > distinct
    result["replicas_differ"] = any(len(s) > 1 for s in sums.values())
    result["ok"] = not (result["lost"] or result["incomplete"] or result["duplicated"] or result["replicas_differ"])
    return result


# ---------------------------------------------------------------- chaos

class Chaos:
    """Every fault has an undo that is safe to run at any time."""

    def __init__(self, c, args):
        self.c, self.a, self.active = c, args, []

    def sh(self, node, command, root=False, check=True):
        template = self.a.root_exec if root else self.a.exec
        if not template:
            raise SystemExit("ERROR: this scenario needs --root-exec")
        argv = shlex.split(template.format(ip=self.c.all_nodes[node], id=node))
        remote = argv[0].endswith("ssh")
        argv += ["sh", "-c", shlex.quote(command) if remote else command]
        r = subprocess.run(argv, capture_output=True, text=True, timeout=120)
        if check and r.returncode:
            raise RuntimeError("node %d: %s failed: %s" % (node, command, (r.stderr or r.stdout).strip()[-300:]))
        return r.stdout

    def engine(self, node, action, names, check=True):
        prefix = "export XDG_RUNTIME_DIR=/run/user/$(id -u); "
        wanted = [n.format(id=node) for n in names]
        self.sh(node, prefix + "%s %s %s" % (self.a.engine, action, " ".join(wanted)), check=check)

    def names(self, node, server=True, keeper=True):
        out = [self.a.server_name] if server and node in self.c.nodes else []
        return out + ([self.a.keeper_name] if keeper and node in self.a.keeper_ids else [])

    def begin(self, fault, nodes):
        for n in nodes:
            self.active.append((fault, n))
            if fault == "kill-server":
                self.engine(n, "kill --signal KILL", self.names(n, keeper=False))
            elif fault == "kill-keeper":
                self.engine(n, "kill --signal KILL", self.names(n, server=False))
            elif fault == "stop-node":
                self.engine(n, "stop -t 20", self.names(n))
            elif fault == "freeze-node":
                self.engine(n, "kill --signal STOP", self.names(n))
            elif fault == "partition":
                peers = ", ".join(ip for i, ip in self.c.all_nodes.items() if i != n)
                self.sh(n, "nft add table inet chload && nft 'add chain inet chload i { type filter hook input priority -300; }' && "
                           "nft 'add chain inet chload o { type filter hook output priority -300; }' && "
                           "nft 'add rule inet chload i ip saddr { %s } drop' && nft 'add rule inet chload o ip daddr { %s } drop'" % (peers, peers), root=True)
            elif fault == "slow-network":
                self.sh(n, "tc qdisc replace dev $(ip -o route get %s | sed 's/.* dev \\([^ ]*\\).*/\\1/') root netem delay 100ms 20ms loss 1%%" % self.peer(n), root=True)

    def peer(self, n):
        return next(ip for i, ip in self.c.all_nodes.items() if i != n)

    def heal(self):
        """Undoes every fault, retrying each one. Returns what is still broken."""
        problems = []
        while self.active:
            fault, n = self.active.pop()
            for attempt in range(3):
                error = self._undo(fault, n)
                if not error or not self._still_broken(fault, n):
                    break
                time.sleep(3)
            else:
                problems.append("node %d: %s could not be undone: %s" % (n, fault, error))
        for problem in problems:
            print("REPAIR BY HAND: %s" % problem, file=sys.stderr, flush=True)
        return problems

    def _still_broken(self, fault, n):
        """After an undo that reported an error, for example because the fault never took effect."""
        if fault in ("partition", "slow-network"):
            probe = "nft list table inet chload" if fault == "partition" else "tc qdisc show | grep netem"
            try:
                self.sh(n, probe, root=True)
                return True
            except (RuntimeError, subprocess.TimeoutExpired):
                return False
        if fault == "freeze-node":
            return True         # a stopped process still counts as running
        prefix = "export XDG_RUNTIME_DIR=/run/user/$(id -u); "
        names = self.names(n, server=fault != "kill-keeper", keeper=fault != "kill-server")
        try:
            states = self.sh(n, prefix + "%s inspect --format '{{.State.Status}}' %s" % (self.a.engine, " ".join(x.format(id=n) for x in names)))
        except (RuntimeError, subprocess.TimeoutExpired):
            return True
        return set(states.split()) != {"running"}

    def _undo(self, fault, n):
        try:
            if fault in ("kill-server", "kill-keeper", "stop-node"):
                self.engine(n, "start", self.names(n, server=fault != "kill-keeper", keeper=fault != "kill-server"))
            elif fault == "freeze-node":
                self.engine(n, "kill --signal CONT", self.names(n))
            elif fault == "partition":
                self.sh(n, "nft delete table inet chload", root=True)
            elif fault == "slow-network":
                self.sh(n, "tc qdisc del dev $(ip -o route get %s | sed 's/.* dev \\([^ ]*\\).*/\\1/') root" % self.peer(n), root=True)
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            return str(e)
        return None


SCENARIOS = {
    "kill-server": "SIGKILL to the server process",
    "kill-keeper": "SIGKILL to Keeper",
    "stop-node": "clean stop of server and Keeper",
    "freeze-node": "both processes frozen: connections stay open but nothing answers",
    "partition": "node cut off from the other nodes, clients still reach it (needs --root-exec)",
    "slow-network": "100 ms delay and 1% packet loss (needs --root-exec)",
    "quorum-loss": "two nodes of three stopped: writes must fail, nothing may be lost (needs --allow-outage)",
}


def chaos(c, args):
    names = args.scenarios.split(",") if args.scenarios else ["kill-server", "kill-keeper", "stop-node", "freeze-node"] + (["partition", "slow-network"] if args.root_exec else [])
    unknown = set(names) - set(SCENARIOS)
    if unknown:
        sys.exit("ERROR: unknown scenario(s) %s. Available:\n%s" % (", ".join(unknown), "\n".join("  %-13s %s" % kv for kv in SCENARIOS.items())))
    if not args.yes_break_things:
        sys.exit("This stops and disturbs nodes of the cluster at %s.\nRepeat with --yes-break-things if that is intended." % ", ".join(c.nodes.values()))
    if "quorum-loss" in names and not args.allow_outage:
        sys.exit("ERROR: quorum-loss stops all writes for every application. Add --allow-outage")
    keeper_rows = c.any_admin("SELECT DISTINCT host FROM system.zookeeper_connection FORMAT TSV")
    args.keeper_ids = {int(i) for i in args.keepers.split(",")} if args.keepers else set(list(c.all_nodes)[:3 if len(c.all_nodes) >= 3 else 1])
    if not keeper_rows:
        sys.exit("ERROR: the cluster has no Keeper connection")
    replicas = min(Counter(c.shard.values()).values())
    if replicas < 2 or len(args.keeper_ids) < 3:
        print("NOTE: this layout has no redundancy for some faults; outages are expected.")
    bad, _ = c.wait_healthy(10)
    if bad:
        sys.exit("ERROR: the cluster is not healthy, not adding faults: %s" % bad)

    faults = Chaos(c, args)
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    results, writes = [], ["insert", "small insert"]
    c.any_admin("TRUNCATE TABLE %s.events SYNC" % DB)
    targets = list(c.nodes)
    try:
        for index, name in enumerate(names):
            keepers = [n for n in targets if n in args.keeper_ids]
            pool = keepers if name in ("kill-keeper", "quorum-loss") else targets
            nodes = pool[:2] if name == "quorum-loss" else [pool[index % len(pool)]]
            print("\n== %s on node %s: %s" % (name, ", ".join(map(str, nodes)), SCENARIOS[name]), flush=True)
            load = Load(c, args)
            load.start()
            time.sleep(args.before)
            begin, failure = time.time(), None
            try:
                faults.begin("stop-node" if name == "quorum-loss" else name, nodes)
                time.sleep(args.fault)
            except (RuntimeError, subprocess.TimeoutExpired) as e:
                failure = "the fault could not be started: %s" % e
                print(failure, flush=True)
            finally:
                problems = faults.heal()
            healed = time.time()
            bad, recovery = c.wait_healthy(args.recovery)
            time.sleep(args.before)
            load.finish()
            check = verify(c, load, args.recovery)
            r = load.report()
            r.update(scenario=name, nodes=nodes, integrity=check, heal_problems=problems, fault_error=failure,
                     recovery_s=round(recovery, 1), write_gap_s=round(load.longest_gap(writes, begin, healed + recovery), 1),
                     read_gap_s=round(load.longest_gap(list(QUERIES), begin, healed + recovery), 1))
            r["passed"] = bool(check["ok"] and not bad and not problems and not failure and (name == "quorum-loss" or max(r["write_gap_s"], r["read_gap_s"]) <= args.max_gap))
            results.append(r)
            print_report(r)
            print("write gap %.1f s, read gap %.1f s, all replicas healthy %.1f s after the fault ended" % (r["write_gap_s"], r["read_gap_s"], r["recovery_s"]))
            print("integrity: %s" % check)
            print("PASSED" if r["passed"] else "FAILED", flush=True)
            if bad:
                print("The cluster did not recover, stopping: %s" % bad)
                break
    except KeyboardInterrupt:
        print("\nInterrupted, undoing the fault...")
        faults.heal()
        raise
    save(args, {"chaos": results})
    failed = [r["scenario"] for r in results if not r["passed"]]
    print("\n%d of %d scenarios passed%s" % (len(results) - len(failed), len(names), ": failed " + ", ".join(failed) if failed else ""))
    return 1 if failed or len(results) < len(names) else 0


# ---------------------------------------------------------------- commands

def run(c, args):
    since = int(time.time())
    c.any_admin("TRUNCATE TABLE %s.events SYNC" % DB)
    load = Load(c, args)
    print("Running for %d s: %d writers x %d rows, %d small writers x 10 rows, %d readers" % (args.duration, args.writers, args.batch, args.small_writers, args.readers), flush=True)
    load.start()
    try:
        time.sleep(args.duration)
    finally:
        load.finish()
    r = load.report()
    r["servers"], r["integrity"] = server_stats(c, since), verify(c, load)
    print_report(r)
    for node, stats in r["servers"].items():
        print("%s: %s" % (node, stats))
    print("integrity: %s" % r["integrity"])
    save(args, {"run": r})
    failed = [] if r["integrity"]["ok"] else ["integrity"]
    failed += ["errors"] if sum(r["errors"].values()) > args.max_errors else []
    failed += ["%s p95" % n for n in QUERIES if r["operations"].get(n, {}).get("p95_ms", 0) > args.p95 > 0 and n != "heavy"]
    print("FAILED: " + ", ".join(failed) if failed else "PASSED")
    return 1 if failed else 0


def ramp(c, args):
    steps, best, readers = [], None, 1
    print("Readers double until p95 of 'point' and 'range' exceeds %d ms or queries fail. %d s per step." % (args.p95, args.duration))
    while readers <= args.max_readers:
        load = Load(c, args, readers)
        load.start()
        time.sleep(args.duration)
        load.finish()
        r = load.report()
        qps = sum(o["per_second"] for n, o in r["operations"].items() if n in QUERIES)
        p95 = max((r["operations"].get(n, {}).get("p95_ms", 0) for n in ("point", "range")))
        good = p95 <= args.p95 and not r["errors"]
        print("%4d readers: %8.1f queries/s, p95 %8.1f ms, %8d rows/s written, errors %s" % (readers, qps, p95, r["rows_per_second"], r["errors"] or "none"), flush=True)
        steps.append({"readers": readers, "qps": round(qps, 1), "p95_ms": p95, "errors": r["errors"], "ok": good})
        if not good:
            break
        best = steps[-1]
        readers *= 2
    save(args, {"ramp": steps})
    print("Capacity within the target: %s" % ("%(readers)d readers, %(qps)s queries/s" % best if best else "none"))
    return 0 if best else 1


def save(args, data):
    if args.report:
        pathlib.Path(args.report).write_text(json.dumps(data, indent=2))
        print("Report: %s" % args.report)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=("setup", "run", "ramp", "chaos", "clean"))
    ap.add_argument("--project", default=str(ROOT), help="directory with cluster.env (or .env) and secrets.env")
    ap.add_argument("--duration", type=int, default=60, help="seconds (ramp: per step)")
    ap.add_argument("--writers", type=int, default=2)
    ap.add_argument("--batch", type=int, default=10000, help="rows per INSERT")
    ap.add_argument("--small-writers", type=int, default=4, help="clients that INSERT 10 rows at a time")
    ap.add_argument("--readers", type=int, default=6)
    ap.add_argument("--timeout", type=int, default=15, help="client timeout in seconds")
    ap.add_argument("--p95", type=int, default=1000, help="latency target for point and range queries in ms, 0 = none")
    ap.add_argument("--max-errors", type=int, default=0)
    ap.add_argument("--max-readers", type=int, default=128)
    ap.add_argument("--report", help="write the results as JSON")
    g = ap.add_argument_group("chaos")
    g.add_argument("--scenarios", help="comma separated: " + ", ".join(SCENARIOS))
    g.add_argument("--exec", default="", help="command prefix that runs a shell as the service user on a node, with {ip} and {id}")
    g.add_argument("--root-exec", default="", help="the same as root, for network faults")
    g.add_argument("--engine", default="podman")
    g.add_argument("--server-name", default="clickhouse-server")
    g.add_argument("--keeper-name", default="clickhouse-keeper")
    g.add_argument("--keepers", help="node ids that run Keeper, default: the first three")
    g.add_argument("--before", type=int, default=5, help="seconds of load before and after the fault")
    g.add_argument("--fault", type=int, default=20, help="seconds the fault lasts")
    g.add_argument("--recovery", type=int, default=180, help="seconds until all replicas must be healthy again")
    g.add_argument("--max-gap", type=float, default=20, help="longest acceptable time without a successful write or read")
    g.add_argument("--allow-outage", action="store_true")
    g.add_argument("--yes-break-things", action="store_true")
    args = ap.parse_args()
    if args.command == "chaos" and not args.exec:
        ap.error("chaos needs --exec, for example --exec 'ssh {ip} sudo -iu clickhouse'")
    c = Cluster(args.project)
    try:
        return {"setup": setup, "run": run, "ramp": ramp, "chaos": chaos, "clean": clean}[args.command](c, args) or 0
    except (Unreachable, QueryError, RuntimeError) as e:
        print("ERROR: %s" % e, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
