# JDBC and the PostgreSQL protocol

Two different things that are often mixed up:

| | A. ClickHouse JDBC driver | B. PostgreSQL protocol |
|---|---|---|
| Port | 8123 (HTTP), open already | 9005, **off** in this project |
| Driver | `clickhouse-jdbc` | Any PostgreSQL driver: `psql`, pgJDBC, psycopg |
| Made for | Java, DBeaver, BI tools | Programs that can **only** speak PostgreSQL |
| State | Complete | Many PostgreSQL features are missing |

**Recommendation: use A.** JDBC does not need the PostgreSQL protocol.

How to read this document: "tested" means tested by us with ClickHouse 26.8.73.10. "Docs" means it is only from the [ClickHouse documentation](https://clickhouse.com/docs/interfaces/postgresql).

## Which one

| Your case | Use |
|---|---|
| Java or Kotlin application | A |
| DBeaver, DataGrip, Metabase and other tools with a ClickHouse driver | A |
| Python, Node.js, Go, Rust | The native libraries in [CONNECTING.md](CONNECTING.md) |
| A program with only a PostgreSQL driver, simple SELECTs | B |
| A BI tool with only a PostgreSQL connection | Try B in a test. Listing tables will probably fail |
| You need transactions | Neither. ClickHouse is the wrong database for it |
| Queries from PostgreSQL to ClickHouse tables | Neither. Look for a foreign data wrapper |

## A. JDBC over HTTP

### Driver and URL
Maven: `com.clickhouse:clickhouse-jdbc:0.11.3`, classifier `all`, plus `org.slf4j:slf4j-api`. Class: `com.clickhouse.jdbc.Driver`.
```
jdbc:clickhouse://10.0.0.11:8123/app
jdbc:ch:http://10.0.0.11:8123/app?socket_timeout=70000
```
**The driver accepts one address.** `jdbc:ch:http://a:8123,b:8123/app` fails with `Multiple endpoints not supported` (tested). Many examples on the internet are for the old driver V1. So there are two ways:

| Way | Good | Bad |
|---|---|---|
| HAProxy in front ([how](CONNECTING.md#haproxy)) | No code. Works for DBeaver and BI tools | More machines |
| One pool per node in the application (below) | No extra machine | Some code |

### Properties

| Property | Value | Meaning |
|---|---|---|
| `connection_timeout` | `3000` | Milliseconds to open a connection |
| `socket_timeout` | `70000` for `app_ro`, `310000` for `app_rw` | Milliseconds to wait for data. The default 0 waits forever |
| `http_keep_alive_timeout` | `8000` | Milliseconds. Below the 10 s of the server |
| `max_open_connections` | default 10 | HTTP connections of one client |
| `clickhouse_setting_<name>` | For example `clickhouse_setting_max_execution_time=30` | A ClickHouse setting for every query |

Properties in the URL win over those in the `Properties` object (docs).

### Failover and HikariCP
Tested with HikariCP 6.3.0 and Java 21:
```java
import com.clickhouse.jdbc.DataSourceImpl;
import com.zaxxer.hikari.*;
import java.sql.*;
import java.util.*;

public class ChExample {
    static HikariDataSource pool(String host) throws SQLException {
        Properties p = new Properties();
        p.setProperty("user", "app_ro");
        p.setProperty("password", System.getenv("APP_RO_PASSWORD"));
        p.setProperty("connection_timeout", "3000");          // ms, opening a TCP connection
        p.setProperty("socket_timeout", "70000");             // ms, max_execution_time is 60 s
        p.setProperty("http_keep_alive_timeout", "8000");     // ms, below the 10 s of the server
        HikariConfig c = new HikariConfig();
        c.setPoolName("clickhouse-" + host);
        c.setDataSource(new DataSourceImpl("jdbc:ch:http://" + host + ":8123/app", p));
        c.setMaximumPoolSize(5);
        c.setMinimumIdle(0);
        c.setConnectionTimeout(10_000);
        c.setMaxLifetime(300_000);
        c.setInitializationFailTimeout(-1);                   // start even when this node is down
        return new HikariDataSource(c);
    }

    final List<HikariDataSource> pools = new ArrayList<>();
    volatile int active = 0;

    ChExample(String... hosts) throws SQLException { for (String h : hosts) pools.add(pool(h)); }

    interface Work<T> { T run(Connection c) throws SQLException; }

    /** For SELECT only: the work runs again on the next node after a connection error. */
    <T> T read(Work<T> work) throws SQLException {
        SQLException last = null;
        for (int i = 0; i < pools.size(); i++) {
            int n = active;
            try (Connection c = pools.get(n).getConnection()) {
                return work.run(c);
            } catch (SQLException e) {
                if (e.getErrorCode() > 0) throw e;            // a ClickHouse error code: no failover
                last = e;
                if (active == n) active = (n + 1) % pools.size();
            }
        }
        throw last;
    }

    public static void main(String[] a) throws Exception {
        String nodes = System.getenv().getOrDefault("CH_NODES", "10.0.0.11,10.0.0.12,10.0.0.13");
        ChExample ch = new ChExample(nodes.split(","));
        System.out.println(ch.<String>read(c -> {
            try (PreparedStatement s = c.prepareStatement("SELECT hostName(), count() FROM numbers(1000) WHERE number < ?")) {
                s.setLong(1, 500);
                try (ResultSet r = s.executeQuery()) { r.next(); return r.getString(1) + " " + r.getLong(2); }
            }
        }));
        try { ch.read(c -> c.createStatement().executeQuery("SELECT nope")); }
        catch (SQLException e) { System.out.println("code " + e.getErrorCode() + " state " + e.getSQLState() + " active " + ch.active); }
        ch.pools.forEach(HikariDataSource::close);
    }
}
```

| HikariCP setting | Value | Why |
|---|---|---|
| `maximumPoolSize` | See the [formula](CONNECTING.md#how-large) | Limits the queries at the same time |
| `minimumIdle` | 0 | No idle connections to nodes you do not use |
| `maxLifetime` | 5 minutes | New connections find the current state |
| `connectionTimeout` | 10 s | Waiting for a free connection, and for a node that does not answer |
| `initializationFailTimeout` | -1 | The application starts when one node is down |

- **Leave `autoCommit` at true.** The driver has no transactions: `setAutoCommit(false)` fails (tested). In Spring, do not use `@Transactional` with this data source.
- The example stays on the new node after a failover. Restart the application, or set `active` back to 0 at a quiet time.
- `getErrorCode()` is the ClickHouse error code, for example 47 for an unknown column. In that case another node does not help.
- Write with `addBatch` and `executeBatch`, 10,000 rows or more. After a broken connection, repeat the same batch with the same `insert_deduplication_token` ([why](CONNECTING.md#what-failover-means-for-your-data)).
- Lists of tables and columns (`DatabaseMetaData`) work (tested). DBeaver needs them.

DBeaver step by step: [CONNECTING.md](CONNECTING.md#dbeaver).

## B. PostgreSQL protocol

### Turn it on
Four steps. Nothing else in the project depends on this port.

**1. Change the configuration** in `clickhouse/config.d/10-network.xml`. Replace the line
```xml
    <postgresql_port remove="1"/>
```
with
```xml
    <postgresql_port>9005</postgresql_port>
```
The server then listens on the address of the node and on localhost, as for the other ports. `compose.yml` needs no change, because the containers use the host network.

**2. Bring the file to all nodes and open the firewall.** This depends on how you installed:

| Installed | File | Firewall |
|---|---|---|
| By hand | Change it once, copy it to every node, `deploy.sh` node by node | `ufw` or `firewall-cmd` on every node, below |
| [Generator](GENERATOR.md) | Change it in the **repository**, run `render` again with the same options, copy the result. Do not edit the generated files | Same as by hand. The generator does not manage the firewall |
| [Ansible](../ansible/README.md) | Change it in the repository | `ch_extra_client_ports: [9005]` in `group_vars/all.yml` |

By hand, on every node:
```bash
# Ubuntu, Debian
sudo ufw allow proto tcp from 10.0.1.0/24 to any port 9005 comment ch-postgres

# RHEL family, SUSE
sudo firewall-cmd --permanent --add-rich-rule='rule family="ipv4" source address="10.0.1.0/24" port port="9005" protocol="tcp" accept'
sudo firewall-cmd --reload
```
`10.0.1.0/24` is the network of the programs that need it. Never open the port to everyone. `host-setup.sh` does not know this port, but running it again keeps the rule.

Then deploy, **one node after the other**:
```bash
./scripts/deploy.sh 1 && ./scripts/healthcheck.sh       # then 2, then 3
```
With Ansible one command does both. It restarts the nodes one at a time and waits for the others to be healthy:
```bash
ansible-playbook site.yml
```
`ch_extra_client_ports` opens the port for `ch_app_cidr`, `ch_admin_cidr` and, with Langfuse, `ch_langfuse_cidr`. If that is too much, leave the variable empty and add one rule by hand.

**3. Create a user.** The existing users **cannot log in** on this port, see [below](#passwords). As `admin`, on one node:
```sql
CREATE USER reports_pg IDENTIFIED WITH scram_sha256_password BY 'a-long-random-password'
    HOST IP '10.0.1.0/24' SETTINGS PROFILE 'app_ro';
GRANT SELECT, SHOW ON app.* TO reports_pg;
```

**4. Check** from a client machine, for each node:
```bash
psql "host=10.0.0.11 port=9005 user=reports_pg dbname=app sslmode=disable" -c "SELECT hostName(), currentUser()"
```
On the node, `ss -ltn | grep 9005` shows the port, and the server log has `Listening for PostgreSQL compatibility protocol`.

**Turn it off:** put the old line back, deploy node by node, and delete the firewall rules yourself. Ansible and `host-setup.sh` only add rules.

### Passwords
All tested:

| Password type | On port 9005 | On the wire | On HTTP and native |
|---|---|---|---|
| `sha256_password`: **all built-in users**, and the users in USERS.md | **Fails**: `Authentication method is not supported` | Not sent | Works |
| `scram_sha256_password` | Works | Not sent, only a proof | Works |
| `double_sha1_password` | Fails | Not sent | Works |
| `plaintext_password` | Works | **Clear text** | Works. Never use it |
| sha256 and scram together | Works | Not sent, only a proof | Works |

To let an existing SQL user use both, add a second method. The password can be the same:
```sql
ALTER USER ayse ADD IDENTIFIED WITH scram_sha256_password BY 'the-password';
```
The built-in users are in an XML file and can only change there. Do not change them for this. Create a separate SQL user.

The server does not send the last message of the SCRAM login. A client with `require_auth=scram-sha-256` (libpq) therefore refuses the connection. Leave that option out.

### Connection strings

**psql**, with failover:
```bash
psql "host=10.0.0.11,10.0.0.12,10.0.0.13 port=9005 user=reports_pg dbname=app sslmode=disable connect_timeout=3"
```

**pgJDBC** 42.7.7:
```
jdbc:postgresql://10.0.0.11:9005,10.0.0.12:9005,10.0.0.13:9005/app?sslmode=disable&binaryTransfer=false&prepareThreshold=0&connectTimeout=3&socketTimeout=70
```

| Parameter | Needed | Why |
|---|---|---|
| `sslmode=disable` | **Yes** | The default `prefer` fails without TLS on the server: `Remote host terminated the handshake` |
| `binaryTransfer=false` | **Yes** | Otherwise numbers as parameters fail: `Binary format parameters are not supported` |
| `prepareThreshold=0` | **Yes** | Otherwise the driver breaks when the same statement runs several times (`NoSuchElementException`) |
| `connectTimeout`, `socketTimeout` | Recommended | Seconds, not milliseconds |
| `loadBalanceHosts=true` | Optional | Chooses a random node for each connection |
| `targetServerType` | **Leave it out** | `primary` and `preferSecondary` fail: they ask `SHOW transaction_read_only` |
| `preferQueryMode=simple` | **Do not use** | Numbers as parameters fail: `Unknown data type family: int4` |

**HikariCP does not start with pgJDBC** (tested, 6.3.0): it asks for the transaction isolation level, which ClickHouse does not know. Use the ClickHouse driver from part A for pools.

**psycopg** 3 (`pip install 'psycopg[binary,pool]'`):
```python
import os
import psycopg
from psycopg_pool import ConnectionPool

nodes = os.environ.get("CH_NODES", "10.0.0.11,10.0.0.12,10.0.0.13")
pool = ConnectionPool(
    f"host={nodes} port=9005 dbname=app user=reports_pg sslmode=disable connect_timeout=3",
    kwargs={"password": os.environ["PG_PASSWORD"], "autocommit": True, "cursor_factory": psycopg.ClientCursor},
    min_size=1, max_size=5, open=True)

with pool.connection() as conn:
    print(conn.execute("SELECT hostName(), count() FROM numbers(1000) WHERE number < %s", (500,)).fetchone())
pool.close()
```
- `ClientCursor` puts the parameters into the text of the query. With the normal cursor, numbers fail with `Binary format parameters are not supported`. The other solution is `%t` instead of `%s`.
- `autocommit=True`, because there are no transactions.
- `load_balance_hosts=random` works. `target_session_attrs=read-write` fails.

### What works

| Feature | Result (tested) |
|---|---|
| SELECT, INSERT, CREATE, DROP | Works. The SQL is **ClickHouse SQL**, not PostgreSQL SQL |
| Limits, quotas, `query_log` | Work as for other protocols. `interface = 5` in `query_log` |
| Several statements in one query | Works |
| Error, then next query on the same connection | Works. The SQLSTATE is always generic, so do not decide by it |
| Cancel | Works: the query stopped after 1 second |
| Parameters, prepared statements | Only as text, see above |
| `BEGIN`, `COMMIT`, `ROLLBACK` | **Accepted by some drivers, but without effect.** After INSERT and ROLLBACK the row is still there |
| `START TRANSACTION`, `SAVEPOINT` | Error |
| Server-side cursors | Fail: psycopg named cursors, pgJDBC `setFetchSize` with `autoCommit=false`. Large results must fit into the memory of the client |
| `COPY table FROM STDIN` | Works with tab-separated text. psql prints `COPY 0` although the rows are stored |
| `COPY table TO STDOUT` | Tab-separated text in psql |
| `COPY` with CSV, `COPY (SELECT ...)` | Fails or is ignored in this version. The documentation describes both, so a later version may have them |
| psql `\d`, `\dt` | Work |
| psql `\l` | Fails |
| List of schemas, tables, columns in JDBC (`DatabaseMetaData`) | **Fails**: `current_catalog` is unknown. DBeaver and most BI tools use it |
| `SET search_path`, `SHOW server_version`, `current_schema()`, `::int4` | Fail |
| TLS | Works when the server has a certificate (tested on a separate server). This project has none |

| ClickHouse type | Arrives as |
|---|---|
| `Bool`, `Int8` to `Int64`, `Float`, `Decimal`, `Date`, `UUID` | The matching type |
| **`UInt64`**, for example `count()` | **Text.** Write `count()::Int64` to get a number |
| `DateTime`, `DateTime64` | Text |
| `Array`, `Map` | Text such as `[1,2]` |
| `NULL` | NULL |

### Security

| Topic | Meaning |
|---|---|
| Clear text | With SCRAM the password is safe on the wire, but **queries and results are not encrypted**. Same as HTTP and native here |
| One more open port | Open it only to the machines that need it, and turn it off when nobody uses it |
| Failed logins | In the error log as `PostgreSQLHandler ... Authentication failed`. The text `AUTHENTICATION_FAILED` is **not** in the line, so searches for it miss these |
| Rights | The same grants, `HOST` rules and limits apply. Use a read-only user |
| TLS | Needs a certificate and an `<openSSL>` section, which changes the whole project. Clients that do not ask for TLS are still accepted (tested) |

### Problems

| Message | Fix |
|---|---|
| `Authentication method is not supported` | The user has no SCRAM password. See [passwords](#passwords) |
| `Invalid user or password` | Wrong password, or the address is not in `HOST IP` |
| `SSL error: Remote host terminated the handshake` | `sslmode=disable` |
| `Database reports_pg does not exist` | No database in the URL. PostgreSQL clients then use the user name |
| `Binary format parameters are not supported` | `binaryTransfer=false` (pgJDBC), `ClientCursor` (psycopg) |
| `Named portals are not supported` | Do not use `setFetchSize`, or keep `autoCommit=true` |
| `Connection refused` | This node still runs the old configuration. Run `deploy.sh` on it |
| Timeout | Firewall |
