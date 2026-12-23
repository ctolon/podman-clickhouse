# Ansible

Installs, changes and upgrades the cluster from one machine. It works for any number of nodes and any machine size: RAM, CPUs and disk are read from each machine and the settings are calculated by [`generator/chgen.py`](../docs/SIZING.md). A 12 GB, 4 CPU, 500 GB node gets exactly the files in this repository.

## Requirements

| | |
|---|---|
| Control machine | Linux or macOS, Python 3.11 or newer, SSH access to all nodes |
| Nodes | systemd, cgroup v2, x86_64 or aarch64, Podman 4.3 or newer, Python 3.9 or newer, a user with sudo |
| Machine size | At least 6 GB RAM for server + Keeper, 20 GB data disk |
| Backup storage | An S3 compatible storage that **already exists**, see [below](#backup-storage) |

| Distribution | Firewall | Status |
|---|---|---|
| Ubuntu 24.04 | ufw | See [Tested](#tested) |
| Debian 12 | ufw | See [Tested](#tested) |
| Rocky, Alma, RHEL 9 | firewalld, SELinux labels | See [Tested](#tested) |
| Ubuntu 26.04, Debian 13, RHEL 10, Fedora | as above | Should work, not tested |
| openSUSE Leap 16, Tumbleweed, Arch | firewalld | Should work, not tested |

Ubuntu 22.04 and RHEL 8 are too old.

## Backup storage
Ansible expects a running S3 storage, for example RustFS on its own machine. Never put it on a ClickHouse node: losing that node would also lose the backups. Before the first run:
1. The nodes reach `ch_s3_host`.
2. `S3_ACCESS_KEY` and `S3_SECRET_KEY` in `secrets.env` are the keys of that storage. `gen-secrets.sh` creates random ones: replace them if the storage already has keys.
3. The bucket and the 35-day retention rule exist. With `cluster.env` and `secrets.env` in the repository, `./rustfs/init-bucket.sh` creates both.

To install RustFS itself, see [INSTALLATION.md](../docs/INSTALLATION.md#42-backup-machine).

## Install

```bash
# 1. control machine
pipx install ansible-core
cd ansible
ansible-galaxy collection install -r requirements.yml

# 2. inventory and settings
cp inventory/hosts.example.yml inventory/hosts.yml
cp inventory/group_vars/all.example.yml inventory/group_vars/all.yml
#    edit both files

# 3. secrets, once
../scripts/gen-secrets.sh
ansible-vault encrypt ../secrets.env      # optional; then add --ask-vault-pass to every command

# 4. mount the data disk at ch_data_root on every node (docs/HOST.md), then:
ansible all -m ping
ansible-playbook site.yml

# 5. first backup, on the node ch_backup_node_id, as the service user; then check everything
ssh <backup node> sudo -iu clickhouse ./clickhouse-podman/scripts/backup.sh full
ansible-playbook verify.yml
```
Add `-K` if sudo asks for a password. No reboot is needed.

**`node_id` is permanent.** It is the replica name and the Keeper ID. Never renumber nodes and never reuse the ID of a removed node for a different purpose.

## Playbooks

| Playbook | Does |
|---|---|
| `site.yml` | Everything: packages, limits, kernel, firewall, ClickHouse, databases |
| `site.yml --tags cluster` | Only configuration and containers |
| `verify.yml` | Health check on every node, smoke test on one |
| `preview.yml` | Renders all files into `ansible/preview/`, contacts no machine |

`site.yml` can be run at any time. A node is restarted only if its configuration changed, one node at a time, and only while **all other nodes are healthy**. If one is not, the run waits up to 10 minutes and then stops without touching the next node.

## Common changes

| Change | How |
|---|---|
| Any setting | Edit `clickhouse/`, `keeper/` or `group_vars/all.yml`, run `site.yml --tags cluster` |
| Upgrade ClickHouse | Read [UPGRADE.md](../docs/UPGRADE.md), take a backup, change `ch_version`, run `site.yml --tags cluster` |
| New machine size | Resize **one** VM, run `site.yml`, wait for `verify.yml`, continue with the next |
| Add a replica | Add the host to `clickhouse` with a new `node_id`, run `site.yml`. It copies the data by itself |
| Remove a replica | See below |
| Replace a broken VM | [OPERATIONS.md](../docs/OPERATIONS.md#replacing-a-vm) steps 1 and 2, then `site.yml --limit <host>` with the same `node_id` and IP. Without `--limit`, other nodes with pending changes would wait for the missing one |
| Rotate passwords | [USERS.md](../docs/USERS.md), then `site.yml --tags cluster` |
| No Langfuse | `ch_langfuse_enabled: false` ([WITHOUT_LANGFUSE.md](../docs/WITHOUT_LANGFUSE.md)) |
| Restricted network | `ch_image_registry`, `ch_pip_index_url`, and a mirror for the OS packages |

**Remove a replica** (example: `replica-4`): stop it (`systemctl --user stop clickhouse-cluster`), wait a minute, delete it from the inventory, run `site.yml`, then as `admin` on a remaining node:
```sql
SYSTEM DROP REPLICA 'replica-4';
SYSTEM DROP DATABASE REPLICA '01|replica-4' FROM DATABASE app;
SYSTEM DROP DATABASE REPLICA '01|replica-4' FROM DATABASE langfuse;   -- with Langfuse
```

**Do not change the `keeper` group of a running cluster** by just editing the inventory. Going from 3 to 5 or moving a Keeper changes the Raft membership and must be done one server at a time ([ClickHouse documentation](https://clickhouse.com/docs/guides/sre/keeper/clickhouse-keeper)). Take a backup first.

## Layouts

| Layout | Inventory |
|---|---|
| 1 node, for development | One host in `clickhouse` and `keeper`. No redundancy |
| 2 replicas | Two hosts in `clickhouse`, plus a third small machine (2 CPU, 4 GB) in `keeper` |
| 3 replicas (default) | Three hosts in both groups |
| 5 replicas | Five hosts in `clickhouse`, three of them in `keeper` |
| Separate Keepers | Different hosts in `clickhouse` and `keeper` |
| Shards | `shard: 1`, `shard: 2` on the `clickhouse` hosts, the same number in each. Without Langfuse only |

With one or two replicas `insert_quorum` is off, because a quorum of 2 would stop all writes when one node fails. Then only one copy is guaranteed when an INSERT returns.

## Variables
`inventory/group_vars/all.example.yml` lists all of them with explanations. Defaults are in `roles/common/defaults/main.yml`. Set a variable on a single host in `hosts.yml` to override it there, for example `ch_server_mem_mb`.

The firewall roles only add rules. After changing a network, delete the old rule yourself.

## Tested
On a cluster of one Ubuntu 24.04, one Debian 12 and one Rocky Linux 9 machine with different sizes (12 GB and 4 CPU, 8 GB and 2 CPU, 16 GB and 8 CPU):

| Test | Result |
|---|---|
| Installation from empty machines, all smoke tests | passed |
| Second run without changes | no changes, no restart |
| Configuration change | One node restarted at a time, the other two always served |
| One node erased and rebuilt with `--limit` | Schema and data came back |

The machines were privileged systemd containers, not VMs. Not tested this way: kernel parameters, SELinux in enforcing mode, time service, reboot, and the distributions marked "not tested". Try one node first.

## How it is built

| Part | Purpose |
|---|---|
| `filter_plugins/chgen_filters.py` | Passes the machine facts to `generator/chgen.py`, which returns all files |
| `roles/sizing` | Checks the inventory and calls the generator |
| `roles/host` | Operating system: the same settings as [HOST.md](../docs/HOST.md) |
| `roles/cluster` | Files, `.env`, data directories, systemd, controlled restart |

There are no Jinja copies of the ClickHouse files, so a change in `clickhouse/` reaches every installation method.
