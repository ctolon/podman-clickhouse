# Running without Langfuse

The cluster is a normal analytics cluster. Langfuse is one switch, and everything below can be left out.

## Turn it off

| Installation | Setting |
|---|---|
| Manual | `LANGFUSE_ENABLED=false` in `cluster.env`, on every VM |
| Ansible | `ch_langfuse_enabled: false` in `inventory/group_vars/all.yml` |
| Generator | Leave out `--langfuse`, or `"langfuse": false` in the specification |

## What changes

| Item | Manual | Ansible and generator |
|---|---|---|
| Firewall rule for `LANGFUSE_CIDR` | Not created | Not created |
| Database `langfuse` | Not created | Not created |
| Smoke test for Langfuse | Skipped | Skipped |
| User and profile `langfuse` | Stay defined, but only `127.0.0.1` can log in | Removed from the XML |
| Cluster alias `default` | Stays, harmless | Removed |
| `LANGFUSE_PASSWORD` in `secrets.env` | Stays, unused | Stays, unused |

`LANGFUSE_CIDR` and `ch_langfuse_cidr` can stay empty.

## Not needed at all
- The `langfuse/` directory: proxy, Kubernetes manifests, `deploy-k8s.sh`
- [LANGFUSE.md](LANGFUSE.md)
- HAProxy. Analytics clients fail over by themselves
- A second S3 bucket, Redis, PostgreSQL and Kubernetes

## Removing it from the manual files completely
Optional. The switch above is enough.

| File | Delete |
|---|---|
| `clickhouse/config.d/20-cluster.xml` | The `<default>` cluster inside `<remote_servers>` |
| `clickhouse/users.d/10-profiles.xml` | `<langfuse>...</langfuse>` |
| `clickhouse/users.d/20-users.xml` | `<langfuse>...</langfuse>` |
| `compose.yml` | The two `LANGFUSE_` lines |

Afterwards run `deploy.sh` node by node. The generator can no longer adapt these files, because it expects to find the blocks. Prefer the switch if you may use Ansible or the generator later.

## Values you may want to change
Without Langfuse its share of memory and queries is free. These are choices, not requirements:

| Setting | With Langfuse | Analytics only |
|---|---|---|
| `max_memory_usage` for `app_rw`, `app_ro` (and the constraint) | 3 GB | 4 GB |
| `max_memory_usage_for_user` | 4 GB | 6 GB |
| `max_bytes_before_external_group_by`, `_sort` | 1.5 GB | 2 GB |

Keep these as they are: the text index caches (they are limits, unused memory is not reserved), the merge pool with 28 slots (any table with a `PROJECTION` needs it), and `max_concurrent_queries`.

More than one shard is only possible without Langfuse.

## Turning it off on a running cluster
1. Stop Langfuse. Keep a backup if you may need the traces: `./scripts/backup.sh full`.
2. Change the setting and deploy node by node.
3. Delete the data, as `admin`. **This cannot be undone:**
   ```sql
   DROP DATABASE langfuse ON CLUSTER ch_cluster SYNC;
   ```
4. Delete the old firewall rules: `sudo ufw status numbered`, then `sudo ufw delete <n>`; or `sudo firewall-cmd --permanent --remove-rich-rule='...'` and `sudo firewall-cmd --reload`.

## Turning it on later
Set the switch to `true`, set the network, deploy, and run `./scripts/init-db.sh` (Ansible does this itself). Then follow [LANGFUSE.md](LANGFUSE.md).
