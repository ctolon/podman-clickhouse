# Connecting applications

How to reach the cluster, spread the load and use connection pools. Java and the PostgreSQL protocol are in [POSTGRES_JDBC.md](POSTGRES_JDBC.md).

Contents: [addresses](#addresses-and-users), [load balancing](#load-balancing), [failover and data](#what-failover-means-for-your-data), [pooling](#connection-pooling), [examples](#examples), [checks and errors](#check-the-result)

The addresses `10.0.0.11` to `10.0.0.13` are examples. Use the `NODEx_IP` values of your `cluster.env`.

## Addresses and users

| Protocol | Port | Used by |
|---|---|---|
| HTTP | 8123 | Python, Node.js, Rust, Java, DBeaver, BI tools, curl |
| Native | 9000 | `clickhouse-client`, Go, C++ |
| PostgreSQL | 9005 | Off. See [POSTGRES_JDBC.md](POSTGRES_JDBC.md) |

**Every node has all data.** An application can use any node for reads and writes.

| Order | Node | Reason |
|---|---|---|
| First | 1 | For analytics |
| Second | 2 | Langfuse works here |
| Third | 3 | The backup runs here at night |

| User | Rights | Client must be in |
|---|---|---|
| `app_ro` | Read `app` | `APP_CIDR` |
| `app_rw` | Read, write and change tables in `app` | `APP_CIDR` |
| Your own SQL users | See [USERS.md](USERS.md) | The `HOST IP` of the user **and** a network the firewall allows |

- The passwords are in `secrets.env`. Give an application only its own password, as an environment variable or secret.
- With a proxy, ClickHouse sees the address of the **proxy**. The proxy must be in `APP_CIDR` and in the `HOST IP` of the users.
- There is no TLS. Passwords and data cross the network in clear text.
- With several shards ([SIZING.md](SIZING.md)) a node has only the data of its shard. The addresses work the same way, but queries need a `Distributed` table.

## Load balancing

**Recommendation:** give the client all three addresses in the order above. Use HAProxy only for programs that accept one address.

| Way | Good | Bad | Use it for |
|---|---|---|---|
| **Client-side failover** (default here) | No extra machine. Reads see your own writes | One node does the work. Some languages need a few lines of code | Applications you write |
| Client-side round robin | Uses the CPU and memory of all nodes | A read may miss the last write. Disturbs Langfuse and the backup | Many heavy reads |
| **HAProxy** | One address, health checks, no code | One more machine, two for high availability | DBeaver, BI tools, JDBC |
| DNS name with three addresses | Easy | No health check. Many clients take one address and keep it, even when the node is down | Not enough alone |
| [chproxy](https://www.chproxy.org/) | Queues and limits per user, cache, hides the real users, spreads load | HTTP only. One more program to operate | Many teams on one cluster. Not tested here |

### HAProxy
The complete setup with two proxies, a virtual IP, TLS, metrics and maintenance is in **[LOAD_BALANCING.md](LOAD_BALANCING.md)**. For clients it looks like this:

| Port | Behavior |
|---|---|
| 8123 | HTTP. Node 1, or node 2 when 1 is down, or node 3. The default |
| 8124 | HTTP. The node with the fewest requests. For heavy reads that may be a moment behind |
| 9000 | Native. Same order as 8123 |

A query on a failing node is cut off. HAProxy repeats a failed **connection**, never a query that was sent. The header `X-Served-By` shows the node.

## What failover means for your data

| Topic | What happens | What to do |
|---|---|---|
| Read your own write | An INSERT of `app_rw` returns when 2 of 3 nodes have it. The third follows a moment later | Stay on one node. The examples below do that |
| INSERT with unknown result | The connection broke. The INSERT may or may not be stored | Send **the same rows** again, on any node. ClickHouse removes the duplicate |
| Return to node 1 | After a failover the client may stay on the new node | Restart the client, or limit the age of the connections |
| Sessions, temporary tables, `SET` | They exist on one node and in one session only | Do not use them with pools. Send settings with each query |
| Results that differ | With round robin, two reads can go to nodes with a different delay | Use one node per report |

**Repeating an INSERT.** ClickHouse remembers recent INSERTs in Keeper, for all nodes together. The default is one hour for normal INSERTs (`replicated_deduplication_window_seconds`). There are two ways to recognize a repeated one:

| Way | Notes |
|---|---|
| Same content | Automatic. Same rows, same order. The other side of it: **two INSERTs that are equal on purpose are stored once** |
| `insert_deduplication_token` | You give every batch its own ID, for example a UUID, and use the same ID when you repeat it. Recommended |

Both were tested: the same INSERT on another node did not add rows. Repeat only SELECTs and INSERTs automatically, never `ALTER` or `DROP`.

## Connection pooling

A **connection pool** keeps open connections and lends them to threads. The pool is in the client library. A pooler in front, like PgBouncer for PostgreSQL, is not needed: an idle connection costs ClickHouse little. What costs is the number of **queries that run at the same time**.

| Limit per node (12 GB, 4 CPU) | Value |
|---|---|
| All users together | 150 queries |
| `langfuse` / `app_rw` / `app_ro` | 60 / 40 / 30 queries |
| Connections (`max_connections`) | 1024 |

For other machine sizes use the values of `./generator/chgen.py plan`.

### How large
```
connections per process = (limit of the user - reserve) / number of processes
```
Round down. Example for `app_ro` with 5 pods: the limit is 30, keep 5 as a reserve for people and tools. (30 - 5) / 5 = **5 connections per pod**.

- Count every process: 5 pods with 4 workers each are 20 processes.
- Count the **maximum** number of pods, also during a deployment when old and new pods run together.
- Calculate for **one** node, also with round robin. After a failure one node may get everything.
- More connections do not make ClickHouse faster. With 4 CPUs, more than about 8 heavy queries at the same time only wait for each other.
- If a pool is too small, requests wait in the application. That is better than errors from the server.

### Rules
- Create **one** client per process and keep it. Do not open a connection for each query.
- Do not share one ClickHouse session between threads.
- Send INSERTs in batches of 10,000 rows or more. For small ones, `app_rw` has `async_insert`: the server collects them.

### Timeouts

| Timeout | Value | Reason |
|---|---|---|
| Connect | 3 s | A dead node often does not answer at all. This is the time a failover takes |
| Idle HTTP connection | **8 s** | The server closes idle HTTP connections after 10 s (`keep_alive_timeout`). The client must be first, or the next query may fail |
| Idle native connection | Below 1 hour | The server waits 3600 s (`idle_connection_timeout`) |
| Read | `max_execution_time` + 10 s | 70 s for `app_ro`, 310 s for `app_rw`. So the server stops the query, not the client |
| Maximum age | 5 to 10 minutes | Returns to node 1 after a failover. Not every client has it |

If a client gives up, a SELECT sent over HTTP **continues on the server** (tested). Set `max_execution_time` for the query, or `cancel_http_readonly_queries_on_client_close = 1`.

## Examples

All examples read the password from the environment, try the nodes in order, and use a pool of 5. They ran against a cluster of this project (ClickHouse 26.8) with an unreachable address in first place. `CH_NODES` replaces the addresses for such a test.

| Language | Library, tested version | Failover | Pool |
|---|---|---|---|
| [Python](#python) | `clickhouse-connect` 1.14.0 | In the example | Yes |
| [Node.js](#nodejs) | `@clickhouse/client` 1.26.0 | In the example | Yes |
| [Rust](#rust) | `clickhouse` 0.15.3 | In the example, at start | Yes |
| [Go](#go) | `clickhouse-go` 2.53.0 | **Built in** | Yes |
| [Java](POSTGRES_JDBC.md#a-jdbc-over-http) | `clickhouse-jdbc` 0.11.3 | In the example | Yes |
| [clickhouse-client](#clickhouse-client) | 26.8 | **Built in** | Not needed |
| [curl](#curl) | | A shell loop | No |

### Python
```bash
pip install clickhouse-connect
```
```python
import os
import uuid

import clickhouse_connect
from clickhouse_connect.driver import httputil
from clickhouse_connect.driver.exceptions import OperationalError

NODES = os.environ.get("CH_NODES", "10.0.0.11,10.0.0.12,10.0.0.13").split(",")
# 5 connections per node. block=True: a sixth thread waits instead of opening another connection
POOL = httputil.get_pool_manager(maxsize=5, num_pools=len(NODES), block=True)


class ClickHouse:
    """One object per process. It keeps the node that works and moves on when it fails."""

    def __init__(self, user, password):
        self.user, self.password, self.client = user, password, None

    def connect(self):
        error = None
        for host in NODES:
            try:
                self.client = clickhouse_connect.get_client(
                    host=host, port=8123, username=self.user, password=self.password, database="app",
                    pool_mgr=POOL, autogenerate_session_id=False,      # safe to share between threads
                    connect_timeout=3, send_receive_timeout=70)        # max_execution_time is 60
                return self.client
            except OperationalError as e:                              # no connection. Others: no failover
                error = e
        raise RuntimeError("no ClickHouse node is reachable") from error

    def query(self, sql, parameters=None):
        """For SELECT only: it runs again on the next node after a connection error."""
        try:
            return (self.client or self.connect()).query(sql, parameters=parameters)
        except OperationalError:
            return self.connect().query(sql, parameters=parameters)

    def insert(self, table, rows, columns):
        """The token is the same for every attempt, so ClickHouse stores the batch once."""
        settings = {"insert_deduplication_token": str(uuid.uuid4())}
        try:
            return (self.client or self.connect()).insert(table, rows, columns, settings=settings)
        except OperationalError:
            return self.connect().insert(table, rows, columns, settings=settings)


ch = ClickHouse("app_ro", os.environ["APP_RO_PASSWORD"])
row = ch.query("SELECT hostName(), count() FROM numbers({n:UInt64})", {"n": 1000}).first_row
print(row)
```
- Catch `OperationalError`. Its parent class `DatabaseError` also stands for wrong passwords and SQL errors, where another node does not help.
- `autogenerate_session_id=False` is important. With sessions, two threads would get `SESSION_IS_LOCKED`.
- When all 5 connections are busy, the next thread waits. Tested: 12 queries of 1 second took 3 seconds.

**asyncio:** `pip install 'clickhouse-connect[async]'`. The pool options have other names:
```python
import asyncio, os
import clickhouse_connect
from clickhouse_connect.driver.exceptions import OperationalError

NODES = os.environ.get("CH_NODES", "10.0.0.11,10.0.0.12,10.0.0.13").split(",")


async def connect(password):
    for host in NODES:
        try:
            return await clickhouse_connect.get_async_client(
                host=host, port=8123, username="app_ro", password=password, database="app",
                connector_limit=5, connector_limit_per_host=5,
                keepalive_timeout=8,                                   # the default of 30 is too long here
                connect_timeout=3, send_receive_timeout=70)
        except OperationalError:
            continue
    raise RuntimeError("no ClickHouse node is reachable")


async def main():
    async with await connect(os.environ["APP_RO_PASSWORD"]) as ch:
        rows = await asyncio.gather(*[ch.query("SELECT hostName(), sleep(0.1)") for _ in range(10)])
        print({r.first_row[0] for r in rows})

asyncio.run(main())
```

**SQLAlchemy** accepts one address: use the proxy. Install `clickhouse-connect[sqlalchemy]`.
```python
from sqlalchemy import create_engine

engine = create_engine("clickhousedb://app_ro:PASSWORD@PROXY:8123/app",
                       pool_size=5, max_overflow=0, pool_pre_ping=True)
```
For asyncio the URL starts with `clickhousedb+async://` (from the documentation, not tested).

### Node.js
```bash
npm install @clickhouse/client
```
```javascript
import { createClient, ClickHouseError } from "@clickhouse/client";

const NODES = (process.env.CH_NODES ?? "10.0.0.11,10.0.0.12,10.0.0.13").split(",");
const clients = NODES.map((host) =>
  createClient({
    url: `http://${host}:8123`,
    username: "app_ro",
    password: process.env.APP_RO_PASSWORD,
    database: "app",
    max_open_connections: 5,                 // per client, so per node
    keep_alive: { idle_socket_ttl: 8000 },   // milliseconds, below the 10 s of the server
    request_timeout: 70_000,                 // max_execution_time is 60 s
  }),
);
let active = 0;

// For SELECT only: it runs again on the next node after a connection error.
async function query(sql, query_params) {
  let error;
  for (let i = 0; i < clients.length; i++) {
    const n = active;
    try {
      const rs = await clients[n].query({ query: sql, query_params, format: "JSONEachRow" });
      return await rs.json();
    } catch (e) {
      if (e instanceof ClickHouseError) throw e; // the server answered: SQL, rights, limits
      error = e;
      if (active === n) active = (n + 1) % clients.length;
    }
  }
  throw error;
}

console.log(await query("SELECT hostName() AS node, count() AS n FROM numbers({n: UInt64})", { n: 1000 }));
await Promise.all(clients.map((c) => c.close()));
```
The client prints a warning about `send_progress_in_http_headers`. It matters only when a load balancer in between closes silent connections early. The proxy file of this project waits 310 seconds.

### Rust
`Cargo.toml`:
```toml
[dependencies]
clickhouse = "0.15"
hyper-util = { version = "0.1", features = ["client-legacy", "http1", "tokio"] }
serde = { version = "1", features = ["derive"] }
tokio = { version = "1", features = ["macros", "rt-multi-thread", "time"] }
```
```rust
use std::{env, time::Duration};

use clickhouse::{error::Result, Client, Row};
use hyper_util::client::legacy::{connect::HttpConnector, Client as HyperClient};
use hyper_util::rt::TokioExecutor;
use serde::Deserialize;

#[derive(Row, Deserialize)]
struct Served {
    node: String,
    total: u64,
}

fn client(url: &str) -> Client {
    let mut connector = HttpConnector::new();
    connector.set_connect_timeout(Some(Duration::from_secs(3)));
    let http = HyperClient::builder(TokioExecutor::new())
        .pool_idle_timeout(Duration::from_secs(8)) // below keep_alive_timeout = 10
        .pool_max_idle_per_host(5)
        .build(connector);
    Client::with_http_client(http)
        .with_url(url)
        .with_user("app_ro")
        .with_password(env::var("APP_RO_PASSWORD").expect("APP_RO_PASSWORD"))
        .with_database("app")
}

/// Returns the first node that answers. Keep the client; clones share its pool.
async fn connect(urls: &[String]) -> Result<Client> {
    let mut last = None;
    for url in urls {
        let c = client(url);
        match tokio::time::timeout(Duration::from_secs(5), c.query("SELECT 1").fetch_one::<u8>()).await {
            Ok(Ok(_)) => return Ok(c),
            Ok(Err(e)) => last = Some(e),
            Err(_) => last = Some(clickhouse::error::Error::TimedOut),
        }
    }
    Err(last.expect("no nodes given"))
}

#[tokio::main]
async fn main() -> Result<()> {
    let nodes = env::var("CH_NODES").unwrap_or("10.0.0.11,10.0.0.12,10.0.0.13".into());
    let urls: Vec<String> = nodes.split(',').map(|n| format!("http://{n}:8123")).collect();
    let ch = connect(&urls).await?;
    let row = ch
        .query("SELECT hostName() AS node, count() AS total FROM numbers(?)")
        .bind(1000u64)
        .fetch_one::<Served>()
        .await?;
    println!("{} {}", row.node, row.total);
    Ok(())
}
```
The example chooses the node at start. When a later query fails with a network error or timeout, call `connect` again.

### Go
```bash
go get github.com/ClickHouse/clickhouse-go/v2
```
```go
package main

import (
	"context"
	"fmt"
	"log"
	"os"
	"strings"
	"time"

	"github.com/ClickHouse/clickhouse-go/v2"
)

func main() {
	nodes := os.Getenv("CH_NODES")
	if nodes == "" {
		nodes = "10.0.0.11,10.0.0.12,10.0.0.13"
	}
	var addr []string
	for _, n := range strings.Split(nodes, ",") {
		addr = append(addr, n+":9000")
	}
	db, err := clickhouse.Open(&clickhouse.Options{
		Addr:             addr,
		Auth:             clickhouse.Auth{Database: "app", Username: "app_ro", Password: os.Getenv("APP_RO_PASSWORD")},
		ConnOpenStrategy: clickhouse.ConnOpenInOrder, // or ConnOpenRoundRobin, ConnOpenRandom
		DialTimeout:      3 * time.Second,
		ReadTimeout:      70 * time.Second,
		MaxOpenConns:     5,
		MaxIdleConns:     5,
		ConnMaxLifetime:  10 * time.Minute, // returns to node 1 after a failover
	})
	if err != nil {
		log.Fatal(err)
	}
	defer db.Close()

	var node string
	var total uint64
	err = db.QueryRow(context.Background(), "SELECT hostName(), count() FROM numbers(?)", 1000).Scan(&node, &total)
	if err != nil {
		log.Fatal(err)
	}
	fmt.Println(node, total)
}
```
- The driver tries the next address by itself when it opens a connection. A query that breaks in the middle returns an error: repeat SELECTs in your code.
- `clickhouse.ConnOpenRoundRobin` spreads new connections over the nodes.
- For `database/sql` use `clickhouse.OpenDB` with the same options.

### clickhouse-client
On the command line, repeat `--host`. The first one that answers is used:
```bash
export CLICKHOUSE_PASSWORD=...
clickhouse-client --host 10.0.0.11 --host 10.0.0.12 --host 10.0.0.13 --user app_ro --database app
```
Or write `~/.clickhouse-client/config.xml` (`chmod 600`). Then `clickhouse-client` alone is enough:
```xml
<config>
    <hosts-and-ports><host>10.0.0.11</host></hosts-and-ports>
    <hosts-and-ports><host>10.0.0.12</host></hosts-and-ports>
    <hosts-and-ports><host>10.0.0.13</host></hosts-and-ports>
    <user>app_ro</user>
    <password>PASSWORD</password>
    <database>app</database>
    <!-- One fixed node: clickhouse-client --connection node2 -->
    <connections_credentials>
        <connection>
            <name>node2</name>
            <hostname>10.0.0.12</hostname>
            <user>app_ro</user>
            <password>PASSWORD</password>
            <database>app</database>
        </connection>
    </connections_credentials>
</config>
```
What works in 26.8:

| Form | Failover |
|---|---|
| `--host A --host B` | Yes |
| `<hosts-and-ports>` in the file | Yes |
| `clickhouse://A,B/app --user app_ro --password ...` | Yes |
| `clickhouse://app_ro:PASSWORD@A,B/app` | **No.** The second host is used with the user `default`, and the login fails |
| Several `<host>` or `<hostname>` lines | **No.** Only the first is used |

On a node, `./scripts/client.sh` connects to that node.

### curl
```bash
for h in 10.0.0.11 10.0.0.12 10.0.0.13; do
    curl -sf -m 3 -o /dev/null "http://$h:8123/replicas_status" && break
done
curl -sS --fail-with-body -m 70 "http://$h:8123/?database=app" \
    -H "X-ClickHouse-User: app_ro" -H "X-ClickHouse-Key: $APP_RO_PASSWORD" \
    --data-binary "SELECT hostName(), count() FROM numbers(1000) FORMAT JSONEachRow"
```
Do not put the password into the URL: URLs appear in log files.

### DBeaver
DBeaver uses the JDBC driver, and that accepts **one address**. Either connect to the proxy, or create one connection per node, named `clickhouse node 1` to `3`.

1. Database, New Database Connection, Analytical, **ClickHouse**.
2. Host: the proxy or a node. Port `8123`. Database `app`. User and password. SSL stays off.
3. Test Connection. DBeaver offers to download the driver.

The URL is `jdbc:clickhouse://10.0.0.11:8123/app`.

**Without internet access:**
1. On another machine, download `clickhouse-jdbc-<version>-all.jar` from [Maven Central](https://repo1.maven.org/maven2/com/clickhouse/clickhouse-jdbc/), and `slf4j-api-2.0.17.jar` from [there](https://repo1.maven.org/maven2/org/slf4j/slf4j-api/2.0.17/). The driver file does not contain SLF4J and stops with `NoClassDefFoundError: org/slf4j/LoggerFactory` without it.
2. Database, Driver Manager, ClickHouse, Edit, tab Libraries.
3. Remove the existing entries, Add File, choose both files. Driver class: `com.clickhouse.jdbc.Driver`.

DBeaver has no session by default, so a `SET` has no effect on the next query. Write `SELECT ... SETTINGS max_threads = 2`, or set the driver property `session_id` to any text. People should use a personal user with the role `analyst` ([USERS.md](USERS.md#create-a-person)).

The URL and the driver were tested with Java. The steps in the window are from the DBeaver and ClickHouse documentation, **not tested**.

### Other tools
From the documentation of the tools, not tested here. All of them accept one address: use the proxy.

| Tool | How |
|---|---|
| DataGrip | Data source ClickHouse, URL `jdbc:clickhouse://HOST:8123/app` |
| Grafana | Plugin `grafana-clickhouse-datasource`. Port 9000 with protocol Native, or 8123 with HTTP |
| Superset | `pip install clickhouse-connect`, URI `clickhousedb://app_ro:PASSWORD@HOST:8123/app` |
| Metabase | Database type ClickHouse, port 8123 |

Give each tool its own user, and a pool size that fits the formula above.

## Check the result

Which node answers:
```sql
SELECT hostName(), currentUser(), version();
```
Which nodes the queries went to in the last hour (as `admin`):
```sql
SELECT hostName() AS node, user, multiIf(interface = 1, 'native', interface = 2, 'HTTP', interface = 5, 'PostgreSQL', 'other') AS protocol,
       count() AS queries, uniq(client_name, http_user_agent) AS programs
FROM clusterAllReplicas('ch_cluster', system.query_log)
WHERE type = 'QueryFinish' AND is_initial_query AND event_time > now() - INTERVAL 1 HOUR
GROUP BY ALL ORDER BY queries DESC;
```
What runs now, and open connections:
```sql
SELECT hostName() AS node, user, count() AS running, formatReadableSize(sum(memory_usage)) AS memory
FROM clusterAllReplicas('ch_cluster', system.processes) GROUP BY ALL;

SELECT hostName() AS node, metric, value FROM clusterAllReplicas('ch_cluster', system.metrics)
WHERE metric IN ('TCPConnection', 'HTTPConnection');
```
`HTTPConnection` did not show idle connections in our test. Count those on the client machine: `ss -Htn state established '( dport = :8123 )' | wc -l`.

**Test the failover before you go live:** put an address that does not exist in first place. The application must still work, about 3 seconds slower at the start.

| Error | Meaning and fix |
|---|---|
| `Connection refused` | ClickHouse is not running on this node, or wrong port |
| Timeout, `No route to host` | The machine is down, or the firewall blocks your network. Check `APP_CIDR` |
| `AUTHENTICATION_FAILED` | Wrong password, **or** your address is not in the `HOST` list of the user |
| `TOO_MANY_SIMULTANEOUS_QUERIES` | The pools are too large together, or queries became slower. Look at `system.processes` first |
| `socket hang up`, `Connection reset`, only after a pause | The idle timeout of the client is longer than 10 seconds |
| `SESSION_IS_LOCKED` | Two queries share a session. Turn sessions off in the client |
| `TIMEOUT_EXCEEDED` | The query reached `max_execution_time`. Read less data, or raise it for this query. The upper limit is 300 s for `app_ro` and 3600 s for `app_rw` |
| `Multiple endpoints not supported` | The JDBC driver takes one address. See [POSTGRES_JDBC.md](POSTGRES_JDBC.md) |
