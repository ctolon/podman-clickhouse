# Users, roles and connections

Run the SQL as `admin`: `./scripts/client.sh`. Users created with SQL are stored in Keeper, so one statement on one node is valid on all of them. No `ON CLUSTER`.

## Two kinds of users

| | Built-in | SQL |
|---|---|---|
| Who | `admin`, `app_rw`, `app_ro`, `langfuse`, `backup`, `monitor` | People and additional services |
| Defined in | `clickhouse/users.d/20-users.xml`, passwords in `secrets.env` | `CREATE USER` |
| Changed by | Editing files and `deploy.sh`, node by node | SQL, effective immediately |
| In the backup | Your copy of the repository and `secrets.env` | `access-<timestamp>` in S3 |

Rules that keep this manageable:
- One user per person and per application. Never share `admin`.
- Grant to **roles**, and give roles to users.
- Limits belong in a settings profile, attached to the role.
- Every user has a `HOST` restriction, because there is no TLS.

## Roles
Create these once. They cover most needs.

```sql
CREATE SETTINGS PROFILE IF NOT EXISTS analyst_limits SETTINGS
    readonly = 2,
    max_execution_time = 120,
    max_memory_usage = 3221225472 MAX 3221225472,
    max_memory_usage_for_user = 4294967296 CONST,
    max_concurrent_queries_for_user = 10,
    max_bytes_before_external_group_by = 1610612736,
    max_bytes_before_external_sort = 1610612736,
    log_queries = 1 CONST;

CREATE SETTINGS PROFILE IF NOT EXISTS writer_limits SETTINGS
    max_execution_time = 300,
    max_memory_usage = 3221225472 MAX 3221225472,
    max_memory_usage_for_user = 4294967296 CONST,
    max_concurrent_queries_for_user = 20,
    insert_quorum = 2, insert_quorum_parallel = 1,
    async_insert = 1, wait_for_async_insert = 1,
    log_queries = 1 CONST;

CREATE ROLE IF NOT EXISTS analyst SETTINGS PROFILE 'analyst_limits';
GRANT SELECT, SHOW ON app.* TO analyst;
GRANT REMOTE ON *.* TO analyst;

CREATE ROLE IF NOT EXISTS writer SETTINGS PROFILE 'writer_limits';
GRANT SELECT, INSERT, SHOW ON app.* TO writer;

CREATE ROLE IF NOT EXISTS developer SETTINGS PROFILE 'writer_limits';
GRANT writer TO developer;
GRANT CREATE TABLE, CREATE VIEW, DROP TABLE, DROP VIEW, ALTER, TRUNCATE, OPTIMIZE ON app.* TO developer;

CREATE ROLE IF NOT EXISTS operator;
GRANT SELECT ON system.* TO operator;
GRANT SHOW, KILL QUERY, SYSTEM MERGES, SYSTEM SYNC REPLICA, SYSTEM RESTART REPLICA, REMOTE ON *.* TO operator;
```

| Role | Can | Cannot |
|---|---|---|
| `analyst` | Read `app`, create nothing | Write, change its memory limit |
| `writer` | Read and write `app` | Change tables |
| `developer` | Everything in `app`, including `DROP` | Leave `app`, manage users |
| `operator` | See and kill queries, repair replication | Read application data, manage users |

The memory values are for 12 GB machines. For others use the "application" line of `./generator/chgen.py plan`. With fewer than three replicas set `insert_quorum = 0`.

## Common tasks

### Create a person
```sql
CREATE USER ayse IDENTIFIED WITH sha256_password BY 'a-long-random-password'
    HOST IP '10.0.2.0/24'
    DEFAULT ROLE analyst;
GRANT analyst TO ayse;
```
`HOST IP` must include the network the person connects from. Queries that use `cluster()` reach the other nodes under the user's own name. If such queries fail with `AUTHENTICATION_FAILED`, add the node addresses:
```sql
ALTER USER ayse ADD HOST IP '10.0.0.11', '10.0.0.12', '10.0.0.13';
```

### Temporary access
```sql
CREATE USER contractor IDENTIFIED WITH sha256_password BY 'another-long-password' VALID UNTIL '2027-03-31'
    HOST IP '10.0.2.0/24' DEFAULT ROLE analyst;
GRANT analyst TO contractor;
```

### Change what someone may do
```sql
GRANT developer TO ayse;
ALTER USER ayse DEFAULT ROLE ALL;      -- all granted roles are active at login
REVOKE developer FROM ayse;
```
New rights apply to new queries at once.

### Someone leaves
```sql
DROP USER IF EXISTS contractor;
KILL QUERY WHERE user = 'contractor' ASYNC;
```

### Allow only some columns
Do not grant on the whole table first: grants add up, they do not restrict each other.
```sql
CREATE TABLE IF NOT EXISTS app.customers (id UInt64, country LowCardinality(String), email String, revenue Decimal(18, 2))
ENGINE = ReplicatedMergeTree ORDER BY id;

CREATE ROLE IF NOT EXISTS reporting;
GRANT SELECT(id, country, revenue) ON app.customers TO reporting;
```
`SELECT email` and `SELECT *` then fail with `ACCESS_DENIED`.

