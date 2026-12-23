# Load and chaos tests

`loadtest/chload.py` measures how much the cluster can handle, breaks parts of it on purpose, and proves that no confirmed data was lost. Python 3.9 or newer, no packages, no network access except to the cluster.

| Tool | Use it for |
|---|---|
| **`chload.py`** | Mixed load on the whole cluster, failures, data integrity |
| `clickhouse-benchmark` (inside the server image) | Repeating **your own** queries against one node |

> Run `chaos` on a test cluster, or on a production cluster before it goes live. It stops real nodes. `run` and `ramp` also slow down everybody else.

## Quick start
Run it from a machine in `ADMIN_CIDR`, outside the nodes, with `cluster.env` and `secrets.env` in the project directory (or `--project DIR`).
```bash
./loadtest/chload.py setup                 # database and user "chload"
./loadtest/chload.py run --duration 60
./loadtest/chload.py ramp --duration 15
./loadtest/chload.py clean                 # removes everything again
```

## Load
| Client | Default | Sends |
|---|---|---|
| Writers | 2 | INSERTs of 10,000 rows (`--batch`) |
| Small writers | 4 | INSERTs of 10 rows, batched by the server |
| Readers | 6 | 60% single user, 30% last ten minutes, 10% scan of the whole table |

`run` fails when data is missing, when more than `--max-errors` errors occur, or when the 95th percentile of the first two query types is above `--p95` (default 1000 ms).

`ramp` doubles the readers until the target is missed. The last good step is the capacity **for these queries**. Plan for at most half of it, so that two nodes can carry the load of three.

How to read the result:

| Observation | Meaning |
|---|---|
| p50 fine, p99 of INSERTs high | Disk or network stalls. Compare with `node_pressure` or `iostat -x 5` |
| `TOO_MANY_SIMULTANEOUS_QUERIES` | The user limit was reached, as intended |
| `MEMORY_LIMIT_EXCEEDED` | Too many heavy queries at once, see [SIZING.md](SIZING.md#6-when-to-deviate) |
| `max_parts_in_partition` rises with every run | Merges do not keep up |

The generator itself needs CPU. For more than about 1000 queries per second, start several copies on different machines.

## Chaos
```bash
./loadtest/chload.py chaos \
    --exec 'ssh {ip} sudo -iu clickhouse' \
    --root-exec 'ssh {ip} sudo' \
    --yes-break-things --report chaos.json
```
`--exec` runs commands as the service user, `--root-exec` as root for the network faults. `{ip}` and `{id}` are replaced.

| Scenario | What happens | Default |
|---|---|---|
| `kill-server` | SIGKILL to ClickHouse | yes |
| `kill-keeper` | SIGKILL to Keeper | yes |
| `stop-node` | Clean stop of both | yes |
| `freeze-node` | Both processes stop answering, connections stay open | yes |
| `partition` | The node loses the other nodes, but clients still reach it | with `--root-exec` |
| `slow-network` | 100 ms delay, 1% packet loss | with `--root-exec` |
| `quorum-loss` | Two of three nodes stopped, all writes fail | only with `--allow-outage` |

Each scenario runs load, starts the fault, keeps it for `--fault` seconds (20), undoes it, waits until all replicas are healthy, and then checks the data. `restart: always` may bring a killed container back before the undo step; that is part of the test.

**Passed** means all of these:
1. Every confirmed INSERT exists completely and exactly once **on every replica** of its shard.
2. All replicas of a shard have identical data.
3. The longest pause without a successful write or read was at most `--max-gap` seconds.
4. All nodes were healthy again within `--recovery` seconds.

`unknown_batches` are INSERTs without an answer. They may or may not be stored, but never partially. This is the reason why applications must be able to repeat an INSERT.

If the tool is interrupted, it undoes the fault first. If that fails, it prints `REPAIR BY HAND` with the node and command. Check with `healthcheck.sh` on every node. After a `kill -9` of the tool itself, undo by hand:
```bash
podman kill --signal CONT clickhouse-server clickhouse-keeper     # freeze-node
systemctl --user restart clickhouse-cluster                       # stopped or killed
sudo nft delete table inet chload                                 # partition
sudo tc qdisc del dev <interface> root                            # slow-network
```

## Our results
Three nodes with rootless Podman (Ubuntu 24.04, Debian 12, Rocky Linux 9) and ClickHouse 26.8.73.10. All three shared **one busy computer**, so the times are worse than on real machines. Use them to compare scenarios, not to plan capacity. Measure your own.

| Scenario | Longest pause: writes | reads | Healthy again after | Confirmed rows lost |
|---|---|---|---|---|
| `kill-server` | 0.1 s | 0.0 s | 6 s | 0 |
| `kill-keeper` | 0.1 s | 0.2 s | 0 s | 0 |
| `stop-node` | 0.2 s | 0.1 s | 6 s | 0 |
| `freeze-node`, Keeper is a follower | 0.4 s | 0.1 s | 3 s | 0 |
| `freeze-node`, Keeper is the leader | 7.3 s | 0.2 s | 7 s | 0 |
| `partition` | 0.2 to 6.4 s | 0.1 s | 2 s | 0 |
| `slow-network` | 0.2 s | 0.1 s | 4 s | 0 |
| `quorum-loss` (two nodes stopped) | The whole time, as expected | 0.0 s | 7 s | 0 |

A pause of about 7 s means that Keeper elects a new leader. Tests with the first version of this configuration found two real faults: a frozen machine stopped all writes for 30 s, and a slow network stopped replication for good. Both are fixed, see [TROUBLESHOOTING.md](TROUBLESHOOTING.md#problems-we-had-while-building-and-testing-this-setup).

Load with 10,000 rows per INSERT: about 120,000 rows per second together with 440 queries per second, no errors. `ramp`: best throughput with 4 readers. With 16 readers p95 was 0.5 s, with 32 it was above 1 s. More clients did not bring more throughput.

