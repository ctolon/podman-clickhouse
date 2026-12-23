---
name: clickhouse-size
description: Calculate memory, CPU, disk, shard and replica settings for this ClickHouse cluster, or judge whether the machines are large enough. Use for new hardware, more RAM or CPU, more nodes, disk growth, memory errors, or questions about why a limit has its value.
---

# Sizing

Never calculate by hand and never change a single memory value. `generator/chgen.py` is the only source.

1. Collect facts. On each node: `free -m`, `nproc`, `df -h $DATA_ROOT`. From the user: rows per day, days to keep, parallel queries, Langfuse yes or no, how many failures to survive.
2. Calculate:
   ```bash
   ./generator/chgen.py plan --shards 1 --replicas 3 --ram-gb <n> --cpus <n> --disk-gb <n> [--langfuse]
   ```
3. Disk: measure bytes per row with the query in `docs/SIZING.md`, section 3, and use the formula there. Replicas add no capacity.
4. Replicas or shards: `docs/SIZING.md`, section 5. Recommend shards only when the data does not fit on one large machine.
5. Explain the result with the formulas in `docs/SIZING.md`. Mention warnings of the tool.
6. To apply it: `docs/GENERATOR.md` or Ansible, then the skill `clickhouse-change`. Changing the number of shards of an existing cluster is a migration, not a setting: discuss it with the user.
7. With Langfuse, give the new value of `CLICKHOUSE_MAX_BYTES_BEFORE_EXTERNAL_GROUP_BY` (application spill, in bytes).
