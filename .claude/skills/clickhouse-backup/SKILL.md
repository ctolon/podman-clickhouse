---
name: clickhouse-backup
description: Create, check, restore or troubleshoot backups of this ClickHouse cluster, including incremental chains, single tables, the Langfuse database and recovery after losing the whole cluster.
---

# Backup and restore

Reference: `docs/OPERATIONS.md`, "Backup" and "Restore".

**Check:** on the backup node, `cat $DATA_ROOT/backup-state/history` and
```sql
SELECT name, status, start_time, formatReadableSize(total_size) AS size, error FROM system.backup_log ORDER BY event_time DESC LIMIT 10;
```

**Restore:**
1. Ask what was lost and when. Choose the last backup **before** that time.
2. `incr-*` needs its base: the `base=` value of the same line in the history.
3. Check free space: the copy needs as much as the original, on every node.
4. Restore into a **new** database. This never touches existing data:
   ```bash
   ./scripts/restore.sh <name> app_restore [base]
   ```
5. Compare row counts and samples with the user.
6. Copying rows back and dropping the copy changes production. Show the exact SQL and **ask first**.

With several shards, a restored `Distributed` table still reads the original database. Use the `_local` tables.

Whole cluster lost: follow that paragraph in `docs/OPERATIONS.md`. The original `secrets.env` is required.
