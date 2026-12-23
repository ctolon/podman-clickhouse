# Configuration generator

`generator/chgen.py` writes a complete, deployable project directory for every node, for any machine size and any number of shards and replicas. It needs only Python 3.9 or newer: no packages, no network. How the values are calculated is explained in [SIZING.md](SIZING.md).

| Tool | Use it when |
|---|---|
| The files in this repository | Three nodes with 12 GB, 4 CPU, 500 GB |
| **Generator** | Any other size or layout, installed by hand or with your own tools |
| [Ansible](../ansible/README.md) | Same calculations, plus installing and operating the machines |

## Quick start
```bash
# look at the numbers first
./generator/chgen.py plan --shards 1 --replicas 3 --ram-gb 32 --cpus 8 --disk-gb 1000

# write the files
./generator/chgen.py render --shards 1 --replicas 3 --ram-gb 32 --cpus 8 --disk-gb 1000 \
    --ips 10.0.0.11,10.0.0.12,10.0.0.13 --langfuse --out build
```

## Specification file
For anything beyond equal machines, use a JSON file: `chgen.py render --spec cluster.json --out build`. Options on the command line override it. Examples: [`generator/examples/`](../generator/examples/).

| Field | Meaning | Default |
|---|---|---|
| `shards`, `replicas` | Number of shards, and replicas **per shard** | 1, 3 |
| `ram_gb` or `ram_mb` | Nominal RAM, or the exact value from `free -m` | required |
| `cpus`, `disk_gb` | CPUs, size of the data disk | required |
| `nodes` | List with `ip`, and optionally `id`, `shard`, and any size field that differs | `10.0.0.11` and up |
| `keepers` | Number of Keepers on the ClickHouse nodes: 1, 3 or 5 | 3, or 1 below three nodes |
| `keeper_nodes` | Separate Keeper machines, same fields as `nodes` | none |
| `langfuse` | Add the Langfuse user, profile and cluster alias | `false` |
| `server_mem_mb`, `keeper_mem_mb`, `insert_quorum` | Override a calculated value | calculated |
| `registry` | Image registry, for a mirror | `docker.io` |
| `selinux` | Add volume labels (RHEL family) | `false` |
| `env` | Any value of `cluster.env`: networks, S3, `DATA_ROOT`, `BACKUP_NODE_ID` | as in `cluster.env.example` |

Node IDs are permanent, like in [Ansible](../ansible/README.md): they are the replica name and the Keeper ID. Give them explicitly if you may remove nodes later.

## Install the result
```bash
./scripts/gen-secrets.sh                              # once, in the repository
for i in 1 2 3; do cp secrets.env build/node-$i/; done
```
Copy `build/node-<id>` to the matching machine as `/home/clickhouse/clickhouse-podman`. Then follow the [installation guide](INSTALLATION.md) from section 4.3: `host-setup.sh` (Ubuntu), `deploy.sh <id>` on every node, `init-db.sh` and `smoke-test.sh` on one.

`host-setup.sh` supports Ubuntu 24.04 only. On other distributions prepare the machines with Ansible.

## Changing a cluster later
Keep the specification file under version control. Change it, run `render` again into the same directory, compare with `diff -r`, and deploy node by node. Do not edit the generated files: they are overwritten. Permanent changes belong in `clickhouse/`, `keeper/` or `compose.yml` of this repository, from where the generator takes them. XML files you add there are copied too.

## What it refuses

| Request | Reason |
|---|---|
| 2 or 4 Keepers | No additional fault tolerance |
| `insert_quorum` above the number of replicas | Every INSERT would fail |
| Langfuse with several shards | Not supported by Langfuse |
| Less than 2 GB for the server or 1 GB for the OS | Unstable |
| Duplicate addresses or IDs, unknown fields | Typing errors |

It warns about one Keeper, one or two replicas, and sharding.

## Tests
```bash
./generator/test_chgen.py
```
They check hand-calculated values for two machines, more than 20,000 combinations (memory adds up, limits are ordered, merge thresholds are valid, disk reserves fit), 40 layouts, and that every generated file contains the planned values. They also check that the 12 GB result is identical to the files in this repository, so **after editing `clickhouse/`, `keeper/` or `compose.yml`, run them**.
