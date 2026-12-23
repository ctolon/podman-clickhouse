# Sizing: how every resource value is calculated

All calculations live in one place, [`generator/chgen.py`](../generator/chgen.py). The generator and Ansible both use it, and `generator/test_chgen.py` checks it over more than 20,000 combinations of machine sizes and layouts. This document explains the formulas, so that you can check a result or decide when to deviate.

```bash
./generator/chgen.py plan --ram-gb 32 --cpus 8 --disk-gb 1000      # print the values for your machine
```

Units: 1 GiB = 1024 MiB. ClickHouse XML files take bytes.

## 1. Memory

### 1.1 Usable RAM
The kernel and firmware keep about 2.8% of the nominal RAM.
```
usable MiB = nominal GB x 1024 x 0.972          12 GB -> 11943 MiB
```
Ansible skips this step and uses the value the machine reports (`free -m`, column "total").

### 1.2 Splitting the machine

| Part | Formula | 12 GB | Reason |
|---|---|---|---|
| Keeper container | 17% of usable, rounded to 256 MiB, at least 1536, at most 4096 | 2048 | Below about 1 GB Keeper refused writes in our tests. More than 4 GB is not useful |
| Operating system | 9.5% of usable, at least 1024, at most 16384 | 1135 | Kernel, page cache, Podman, monitoring |
| Server container | the rest, rounded **down** to 256 MiB | 8704 | |

A node without Keeper gives that part to the server. The remainder of the rounding goes to the OS (12 GB: 1191 MiB in total). Minimum: 2048 MiB for the server.

### 1.3 Inside the server container
```
max_server_memory_usage (L) = container x 14/17 (82%)          8704 MiB -> 7168 MiB = 7 GiB
```
The other 18% cover memory ClickHouse does not track exactly (allocator, thread stacks, the binary) and page cache. If L were equal to the container limit, the kernel would kill the server instead of ClickHouse rejecting one query.

| Setting | Share of L | 12 GB | Reason |
|---|---|---|---|
| Application, per query | 3/7 | 3 GiB | Two large queries fit at the same time |
| Application, per user | 4/7 | 4 GiB | One workload cannot take everything |
| Application, spill to disk | half of per query | 1.5 GiB | Merging the spilled data needs memory again |
| `admin`, per query / per user | 4/7, 6/7 | 4, 6 GiB | Maintenance and restores |
| `admin`, spill | 2/7 | 2 GiB | |
| Merges and mutations, soft limit | 5/14 | 2.5 GiB | New merges wait above this |
| Mark cache | 1/14, at most 5 GiB | 512 MiB | Most useful cache for reads |
| Primary index cache | 1/28 | 256 MiB | |
| Skip index marks, text postings, vector index | 1/56 each | 128 MiB | Their defaults (2 to 5 GiB) are too large for small machines |
| Text tokens, text header, Parquet metadata | 1/112 each | 64 MiB | |

The caches are limits, not reservations. Together they stay below 20% of L.

**The limits overlap on purpose.** `app_rw`, `app_ro` and `langfuse` may each use 4/7, which is more than L in total. All three rarely peak at once, and if they do, ClickHouse cancels the query that exceeds its share most. If you need a hard guarantee, lower per user so that the sum of all users plus merges stays below L.

### 1.4 Inside the Keeper container
| Setting | Share of the container | 2048 MiB |
|---|---|---|
| `max_memory_usage_soft_limit` | 3/4 | 1536 MiB |
| `latest_logs_cache_size_threshold` | 1/8 | 256 MiB |

## 2. CPU

| Setting | Formula | 4 CPU | Reason |
|---|---|---|---|
| `max_threads` | CPUs | 4 | One query may use the whole machine when it is alone |
| Large merges at once (M) | CPUs, 2 to 16 | 4 | One merge uses about one CPU |
| Merge slots (S) | 2 x M, at least 28 | 28 | See below |
| `background_pool_size` | S | 28 | One thread per slot |
| Merge ratio | always 1 | 1 | See below |
| Free slots for large merges and mutations | S - M | 24 | At most about M large merges at once |
| Free slots for `OPTIMIZE ... PARTITION` | S - M/2 | 26 | |
| `background_fetches_pool_size` | CPUs, 4 to 16 | 4 | Parallel downloads from other replicas |
| Load factor (F) | CPUs / 4, 1 to 4 | 1 | |
| Concurrent queries: total | 150 x F | 150 | Higher than the sum of the users |
| ... `langfuse` / `app_rw` / `app_ro` | 60 / 40 / 30 x F | 60 / 40 / 30 | |
| `max_thread_pool_size` | 2000 x F | 2000 | |

**Why at least 25 slots.** ClickHouse checks a table with a `PROJECTION` against its built-in thresholds (20 and 25 free slots) and ignores the values configured here. With fewer slots, `CREATE TABLE` fails with `number_of_free_entries_in_pool_to_execute_mutation`. The Langfuse schema contains such a table. More slots do not mean more large merges: the free-slot limits keep those at M.

