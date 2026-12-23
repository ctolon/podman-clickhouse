# Installation

## 1. Choose the way

| You have | Use |
|---|---|
| Three Ubuntu 24.04 VMs with 12 GB, 4 CPU, 500 GB | [Manual installation](#4-manual-installation), or Ansible |
| Another size or number of nodes, Ubuntu 24.04 | [Generator](GENERATOR.md) and the manual steps, or Ansible |
| Debian, Rocky, Alma, RHEL, other distributions | [Ansible](../ansible/README.md) |
| Many clusters, or regular changes | Ansible |

All ways use the same files. You can move from manual to Ansible later: use the same `secrets.env`, IPs, `node_id` and data directory.

## 2. Checklist before you start

| | Requirement |
|---|---|
| Machines | 3 for ClickHouse, on **different** hypervisors. 1 more for the backups |
| Network | Private, fixed IP addresses, all nodes reach each other. 1 Gbit/s or more |
| Disk | SSD or NVMe, a separate disk for the data, XFS or ext4 |
| Access | SSH user with sudo |
| Time | NTP reachable |
| Images | `docker.io`, or a mirror ([restricted network](#restricted-network)) |

Ports between the machines. The firewall rules are created by the scripts and Ansible; open the same ports in network firewalls:

| Port | From | To | Purpose |
|---|---|---|---|
| 8123, 9000 | Applications, Langfuse, administrators | Nodes | HTTP, native protocol |
| 9000 | Nodes | Nodes | Queries over the whole cluster |
| 9009 | Nodes | Nodes | Replication |
| 9181, 9234 | Nodes | Nodes | Keeper clients, Keeper consensus |
| 9363, 9364 | Monitoring | Nodes | Prometheus metrics |
| 9100 | Nodes, administrators | Backup machine | S3 |

Write down before you begin: the IP addresses, and the networks of the applications (`APP_CIDR`), administrators (`ADMIN_CIDR`), monitoring (`MONITORING_CIDR`) and Langfuse (`LANGFUSE_CIDR`). A network that is too large weakens the only protection, because there is no TLS.

## 3. Prepare the data disk (every node)
```bash
lsblk                                        # find the empty disk, here /dev/sdb
sudo mkfs.xfs -L clickhouse /dev/sdb         # DELETES everything on this disk
sudo mkdir -p /srv/clickhouse
echo 'LABEL=clickhouse /srv/clickhouse xfs noatime,nodiratime 0 2' | sudo tee -a /etc/fstab
sudo mount /srv/clickhouse && df -h /srv/clickhouse
```
Mount it **before** the installation. Otherwise the data lands on the system disk.

## 4. Manual installation

### 4.1 Configuration (once, on one machine)
```bash
cp cluster.env.example cluster.env           # edit: IPs, networks, S3 address, BACKUP_NODE_ID
./scripts/gen-secrets.sh                     # creates secrets.env
```
No Langfuse: set `LANGFUSE_ENABLED=false` ([details](WITHOUT_LANGFUSE.md)).

Store `secrets.env` in your password vault. Without it, the cluster cannot be rebuilt from a backup.

Copy the directory to every machine, for example:
```bash
for h in 10.0.0.11 10.0.0.12 10.0.0.13 10.0.0.20; do rsync -a ./ $h:clickhouse-podman/; done
```

### 4.2 Backup machine
```bash
cd clickhouse-podman
sudo ROLE=rustfs ./scripts/host-setup.sh rustfs
sudo cp -r . /home/rustfs/clickhouse-podman && sudo chown -R rustfs: /home/rustfs/clickhouse-podman
sudo reboot

sudo -iu rustfs
cd clickhouse-podman && ./rustfs/deploy.sh
```
Expected at the end: `bucket created` and `retention: 35 days`. You already have S3 storage: skip this step, set `S3_HOST`, `S3_SCHEME`, `S3_BUCKET` and the two `S3_` keys in `secrets.env`.

### 4.3 ClickHouse nodes
On each of the three machines:
```bash
cd clickhouse-podman
sudo ./scripts/host-setup.sh
sudo cp -r . /home/clickhouse/clickhouse-podman && sudo chown -R clickhouse: /home/clickhouse/clickhouse-podman
sudo reboot
```
What it changes is listed in [HOST.md](HOST.md). Then, with the number of the machine:
```bash
sudo -iu clickhouse
cd clickhouse-podman && ./scripts/deploy.sh 1          # 2 and 3 on the others
```
Do this on all three without waiting. **The first node cannot become ready alone**: Keeper needs two nodes. Until then its server restarts repeatedly.

### 4.4 Databases and checks (once, on one node)
```bash
./scripts/init-db.sh
./scripts/smoke-test.sh                       # every line must be OK
```
On the backup node:
```bash
./scripts/backup.sh full
```
On every node:
```bash
./scripts/healthcheck.sh
```

## 5. Before you go live

| Check | How |
|---|---|
| Restart works | Reboot one VM. After two minutes `healthcheck.sh` is OK again |
| A failure is survived | Stop one node while an application writes |
| Load and failures | [LOADTEST.md](LOADTEST.md) |
| Restore works | `./scripts/restore.sh <name> restore_test`, compare, drop |
| Alerts arrive | Stop one node and wait for the message |
| Applications | Use all three addresses: [CONNECTING.md](CONNECTING.md) |
| Users | One user per person and application: [USERS.md](USERS.md) |
| Secrets | `secrets.env` is in the vault and has mode 600 on the nodes |

## Restricted network
Without internet access you need mirrors or files for three things:

| What | Used by |
|---|---|
| OS packages | `host-setup.sh`, Ansible: your distribution mirror |
| `podman-compose` from PyPI | `sudo PIP_INDEX_URL=https://mirror/simple ./scripts/host-setup.sh`, or `ch_pip_index_url` in Ansible |
| Container images | A registry mirror, or files as below |

Images as files:
```bash
# with internet access
v=26.8.73.10
for i in clickhouse/clickhouse-server:$v clickhouse/clickhouse-keeper:$v rustfs/rustfs:1.1.0; do podman pull docker.io/$i; done
podman save -m -o images.tar docker.io/clickhouse/clickhouse-server:$v docker.io/clickhouse/clickhouse-keeper:$v docker.io/rustfs/rustfs:1.1.0

# on every machine, as the service user
podman load -i images.tar
```
`deploy.sh` and Ansible pull only images that are missing.

## Uninstall
As the service user:
```bash
systemctl --user disable --now clickhouse-cluster clickhouse-monitor.timer clickhouse-backup.timer
podman rm -af
```
The data in `/srv/clickhouse` stays. Delete it only if you are sure: `podman unshare rm -rf /srv/clickhouse/data`, and the same for `logs`, `keeper` and `keeper-logs`.

## If something fails
[TROUBLESHOOTING.md](TROUBLESHOOTING.md) starts with the first commands to run.
