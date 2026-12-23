---
name: clickhouse-test
description: Run load tests and failure (chaos) tests against this ClickHouse cluster and interpret the results. Use before going live, after changing the machine size, after upgrades, or to find out how many queries the cluster can handle.
---

# Load and chaos tests

Reference: `docs/LOADTEST.md`.

1. **Ask first**, always: is this a test cluster, or production before its first use? The load slows down other users, and `chaos` stops nodes.
2. All nodes healthy and a recent backup exists.
3. ```bash
   ./loadtest/chload.py setup
   ./loadtest/chload.py run --duration 60 --report run.json
   ./loadtest/chload.py ramp --duration 15 --report ramp.json
   ```
4. Only with explicit permission for this cluster: `chaos` as in the document. `quorum-loss` needs a separate permission.
5. `./loadtest/chload.py clean`, then `healthcheck.sh` on every node.
6. Report: throughput, p95 and p99, the longest write and read pause, recovery time, integrity. Any `lost`, `incomplete`, `duplicated` or `replicas_differ` is a serious finding: keep the JSON, do not repeat the test to get a better result.