**Why one thread per slot.** ClickHouse uses 2 slots per thread by default, and one might think of 4 threads x 7 on a small machine. **Do not do that.** When a node has fallen behind, a merge may wait for smaller merges inside it. If those have a slot but no thread, everybody waits for everybody: the replication queue of the table stops until a restart, also without load. We reproduced this with 2 threads x 14 after a short network problem (`ReplicatedMergeTreeQueue`, 26.8.73). With ratio 1 every merge that has a slot also runs.

## 3. Disk

| Setting | Formula | 500 GB | Reason |
|---|---|---|---|
| `keep_free_space_bytes` | 10%, at most 200 GiB | 50 GiB | ClickHouse stops writing before the disk is full |
| Largest merge | 16%, at most 150 GiB | 80 GiB | A merge needs its own size again as free space |
| Temporary data | 12% | 60 GiB | Sorting and grouping that spill |

Together they are at most 38% of the disk. Alerts fire at 75% and 85% usage, so plan with **at most 70%** stored data.

### How much disk do I need?
```
disk = rows per day x compressed bytes per row x days kept / 0.7
```
Every replica stores all data of its shard. Replicas do not add capacity, only shards do. Measure the compressed size with real data instead of guessing:
```sql
SELECT table, sum(data_compressed_bytes) / sum(rows) AS bytes_per_row
FROM system.parts WHERE active AND database = 'app' GROUP BY table;
```
Example: 50 million rows per day x 40 bytes x 365 days / 0.7 = 1043 GB per replica.

For Langfuse the prompts and responses dominate. Measure after a week of normal use.

Less data is better than more disk: [COMPRESSION.md](COMPRESSION.md).

## 4. Replicas, quorum and Keeper

| Replicas per shard | `insert_quorum` | Failures survived for writes | Confirmed copies |
|---|---|---|---|
| 1 | off | 0 | 1 |
| 2 | off | 1 | 1 |
| 3 | 2 | 1 | 2 |
| 5 | 2 | 3 (if Keeper survives) | 2 |

Two replicas with quorum 2 would stop all writes when one is down, so it is off there.

| Keepers | Failures survived |
|---|---|
| 1 | 0 |
| 3 | 1 |
| 5 | 2 |

An even number adds no tolerance: 4 Keepers survive one failure, like 3. On several shards the generator puts the Keepers on different shards.

## 5. Replicas or shards?

| Situation | Do |
|---|---|
| Queries are slow, one machine has free capacity | Fix the queries and `ORDER BY` first |
| Too many parallel queries | Add replicas and distribute the clients |
| CPU, RAM or disk of one machine is not enough | Larger machines, up to about 64 CPUs and 256 GB |
| Data does not fit on one large machine | Add shards |
| Langfuse | One shard only |

Shards are the last step, because they cost something in every query and every table:

- Data is stored in `ReplicatedMergeTree` tables, and the applications use a `Distributed` table on top:
  ```sql
  CREATE TABLE app.events_local (ts DateTime, user_id UInt64, payload String)
  ENGINE = ReplicatedMergeTree PARTITION BY toYYYYMM(ts) ORDER BY (user_id, ts);
  CREATE TABLE app.events AS app.events_local
  ENGINE = Distributed(ch_cluster, app, events_local, cityHash64(user_id));
  ```
- Use a sharding key with many evenly distributed values that your JOINs and `GROUP BY` also use.
- ClickHouse does not move existing data when you add a shard.

## 6. When to deviate

| Observation | Change |
|---|---|
| `MEMORY_LIMIT_EXCEEDED (for query)` for a legitimate query | Raise per query and per user for that profile, keep per user below L |
| `ClickHouseMemoryHigh` fires repeatedly | More RAM. Before that, lower the concurrency |
| Page cache under 1 GB and many disk reads | Lower L, or add RAM |
| Merges cannot keep up (`ClickHouseTooManyParts`) | Larger INSERT batches. Then more CPU or a faster disk |
| Keeper memory above 70% of its limit | `keeper_mem_mb`, and look for tables with too many parts or partitions |

Change values through the specification or the Ansible variables where they exist (`server_mem_mb`, `keeper_mem_mb`, `insert_quorum`), otherwise in the XML files. After every change of the machine: `chgen.py plan`, deploy one node, `smoke-test.sh`, then the next.

These formulas are starting points that keep the machine stable. They were not derived from your workload, and only the small sizes ran on real containers. Confirm them with a load test.

## 7. Worked example: 64 GB, 16 CPU, 2 TB

| Step | Calculation | Result |
|---|---|---|
| Usable | 64 x 1024 x 0.972 | 63700 MiB |
| Keeper | 17% = 10829, at most 4096 | 4096 MiB |
| OS | 9.5% | 6052 MiB |
| Server container | 63700 - 4096 - 6052 = 53552, down to 256 | 53504 MiB |
| L | 53504 x 14 / 17 | 44062 MiB |
| Per query / per user / spill | 3/7, 4/7, 3/14 of L | 18883 / 25178 / 9441 MiB |
| M, S, threads, ratio | 16, max(28, 2 x 16), S, 1 | 16, 32, 32, 1 |
| Free slots: large merges / optimize | 32 - 16, 32 - 8 | 16 / 24 |
| Queries | F = 4: 150 x 4 | 600 |
| Disk (2000 GB) | 10% capped, 16% capped, 12% | 200 / 150 / 240 GiB |
