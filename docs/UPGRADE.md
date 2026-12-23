# Upgrades

## Rules

- Upgrade **one node at a time**. The others keep serving.
- Stay on an LTS line. This project pins an exact version; never use `latest`.
- Read the "Backward Incompatible Change" section of every release between the old and the new version.
- Do not run mixed versions longer than necessary, and avoid schema changes and restores while versions are mixed.
- Replicas exchange data parts and log entries. A new version can write formats an old one cannot read, so a downgrade is not guaranteed once new data has been written.

## Try the new version first
**Find settings that the new version no longer knows, ignores or treats differently, before you touch a node.** ClickHouse does not always tell you:

| Kind of problem | What ClickHouse does | Found by |
|---|---|---|
| Removed or misspelled server, profile or Keeper setting | Does not start | `--start`: `FAIL` with the name |
| **Obsolete setting** | **Starts and ignores it silently** | `--start`: `WARN ... obsolete, without effect` |
| Value or combination not allowed any more | Does not start, or `CREATE TABLE` fails | `--start`: `FAIL` |
| **Default changed** for a setting you do not set | Works, but behaves differently | `--old-version`: list with the reasons |
| Setting has a new meaning | Nothing | Only the release notes |
| New log table without a TTL | Grows without end | `--start`: `FAIL` |
| Your SQL, views, functions, drivers | Error at run time | Test with your own queries, see below |

**1. Run the new version with your files.** On an administration machine, in a copy of the project:
```bash
sed -i 's/^CLICKHOUSE_VERSION=.*/CLICKHOUSE_VERSION=<new version>/' cluster.env
./scripts/validate-config.py --start --old-version 26.8        # the version you have now
```
It starts server and Keeper in throwaway containers without network. Your cluster is not touched.

**2. Repair what it reports.**