### Allow only some rows
```sql
CREATE ROW POLICY IF NOT EXISTS customers_tr ON app.customers USING country = 'TR' TO reporting;
CREATE ROW POLICY IF NOT EXISTS customers_all ON app.customers USING 1 TO ALL EXCEPT reporting;
```
The second policy matters: as soon as a table has any policy, state explicitly what everyone else sees.

### Share a result without the source table
```sql
CREATE VIEW IF NOT EXISTS app.revenue_by_country
DEFINER = admin SQL SECURITY DEFINER
AS SELECT country, sum(revenue) AS revenue FROM app.customers GROUP BY country;

GRANT SELECT ON app.revenue_by_country TO reporting;
```
The view reads with the rights of `admin`; its users need no access to `app.customers`.

### Limit the load per hour
```sql
CREATE QUOTA IF NOT EXISTS analyst_hourly KEYED BY user_name
    FOR INTERVAL 1 hour MAX queries = 5000, read_bytes = 2000000000000, execution_time = 3600
    TO analyst;
```
`SHOW QUOTAS` lists them, `SELECT * FROM system.quotas_usage` shows the usage. The counters are per node.

## Passwords

### SQL users, without downtime
Two passwords are valid during the change:
```sql
ALTER USER ayse ADD IDENTIFIED WITH sha256_password BY 'the-new-long-password';
-- switch the application to the new password, then:
ALTER USER ayse RESET AUTHENTICATION METHODS TO NEW;
```

### Built-in users
Their password can only change with a deployment. Between the first and the last node, both passwords are in use, one per node. Clients that fail over may see authentication errors, so change the application right after the last node.
```bash
p=$(openssl rand -hex 24); echo "$p"; printf %s "$p" | sha256sum
# replace <USER>_PASSWORD and <USER>_PASSWORD_SHA256 in secrets.env on all VMs, then on each node in turn:
./scripts/deploy.sh <node_id> && ./scripts/healthcheck.sh
```
For applications that must not notice a rotation, create a SQL user with the role `writer` or `analyst` instead of using `app_rw` or `app_ro`.

`KEEPER_IDENTITY` is not a password you can rotate. See [OPERATIONS.md](OPERATIONS.md#rotating-passwords).

## Who can do what
```sql
SHOW GRANTS FOR ayse WITH IMPLICIT FINAL;
SELECT name, storage, auth_type, host_ip, default_roles_list FROM system.users ORDER BY name;
SELECT user_name, granted_role_name FROM system.role_grants ORDER BY 1, 2;
SELECT user_name, role_name, access_type, database, table, column FROM system.grants WHERE database = 'app';
```
What users did in the last week:
```sql
SELECT user, count() AS queries, countIf(exception_code != 0) AS errors,
       formatReadableSize(sum(read_bytes)) AS read, max(event_time) AS last_seen
FROM clusterAllReplicas('ch_cluster', system.query_log)
WHERE type != 'QueryStart' AND is_initial_query AND event_time > now() - INTERVAL 7 DAY
GROUP BY user ORDER BY queries DESC;
```
Changes to users and rights:
```sql
SELECT event_time, user, query_kind, query FROM clusterAllReplicas('ch_cluster', system.query_log)
WHERE type = 'QueryFinish' AND query_kind IN ('Create', 'Alter', 'Drop', 'Grant', 'Revoke')
  AND is_initial_query AND event_time > now() - INTERVAL 14 DAY
ORDER BY event_time DESC LIMIT 100;
```
Failed logins are in the server log: `podman unshare grep -iE "AUTHENTICATION_FAILED|Authentication failed" $DATA_ROOT/logs/clickhouse-server.err.log`.

## Connections and pooling
Addresses, load balancing, pool sizes and tested examples for each language are in [CONNECTING.md](CONNECTING.md). In short:

| Limit per node (12 GB, 4 CPU) | Value |
|---|---|
| All users | 150 queries at the same time |
| `langfuse` / `app_rw` / `app_ro` | 60 / 40 / 30 queries |
| Connections | 1024 |

- A pooler like PgBouncer is not needed. Create **one** client with a pool per process, and keep it.
- **Processes x pool size must stay below the limit of the user.** Example for `app_ro`: 5 pods x 5 = 25, below 30.
- Give the client all three addresses, node 1 first.
- Keep the idle timeout of the client **below 10 seconds**, and its read timeout a little above `max_execution_time`.
- Do not use ClickHouse sessions in pooled clients.

What is running now, per user:
```sql
SELECT user, count() AS running, formatReadableSize(sum(memory_usage)) AS memory FROM system.processes GROUP BY user;
```

| Error | Meaning |
|---|---|
| `TOO_MANY_SIMULTANEOUS_QUERIES` | Pools are too large together, or queries got slower. Look at `system.processes` first |
| `socket hang up`, `Connection reset`, only on the first query after a pause | The idle timeout of the client is longer than 10 seconds |
| `SESSION_IS_LOCKED` | Two queries share a session: turn sessions off in the client |

## Existing users in the XML files
To add a built-in user, copy a block in `20-users.xml`, add `<NAME>_PASSWORD_SHA256` to `compose.yml`, and add the name to the loop in `gen-secrets.sh`. In most cases a SQL user is the better choice.
