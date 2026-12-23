# Analytics and Langfuse v4 (with LiteLLM) on the same cluster

LiteLLM sends traces to Langfuse over OpenTelemetry, and Langfuse stores them here. LiteLLM never connects to ClickHouse.

```
LiteLLM --OTLP/HTTP--> langfuse-web --> S3 + Redis --> langfuse-worker --> clickhouse-proxy --> ClickHouse
analytics clients ------------------------------------------------------------------------------> ClickHouse
```

Langfuse v4 needs ClickHouse 25.12 or newer, UTC, one shard and three replicas. This cluster meets all of that.

Contents: [setup](#set-up), [Kubernetes](#langfuse-on-kubernetes-three-nodes), [retention](#retention-and-disk), [backup](#backup-and-restore), [upgrades](#upgrading-langfuse), [problems](#problems). Not using Langfuse? See [WITHOUT_LANGFUSE.md](WITHOUT_LANGFUSE.md).

## What is configured for it

| Topic | Setting |
|---|---|
| Database | `langfuse`, a `Replicated` database like `app`. A rebuilt node recovers its schema by itself |
| User | `langfuse`, limited to `langfuse.*` plus the `system` tables Langfuse reads. Allowed from `LANGFUSE_CIDR` |
| Cluster name | `default`, a second name for the same three nodes. The Langfuse migrations run `ON CLUSTER default` |
| `ignore_on_cluster_for_replicated_database` | On for `langfuse`. A `Replicated` database propagates DDL itself and would otherwise reject `ON CLUSTER` |
| Durability | INSERTs are acknowledged by 2 of 3 replicas |
| Caches | Primary index, skip index and text index caches capped at 0.8 GB in total. Their defaults are 1 to 5 GB each |

### Sharing the resources
| User | Memory per query | Memory per user | Concurrent queries |
|---|---|---|---|
| `langfuse` | 3 GB | 4 GB | 60 |
| `app_rw` | 3 GB | 4 GB | 40 |
| `app_ro` | 3 GB | 4 GB | 30 |

These limits apply **per node**. The strongest isolation is therefore to use different nodes:

| Node | Preferred by |
|---|---|
| 1 | Analytics clients: list it first |
| 2 | Langfuse, through the proxy |
| 3 | Backups (`BACKUP_NODE_ID=3`) |

Every node still stores all data and takes over when another fails. Replication and merges run on all three.

## Set up

### 1. ClickHouse
Set `LANGFUSE_CIDR` in `cluster.env` to the network of the Langfuse web and worker hosts. For a new cluster, follow the [README](../README.md); `init-db.sh` creates both databases.

For a cluster that was deployed before Langfuse support:
```bash
./scripts/gen-secrets.sh            # ONE machine; adds the missing secrets, changes none
# copy secrets.env and cluster.env to all VMs, then on every VM, one at a time:
sudo ./scripts/host-setup.sh        # opens the firewall for LANGFUSE_CIDR
./scripts/deploy.sh <node_id>       # wait for healthcheck.sh to report OK before the next VM
# finally, on one node:
./scripts/init-db.sh && ./scripts/smoke-test.sh
```

### 2. Proxy on the Langfuse host
> Langfuse on Kubernetes: skip steps 2 and 3 and follow [Langfuse on Kubernetes](#langfuse-on-kubernetes-three-nodes).

Langfuse accepts one ClickHouse address and cannot fail over by itself. `langfuse/` has a small HAProxy for that. It keeps **one** node active, so Langfuse always reads what it just wrote. Do not replace it with round-robin.

Copy `langfuse/haproxy.cfg` and `langfuse/clickhouse-proxy.compose.yml` next to the Langfuse `docker-compose.yml`, and put the three `NODEx_IP` values in its `.env`.

### 3. Langfuse
Set these on **both** web and worker:
```bash
CLICKHOUSE_URL=http://clickhouse-proxy:8123
CLICKHOUSE_MIGRATION_URL=clickhouse://clickhouse-proxy:9000
CLICKHOUSE_USER=langfuse
CLICKHOUSE_PASSWORD=<LANGFUSE_PASSWORD from secrets.env>
CLICKHOUSE_DB=langfuse
CLICKHOUSE_CLUSTER_ENABLED=true
CLICKHOUSE_MAX_BYTES_BEFORE_EXTERNAL_GROUP_BY=1610612736
```
- The official compose file sets `CLICKHOUSE_CLUSTER_ENABLED=false` and has no entries for `CLICKHOUSE_DB` and `CLICKHOUSE_MAX_BYTES_BEFORE_EXTERNAL_GROUP_BY`. Add them to its `environment` block; a value in `.env` alone does not reach the containers.
- Langfuse sends a 32 GB spill threshold by default, which overrides the server's. With the 3 GB query limit, large queries would fail instead of spilling to disk.
- Remove the bundled `clickhouse` service and its `depends_on` entry.
- Keep `LANGFUSE_MIGRATION_V4_WRITE_MODE` (`events_only`) and `LANGFUSE_MIGRATION_V4_NATIVE_OTEL_BEHAVIOUR` (`direct`) at their defaults on a new installation. An existing v3 installation should follow the [v3 to v4 guide](https://langfuse.com/self-hosting/upgrade/upgrade-guides/upgrade-v3-to-v4).
- Pin an exact Langfuse version. Start with one web container so the first migration runs once.
- Postgres must also run in UTC. Redis needs `maxmemory-policy noeviction`.

**Object storage.** Langfuse needs its own bucket for events and media. Do not use the backup bucket: its 35-day rule would delete media. Preferably use a separate storage instance as well, because the keys in `secrets.env` can delete the backups.

### 4. LiteLLM
```yaml
litellm_settings:
  callbacks: ["langfuse_otel"]      # remove "langfuse" from all callback lists, or requests are logged twice
```
```bash
LITELLM_OTEL_V2=true
LITELLM_OTEL_LANGFUSE_SPAN_SCOPE=llm_only
OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=span_only
LANGFUSE_HOST=http://<langfuse-web>:3000
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
```
The same for Compose, with the user, key name and team on every trace:
```yaml
environment:
  LITELLM_OTEL_V2: "true"
  LITELLM_OTEL_LANGFUSE_SPAN_SCOPE: "llm_only"
  OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT: "span_only"      # without it, prompts and responses are empty

  LANGFUSE_HOST: "http://langfuse-web:3000"
  LANGFUSE_PUBLIC_KEY: "${LANGFUSE_PUBLIC_KEY}"
  LANGFUSE_SECRET_KEY: "${LANGFUSE_SECRET_KEY}"

  LITELLM_OTEL_BAGGAGE_METADATA_KEYS: "user_api_key_user_id,user_api_key_alias,user_api_key_team_id"
```
| Setting | Effect on this cluster |
|---|---|
| `llm_only` | Stores only model calls. The default `full` sends the whole request tree, which LiteLLM says can raise ingestion tenfold or more |
| `span_only` | Stores prompts and responses. Without it they are empty in Langfuse. They are also most of the disk usage, and may contain personal data |
| `BAGGAGE_METADATA_KEYS` | Metadata fields that LiteLLM copies to all spans of a request. User IDs can be personal data |

## Langfuse on Kubernetes (three nodes)
ClickHouse stays on its VMs. Everything else runs in the namespace `langfuse`; the manifests are in [`langfuse/`](../langfuse/).

```
                       Kubernetes, 3 nodes                                        ClickHouse VMs
 users --> Ingress --> langfuse-web (2-4 pods) --+
 LiteLLM -----------------^                      |--> clickhouse-proxy (2 pods) --> node 2 (active)
                       langfuse-worker (2 pods) -+                              |-> node 1, 3 (standby)
                          |            |
                     Redis/Valkey   PostgreSQL (3 instances, CloudNativePG)
                          |
 S3 storage (outside the cluster): bucket "langfuse" with events/ and media/
```

| Component | Pods | Requests per pod | Memory limit | If a Kubernetes node fails |
|---|---|---|---|---|
| langfuse-web | 2 to 4 (autoscaled) | 1 CPU, 2 GiB | 4 GiB | The other pods continue |
| langfuse-worker | 2 | 1 CPU, 2 GiB | 4 GiB | The other pod continues |
| clickhouse-proxy | 2 | 0.05 CPU, 64 MiB | 256 MiB | The other pod continues |
| PostgreSQL | 3 | 0.5 CPU, 4 GiB | 4 GiB | Automatic failover, one instance per node |
| Redis (Valkey) | 1 | 0.25 CPU, 2 GiB | 2.5 GiB | Restarts on another node; ingestion fails until then |

At the minimum this requests about 6 CPU and 22 GiB. Three nodes with 4 CPU and 16 GiB each keep running after losing one.

### Before you start
1. Kubernetes 1.27 or newer with an ingress controller, metrics-server, and a storage class that is **not** node-local.
2. The [CloudNativePG operator](https://cloudnative-pg.io/docs/).
3. A bucket `langfuse` on S3 storage that is separate from the ClickHouse backups. Browsers load media from it directly, so it needs a public HTTPS address too.
4. On the ClickHouse side, `LANGFUSE_CIDR` must be the network of the Kubernetes **nodes**, not of the pods. Pod traffic to outside addresses normally leaves with the node's address. If your network plugin routes pod addresses, use the pod network.

### Values to change
| File | Value |
|---|---|
| `k8s/config.yaml` | `NODE1_IP` to `NODE3_IP`, `NEXTAUTH_URL`, the three S3 endpoints |
| `k8s/web.yaml` | Host name, TLS secret, ingress class |
| `k8s/networkpolicy.yaml` | Namespaces of the ingress controller and LiteLLM |
| `k8s/postgres.yaml`, `k8s/redis.yaml` | Storage class and size |
| `kustomization.yaml` | Langfuse version, the same for web and worker |

### Install
```bash
export LANGFUSE_PASSWORD=...        # from the ClickHouse secrets.env
export S3_ACCESS_KEY_ID=... S3_SECRET_ACCESS_KEY=...
./langfuse/deploy-k8s.sh
kubectl -n langfuse get secret langfuse-secrets -o yaml > langfuse-secrets.yaml   # store in your vault, then delete the file
```
The script creates the secret on the first run and never changes it. It then starts the dependencies, runs the migrations as **one** job, and only then rolls out web and worker. Without that order, several web pods would migrate at the same time, and ClickHouse migrations have no lock.

Open the site, create the first account, set `AUTH_DISABLE_SIGNUP: "true"` in `k8s/config.yaml` and run the script again. Pods read the ConfigMap only at start: `kubectl -n langfuse rollout restart deployment/langfuse-web deployment/langfuse-worker`.

LiteLLM in the same cluster uses `LANGFUSE_HOST=http://langfuse-web.langfuse:3000`.

### Recommended production values
All of these are already set in `k8s/config.yaml`.

| Variable | Value | Why |
|---|---|---|
| `CLICKHOUSE_CLUSTER_ENABLED` | `true` | Replicated tables |
| `CLICKHOUSE_MAX_BYTES_BEFORE_EXTERNAL_GROUP_BY` | `1610612736` | Must match the spill value of the `langfuse` profile, see above |
| `CLICKHOUSE_MAX_OPEN_CONNECTIONS` | `10` | 6 pods x 10 connections = the limit of 60 concurrent queries. The default of 25 could exceed it |
| `LANGFUSE_INGESTION_CLICKHOUSE_WRITE_INTERVAL_MS` | `5000` | Fewer and larger parts, less merging. Traces appear a few seconds later |
| `LANGFUSE_AUTO_*_MIGRATION_DISABLED` | `true` | The job migrates |
| `LANGFUSE_OBSERVATION_FIELD_OVERFLOW_ENABLED` | `true` | Prompts and responses above 2 MiB go to object storage |
| `AUTH_DISABLE_SIGNUP` | `true` after setup | Otherwise anyone who reaches the site can register |
| `TELEMETRY_ENABLED` | `false` | No usage data leaves the network |

If you change the ClickHouse machine size, take the new spill value and concurrency from `generator/chgen.py plan` ([SIZING.md](SIZING.md)).

### Operating it
| Task | How |
|---|---|
| Upgrade Langfuse | Change `newTag` twice in `kustomization.yaml`, take backups, run `deploy-k8s.sh` |
| Back up PostgreSQL | CloudNativePG with the Barman Cloud plugin and a `ScheduledBackup`. Not included, because it depends on your storage |
| Queue is growing | Check the worker log and ClickHouse first. Then add workers, keeping pods x connections at or below 60 |
| Rotate the ClickHouse password | [USERS.md](USERS.md), then update `CLICKHOUSE_PASSWORD` in `langfuse-secrets` and restart the pods |

The web, worker and migration pod settings were tested with the real images, and all manifests were validated against the Kubernetes 1.31 schema. They have **not** been run on a real Kubernetes cluster, and PostgreSQL was tested without CloudNativePG. Try them in a test namespace first.

## Verify
Send one request through LiteLLM and wait about 15 seconds:
```sql
SELECT name, provided_model_name, start_time, input_length, output_length
FROM langfuse.events_full ORDER BY start_time DESC LIMIT 5;
```
Run it as `langfuse` or `admin`. If the table is empty, check in this order: LiteLLM log, Langfuse web log, Langfuse worker log, `system.query_log`.

## Retention and disk
Langfuse keeps traces forever unless told otherwise. Set a limit before the disk forces one.

- **With an Enterprise key:** set data retention per project in Langfuse.
- **Without one:** use TTLs, run once as `admin`:
```sql
ALTER TABLE langfuse.events_full MODIFY TTL toDateTime(start_time) + INTERVAL 90 DAY;
ALTER TABLE langfuse.events_core MODIFY TTL toDateTime(start_time) + INTERVAL 90 DAY;
```
Partitions are monthly and whole parts are dropped, so data can stay about a month longer than the TTL. Set a 30-day lifecycle rule on the Langfuse **event** objects (prefix `events/`), but never on media.

Growth per table:
```sql
SELECT database, table, formatReadableSize(sum(bytes_on_disk)) AS size, sum(rows) AS rows
FROM system.parts WHERE active AND database IN ('app', 'langfuse')
GROUP BY ALL ORDER BY sum(bytes_on_disk) DESC;
```

## Analytics on Langfuse data
`app_ro` cannot read `langfuse`, because prompts may be sensitive. To allow reporting on cost and usage without prompt text, grant columns as `admin`. SQL grants need a SQL user:
```sql
CREATE USER llm_reports IDENTIFIED BY '<password>' HOST IP '<APP_CIDR>' SETTINGS PROFILE 'app_ro';
GRANT SELECT(project_id, start_time, end_time, type, name, provided_model_name, usage_details, cost_details,
             total_cost, user_id, session_id, is_deleted, event_ts) ON langfuse.events_core TO llm_reports;
```
```sql
SELECT toDate(start_time) AS day, provided_model_name, count() AS calls, sum(cost_details['total']) AS cost
FROM langfuse.events_core FINAL
WHERE start_time >= now() - INTERVAL 7 DAY AND is_deleted = 0 AND type = 'GENERATION'
GROUP BY ALL ORDER BY day, cost DESC;
```
The Langfuse tables are internal and can change with any Langfuse release. For stable reports, copy what you need into `app`.

## Backup and restore
`backup.sh` includes `langfuse`. ClickHouse holds only the traces: users, projects, API keys and prompts are in the Langfuse **Postgres**, and media is in its object storage. Back those up too, at about the same time.
```bash
./scripts/restore.sh full-... langfuse_restored "" langfuse
```

## Upgrading Langfuse
1. Run `./scripts/backup.sh full` and back up Postgres.
2. Check that all three nodes are healthy. Migrations wait for every replica.
3. Change the version. Migrations run when langfuse-web starts.

If a migration fails, see [Langfuse: failed migrations](https://langfuse.com/faq/all/self-hosting-clickhouse-handling-failed-migrations). Do not upgrade Langfuse and ClickHouse at the same time.

## Problems

| Symptom | Cause and fix |
|---|---|
| Migration: `Requested cluster 'default' not found` | A node runs the old configuration. Run `deploy.sh` on it |
| Migration: `ON CLUSTER is not allowed for Replicated database` | Migrations run as another user. Use `CLICKHOUSE_USER=langfuse` |
| Migration hangs | A node is down. DDL waits for all replicas, up to 180 seconds |
| Langfuse: `MEMORY_LIMIT` or `OVERCOMMIT` | Narrow the time range and check the spill variable above. If it happens often, add RAM |
| Langfuse: authentication failed, password is right | The source address is outside `LANGFUSE_CIDR` |
| Traces appear, input and output are empty | `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` is not set in LiteLLM |
| Every request appears twice | Both `langfuse` and `langfuse_otel` are active in LiteLLM |
| No traces, worker log shows INSERT timeouts | Fewer than 2 replicas are up. Events wait in Redis and S3; failed jobs may need a retry |

## Sizing
Langfuse recommends at least 8 GB of RAM for ClickHouse and 16 GB or more for larger installations. A 12 GB VM shared with analytics is near the lower end. Add RAM first when `ClickHouseMemoryHigh` fires repeatedly; [HOST.md](HOST.md) lists the values to change together.