| Message | What to do |
|---|---|
| `Unknown element '...'`, `Unknown setting '...'` | Search the name in the release notes. Often it was renamed. Otherwise remove it |
| `obsolete, without effect` | Remove it from the XML. If it was important, look for the successor: `SELECT description FROM system.settings WHERE name = '...'` |
| `Keeper: obsolete` | Keeper itself does not report these. The script has a short list (`KEEPER_OBSOLETE`): add names you find in the release notes |
| `different: ... file 5, server 4` | The server corrects the value. Look for the reason in its log |
| A changed default that matters to you | Set the old value in `clickhouse/users.d/10-profiles.xml`, or use `compatibility` for a [major release](#major-release-eg-268-lts-to-the-next-lts) |

Values that are calculated belong into `generator/chgen.py` too, then run `./generator/test_chgen.py`.

**3. Read the release notes** for all versions in between: "Backward Incompatible Change" first. In the [changelog](https://github.com/ClickHouse/ClickHouse/blob/master/CHANGELOG.md), search for every name from your files:
```bash
grep -ohE '<[a-z_0-9]{8,}' clickhouse/*/*.xml keeper/*.xml | tr -d '<' | sort -u > our-settings.txt
grep -nFf our-settings.txt CHANGELOG.md
```
**4. Test your own SQL.** Restore a backup on a test machine with the new version, and run the most frequent queries of the last week there:
```sql
SELECT any(query) FROM system.query_log WHERE type = 'QueryFinish' AND query_kind = 'Select' AND event_date > today() - 7
GROUP BY normalized_query_hash ORDER BY count() DESC LIMIT 100;
```
**5. On the running cluster**, before and after the upgrade, users can also have obsolete settings in SQL profiles or in their queries:
```sql
SELECT name, value FROM system.settings WHERE changed AND is_obsolete;
SELECT name FROM system.merge_tree_settings WHERE changed AND is_obsolete;
SELECT name FROM system.server_settings WHERE changed AND is_obsolete;
SELECT profile_name, user_name, role_name, setting_name FROM system.settings_profile_elements
WHERE setting_name IN (SELECT name FROM system.settings WHERE is_obsolete);
-- Obsolete settings that clients send, with the user
SELECT user, arrayJoin(mapKeys(Settings)) AS setting, count() FROM system.query_log
WHERE event_date > today() - 7 AND setting IN (SELECT name FROM system.settings WHERE is_obsolete) GROUP BY user, setting;
SELECT message FROM system.warnings;
```
We put two obsolete, three unknown and one obsolete Keeper setting into the files on purpose: all six were reported.

## Three nodes, step by step

Example: 26.8.x to a newer 26.8.y. Node 1 serves most clients, node 3 runs the backups. Plan about one hour; each node is away for one to two minutes.

```
              node 1      node 2      node 3
start         old         old         old
step 5        old         old         RESTART -> new     nodes 1 + 2 serve
step 6        old         RESTART     new                nodes 1 + 3 serve
step 7        RESTART     new         new                nodes 2 + 3 serve
end           new         new         new
```

**Two nodes must be healthy at every moment.** Then reads and writes go on during the whole upgrade.

**The day before**

1. Read the release notes. Test the new version with your configuration: see [above](#try-the-new-version-first).
2. Load the images on **all** nodes, so that the restart is short:
   ```bash
   podman pull docker.io/clickhouse/clickhouse-server:<version>
   podman pull docker.io/clickhouse/clickhouse-keeper:<version>
   ```

**Upgrade day**

3. **Check all three nodes.** Any problem: stop here and repair it first.
   ```bash
   ./scripts/healthcheck.sh                      # OK on every node
   curl -s http://127.0.0.1:9182/ready           # find the node with "role":"leader"
   ```

   Choose the order: the node with the Keeper **leader last**, because writes pause for some seconds when it stops. Otherwise 3, 2, 1. The example assumes that node 1 is the leader.
4. **Full backup** on node 3, and wait for `Completed`: `./scripts/backup.sh full`. Stop schema changes from now on.
5. **Node 3:**
   ```bash
   sed -i 's/^CLICKHOUSE_VERSION=.*/CLICKHOUSE_VERSION=<version>/' cluster.env     # only on this node
   ./scripts/deploy.sh 3                         # checks the files, then restarts server and Keeper
   ./scripts/healthcheck.sh                      # must print OK
   ./scripts/client.sh admin "SELECT version()"
   ./scripts/client.sh admin "SELECT max(absolute_delay), sum(queue_size), max(is_readonly) FROM system.replicas"
   ```

   Go on only when `version()` is new, delay and `is_readonly` are 0, and the queue is close to 0. Then **watch it for 10 to 15 minutes**: error log, query times, one real query of your application on this node. This is the last moment when going back is easy, see [Rollback](#rollback).
6. **Node 2:** the same with `deploy.sh 2`, the same checks. No long wait.
7. **Node 1:** the same with `deploy.sh 1`. Clients move to node 2 by themselves. With HAProxy, [drain the node](LOAD_BALANCING.md#operation) before, and no client notices.
8. **At the end:**
   ```bash
   ./scripts/client.sh admin "SELECT hostName(), version(), uptime() FROM clusterAllReplicas('ch_cluster', system.one)"    # three times the new version
   ./scripts/smoke-test.sh                       # on one node
   ./scripts/healthcheck.sh                      # on every node
   ./scripts/backup.sh full                      # on node 3: first backup of the new version
   ```

   Schema changes are allowed again. Look at [leftover log tables](#leftover-log-tables).

**With Ansible** steps 5 to 7 are one command. It does the same checks and waits between the nodes. The order is the one of the inventory. After an error it stops and leaves the other nodes alone:

```bash
# change ch_version in group_vars, then
ansible-playbook site.yml --tags cluster
ansible-playbook verify.yml
```

To watch the first node longer, start with `--limit <node 3>` and run the complete command later.

| Problem                               | What to do                                                                                                       |
| ------------------------------------- | ---------------------------------------------------------------------------------------------------------------- |
| A node does not come back             | Do not touch the others. Logs: `podman logs clickhouse-server`. Then [Rollback](#rollback) for this node        |
| The queue does not get shorter        | [TROUBLESHOOTING.md](TROUBLESHOOTING.md#replication-queue-is-stuck)                                               |
| Another node fails during the upgrade | Writes stop, because only one node is left. Bring back the node that is nearest to healthy, before anything else |

## Major release (e.g. 26.8 LTS to the next LTS)

Rehearse on a test environment with a restored backup and your real queries first. Then follow the [steps above](#three-nodes-step-by-step) with these additions:

1. **Before**, pin old behaviour by adding this to the `default` profile in `clickhouse/users.d/10-profiles.xml`, and deploy it with the new version:
   ```xml
   <compatibility>26.8</compatibility>
   ```

   Changed defaults, including some new on-disk formats, then stay as they were in 26.8.
2. Upgrade all three nodes and let them run for a few days.
3. Remove the setting and deploy again, node by node. From here on a downgrade may no longer be possible.

Some changes are not covered by `compatibility`; the release notes say so and give the setting to use.

After the upgrade:

- Run the queries of step 5 [above](#try-the-new-version-first) again.
- Look for new system log tables without a TTL, and add them to `41-system-logs.xml`:
  ```sql
  SELECT name FROM system.tables
  WHERE database = 'system' AND engine LIKE '%MergeTree' AND engine_full NOT LIKE '%TTL%';
  ```

  `crash_log` is expected here; it is tiny.

## Notes for 26.12
We upgraded a three-node test cluster (Ubuntu 24.04, Debian 12, Rocky Linux 9) from 26.8.73.10 to **26.12.5.12** under load, one node after the other. No confirmed row was lost and all replicas were equal. Some requests failed while a node restarted: clients must retry. Afterwards a full backup, a restore into a new database, a load test and `verify.yml` passed, with filesystem isolation active on all three nodes. 26.12 is not an LTS version, so this project stays on 26.8.

| What is new | What it means here |
|---|---|
| The server image has no shell and no `wget` | `podman exec ... sh` does not work. The tags with `-ubuntu` still have a shell. Our files work with both |
| The server isolates itself from the file system | See below |
| New tables use `ZSTD(3)` and suitable codecs for large parts | See [COMPRESSION.md](COMPRESSION.md) |
| Five system log tables have a new schema | Old ones remain as `query_log_0` and so on. See [Leftover log tables](#leftover-log-tables) |

### Filesystem isolation (new in 26.12)
When it starts, the server moves into its own namespace and sees only the paths it needs: data, logs, its configuration, `/tmp` and a few system files. Someone who breaks into the server process finds no other files and no programs. The setting is `filesystem_isolation`; the image uses `best_effort`: isolate if the system allows it, otherwise start without. **Leave it on.**

**Is it active?** Look in the server log (it is written at every start):
```
<Information> Application: Isolated the filesystem of this process in new user and mount namespaces. Only these paths are visible: ...
```
```bash
grep -h 'Isolated the filesystem' "$DATA_ROOT"/logs/*.log | tail -1
```

**What to watch for**
- `podman exec clickhouse-server ...` works on Ubuntu 24.04 (Podman 4.9) and Rocky Linux 9 (Podman 5.8). On **Debian 12** (Podman 4.3) it fails with ``setns `ipc`: Operation not permitted``.
- Our scripts do not need `podman exec`. `client.sh`, `healthcheck.sh`, `backup.sh`, `restore.sh` and `smoke-test.sh` start `clickhouse-client` in its own short-lived container. This takes 0.1 to 0.4 seconds.
- On Debian 12 `podman ps` can show the server as `unhealthy`, because Podman uses `exec` for this check too. Nothing in this project reacts to it. Trust `./scripts/healthcheck.sh`.
- A new path in the configuration (another disk, a directory for files) becomes visible only after a restart. It must also be mounted in `compose.yml`.

Your own commands, without `podman exec`:
```bash
./scripts/client.sh admin "SELECT version()"
./scripts/client.sh admin                         # interactive
```
On a real Ubuntu 24.04 machine AppArmor may forbid the isolation. According to the ClickHouse documentation the server then starts without it. We could not test that in our environment.

**Turn it off** only if you have a reason. Create `clickhouse/config.d/56-filesystem-isolation.xml`:
```xml
<clickhouse>
    <filesystem_isolation>disabled</filesystem_isolation>
</clickhouse>
```
Never deploy this file with 26.8: the server does not know the setting and does not start.

## Leftover log tables

When the schema of a log table changes, ClickHouse renames the old one to `system.query_log_0` and so on. They receive no new rows. Rows older than the TTL still disappear, but tables without a TTL stay forever. A materialized view on the log table keeps reading the old one: create it again. `healthcheck.sh` reports leftover tables. Drop them on each node when you no longer need the history:

```sql
DROP TABLE system.query_log_0;
```

## Rollback

If the **first** upgraded node misbehaves, stop there: the other two still run the old version.

1. Set the old `CLICKHOUSE_VERSION` in its `cluster.env` and run `./scripts/deploy.sh <node_id>`.
2. If the server refuses to start on its data, rebuild the node as described under "Replacing a VM" in [OPERATIONS.md](OPERATIONS.md). It copies everything back from the healthy replicas.

If all nodes are upgraded and the old version cannot read the data, the way back is a restore from the full backup taken before the upgrade. Writes made since then are lost.

## Operating system

One node at a time:

```bash
# as the service user
systemctl --user stop clickhouse-cluster
# as root
apt-get update && apt-get upgrade && reboot
# after boot, as the service user
./scripts/healthcheck.sh
```

The containers start by themselves after boot. If you use `unattended-upgrades`, disable automatic reboots or give each VM a different reboot time, so that two nodes never restart together.

For an Ubuntu release upgrade, treat the node as replaceable: back up, upgrade one VM, run `host-setup.sh` and `deploy.sh`, and check it for a day before the next.

## Podman and podman-compose

Podman comes with the OS packages. `podman-compose` is pinned in `scripts/host-setup.sh` (`PODMAN_COMPOSE_VERSION`); change it there, re-run the script as root, then `deploy.sh`. Afterwards run `smoke-test.sh`, which also checks UID, memory limit and hardening.

Remove old images once the upgrade is confirmed: `podman image prune -a` (keeps images used by containers).

## RustFS

Change the image tag in `rustfs/compose.yml` and run `./rustfs/deploy.sh`. Do it outside the backup window, then run `./scripts/backup.sh full` and a test restore.
