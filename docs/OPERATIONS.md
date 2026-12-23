# Operations

Run everything as the service user in the project directory unless noted.

## Daily commands
```bash
./scripts/healthcheck.sh                       # exit code 1 on problems
./scripts/client.sh                            # interactive client as admin
./scripts/client.sh admin "SELECT version()"
podman ps
systemctl --user status clickhouse-cluster
systemctl --user list-timers
```
| Task | Command |
|---|---|
| Stop a node | `systemctl --user stop clickhouse-cluster` |
| Start a node | `systemctl --user start clickhouse-cluster` |
| Restart with changed config | `./scripts/deploy.sh <node_id>` |
| Server log | `podman unshare tail -f $DATA_ROOT/logs/clickhouse-server.log` |
| Keeper log | `podman unshare tail -f $DATA_ROOT/keeper-logs/clickhouse-keeper.log` |

**Work on one node at a time.** Before touching the next one, `healthcheck.sh` must print OK on the current one. Two nodes down at once stops all writes.

## Changing configuration
1. Edit the file in `clickhouse/` or `keeper/`, or change `cluster.env`.
2. Run `./scripts/validate-config.py` ([VALIDATION.md](VALIDATION.md)). Copy the change to all three VMs.
3. On each node in turn: `./scripts/deploy.sh <node_id> && ./scripts/healthcheck.sh`.

Copy files only when you are ready to deploy: `config.d` and `users.d` are mounted into the container, and ClickHouse applies some changes (users, profiles, log level, clusters) within seconds, without a restart. All settings are explained in [CONFIG_REFERENCE.md](CONFIG_REFERENCE.md).

Do not change the pool sizes in `30-resources.xml` without adjusting the thresholds in `50-merge-tree.xml`. If a threshold exceeds the number of merge slots (`background_pool_size` x `background_merges_mutations_concurrency_ratio`, here 28), the server refuses to start. With fewer than 25 slots, tables with a `PROJECTION` cannot be created.

## File ownership
Container UID 101 maps to a subuid on the host, so the files show an owner such as 100100. Use `podman unshare` for manual access:
```bash
podman unshare ls -l $DATA_ROOT/data
podman unshare chown -R 101:101 $DATA_ROOT/{data,logs,keeper,keeper-logs}   # repair, with containers stopped
```
Do not use `sudo chown` with plain UIDs; it bypasses the mapping.

## Backup
Runs nightly at 02:30 on the `BACKUP_NODE_ID` node: a full backup every 7 days, otherwise an incremental against the last full. If an incremental fails, it falls back to a full. RustFS deletes objects after 35 days, so the last 28 days are always restorable.

```bash
./scripts/backup.sh                                 # what the timer runs
./scripts/backup.sh full
cat $DATA_ROOT/backup-state/history                 # names, and the base of each incremental
journalctl --user -u clickhouse-backup
```
System log tables are not backed up. Users and grants created with SQL go to a separate `access-<timestamp>` backup.

To move backups to another node, change `BACKUP_NODE_ID` on all VMs and run `deploy.sh` on each. The new node starts with a full backup.

## Restore
`restore.sh` always restores into a new database on all nodes and never touches existing data.
```bash
./scripts/restore.sh full-20270101T023000Z app_restore
./scripts/restore.sh incr-20270103T023000Z app_restore full-20270101T023000Z
```
Copy rows back with `INSERT INTO app.t SELECT * FROM app_restore.t WHERE ...`, then drop the copy with `DROP DATABASE app_restore ON CLUSTER ch_cluster SYNC`.

**Test a restore every month.** An untested backup is not a backup.

**Whole cluster lost:** install three fresh nodes with the same `secrets.env`, skip `init-db.sh`, and restore straight to `app` and `langfuse`: `./scripts/restore.sh <name> app [base]` and `./scripts/restore.sh <name> langfuse "[base]" langfuse`. For several shards see [below](#several-shards). Then restore SQL users:
```sql
RESTORE TABLE system.users, TABLE system.roles, TABLE system.settings_profiles,
        TABLE system.row_policies, TABLE system.quotas
FROM S3(backup_s3, 'access-<timestamp>');
```

### Several shards
Backup and restore cover all shards; the scripts use `ON CLUSTER` by themselves. One trap remains: a restored `Distributed` table still points to the **original** database. `SELECT ... FROM app_restore.events` therefore reads live data. Check the `_local` tables, or query the copy with:
```sql
SELECT count() FROM cluster('ch_cluster', app_restore, events_local);
```
To replace a VM use its own shard number in `SYSTEM DROP DATABASE REPLICA`, for example `'02|replica-3'`.

## Monitoring
- `clickhouse-monitor.timer` runs `healthcheck.sh` every 5 minutes. Output: `journalctl --user -u clickhouse-monitor`. Set `ALERT_WEBHOOK_URL` in `cluster.env` to get notified.
- Prometheus targets: `:9363/metrics` (job `clickhouse`) and `:9364/metrics` (job `clickhouse-keeper`). Alert rules: `monitoring/alerts.yml`.
- A dead VM cannot report itself. Use the Prometheus `ClickHouseDown` alert or an external check for that.

## Rotating passwords
**Users** (more options in [USERS.md](USERS.md#passwords)): replace the `<USER>_PASSWORD` and `<USER>_PASSWORD_SHA256` lines in `secrets.env` on all VMs, then deploy node by node. Generate a pair with:
```bash
p=$(openssl rand -hex 24); echo "$p"; printf %s "$p" | sha256sum
```
**`CLUSTER_SECRET`, `INTERSERVER_PASSWORD`:** same procedure. Until all nodes have the new value, `cluster()` queries or replication between old and new nodes fail and then catch up. Quorum INSERTs may time out during this window, so plan a short maintenance.

**`KEEPER_IDENTITY`:** do not change it. Existing Keeper data is readable only with the original identity.

**S3 keys:** update `secrets.env` everywhere, run `./rustfs/deploy.sh` on the backup host, then deploy the nodes.

## Replacing a VM
1. Shut the old VM down and wait at least one minute, so that its Keeper session expires.
2. On a healthy node, as `admin` (example for node 2):
   ```sql
   SYSTEM DROP REPLICA 'replica-2';
   SYSTEM DROP DATABASE REPLICA '01|replica-2' FROM DATABASE app;
   SYSTEM DROP DATABASE REPLICA '01|replica-2' FROM DATABASE langfuse;
   ```
   Repeat the last command for every other `Replicated` database.
3. Prepare the new VM with the **same IP**, then run `./scripts/deploy.sh 2` and `./scripts/init-db.sh` on it.
4. The schema comes from Keeper and the data from the other replicas, at up to 100 MiB/s. Follow it with:
   ```sql
   SELECT table, queue_size, absolute_delay FROM system.replicas;
   ```
If the VM was the backup node, the next backup is a full one.

## Disk usage
```sql
SELECT database, table, formatReadableSize(sum(bytes_on_disk)) AS size, sum(rows) AS rows
FROM system.parts WHERE active GROUP BY ALL ORDER BY sum(bytes_on_disk) DESC LIMIT 20;
```
Prefer a table TTL (`ALTER TABLE ... MODIFY TTL ts + INTERVAL 90 DAY`) or `ALTER TABLE ... DROP PARTITION` over `DELETE`. This setup uses `ttl_only_drop_parts`, so partition by the same time column as the TTL.
