# ClickHouse web console

A web page to watch the cluster and, if you allow it, to change it. FastAPI with server-side HTML and a small script of its own. No external files, no telemetry, works without internet. Every page also works without JavaScript.

It is a **separate** project: it has its own compose file and is not part of `deploy.sh` or Ansible. The cluster does not need it. Remove it at any time.

People log in with their **own ClickHouse user**. ClickHouse decides what they see and may do. The console writes no password to disk.

| Page | What it answers |
|---|---|
| Overview | Is everything well? A list of what needs attention, with a link to the place |
| Metrics | Load, memory, CPU, inserts, errors over time |
| Queries | Running, patterns, slow, failed. What one query did |
| Errors | Errors and log lines, by time range |
| Storage | Disks, tables, columns, compression, parts, TTL, unused tables |
| Merges, Replication, Keeper | Background work, delay, queue, Keeper servers |
| Views, dictionaries | State and errors of views, dictionaries |
| Backups | Age, history, running backups |
| Users | Users, roles, rights, limits, activity |
| Server | Versions, settings that differ, obsolete settings |
| SQL, Operations, Recovery | See [Feature flags](#feature-flags) |

**Keys:** `Ctrl+K` searches pages, tables and users. In the SQL editor `Ctrl+Enter` runs, `Ctrl+Space` completes. Tables can be sorted, filtered and copied. The address of a page contains its filters, so you can send it to a colleague.

## Install
On any machine with Podman 4.9 or newer that reaches port 8123 of all nodes. An administration host is better than a database node.

It also needs `podman-compose` and, on Ubuntu, `iptables`. Without `iptables` the start fails with `netavark: No such file or directory`. Machines prepared with `scripts/host-setup.sh` have both. On another Ubuntu machine:
```bash
sudo apt-get install podman uidmap passt slirp4netns fuse-overlayfs dbus-user-session iptables pipx
pipx install podman-compose==1.6.0 && pipx ensurepath      # as the normal user, then log in again
```
As a normal user:
```bash
cd console
mkdir -p config
cp config.json.example config/config.json      # set clickhouse.nodes
podman compose up -d --build
podman ps                                       # healthy after about 30 seconds
sudo loginctl enable-linger "$USER"             # start at boot
systemctl --user enable podman-restart.service
```
Open it through an SSH tunnel: `ssh -L 8080:127.0.0.1:8080 <host>`, then http://localhost:8080. For more people use [HTTPS](#https).

### Air-gapped
Build on a machine with internet and the same CPU type, and copy the image:
```bash
podman compose build
podman save -o console.tar localhost/clickhouse-console:2.0
# copy console.tar and the directory console/ to the target, then there:
podman load -i console.tar
podman compose up -d --no-build
```
To build on the target instead, bring the base image and the Python packages:
```bash
podman save -o python.tar docker.io/library/python:3.13.18-slim-trixie
mkdir -p wheels
podman run --rm -v ./wheels:/w:Z -v ./requirements.txt:/r.txt:ro,Z docker.io/library/python:3.13.18-slim-trixie \
  pip download --only-binary :all: --require-hashes -r /r.txt -d /w
```
The build uses the directory `wheels/` when it contains files. The hashes are checked in both cases.

## Configuration
| File | Contents | Needed |
|---|---|---|
| `config/config.json` | Everything that is not secret. All keys are in `config.json.example` | Yes, but only `clickhouse.nodes` |
| `config/secret.json` | `monitor_user` and `monitor_password`, `tls_key_password` | No |

- An unknown key, a wrong type or a secret in `config.json` stops the start. The message names the key, never the value.
- Check without starting: `podman compose run --rm console /venv/bin/python -m app.main check`.
- Other paths: set `CONFIG_FILE` and `SECRET_FILE`, or start with `--config` and `--secrets`.
- Apply a change with `podman compose up -d --force-recreate`. Everybody has to log in again.

**The monitor account is optional.** With it, some harmless panels are read once for all people instead of once per person. Use the user `monitor` of the cluster: it must be allowed from the console host. See [Load](#load-on-clickhouse).

### Files and rights
The container runs as user 10001. On the host this is another number, so set the owner with `podman unshare`:
```bash
cp secret.json.example config/secret.json      # fill it in first
podman unshare chown 10001:10001 config/secret.json
podman unshare chmod 400 config/secret.json
chmod 644 config/config.json
```
The console does not start when others may read `secret.json`. To edit it later: `podman unshare vi config/secret.json`. The option `Z` in `compose.yml` sets the SELinux label. Never use `chmod 777` or `sudo chown`.

## Who can log in
ClickHouse sees the address of the **console host**, not of the browser. The user must be allowed from there:

| User | What to do |
|---|---|
| `admin` | The console host must be in `ADMIN_CIDR` in `cluster.env` |
| `app_rw`, `app_ro` | Works from `APP_CIDR`, but they see almost nothing. Do not use them for people |
| SQL users | `ALTER USER ayse ADD HOST IP '<console host>';` |

The firewall of every node must allow port 8123 from the console host.

Give people the roles from [docs/USERS.md](../docs/USERS.md#roles). `operator` is meant for the read pages. It does not see the details of users, for that grant `SHOW USERS` and `SHOW ROLES`. A part without rights shows a message, the rest of the page still works.

Users with `readonly = 1` can log in, but some pages fail while a node is down, because they may not send any setting. Prefer `readonly = 2`.

## Feature flags
Section `features` in `config.json`. Nobody can change them in the browser. The page Features shows the state.

| Flag | Allows | Risk |
|---|---|---|
| `sql_read` | SELECT, SHOW, EXPLAIN, estimate, CSV, with time, memory and row limits | Medium: people read data they have rights for and can load the cluster |
| `sql_write` | Every statement | High |
| `users` | Users, roles, grants, quotas, settings profiles, row policies | High |
| `operations` | Stop queries and mutations, SYNC and RESTART REPLICA, merges, fetches, OPTIMIZE, caches | Medium |
| `tables` | Drop, empty, TTL, partitions, indexes, projections, comments | High: deletes data |
| `backups` | Start or cancel a backup, restore into a new database | Medium: load and storage |
| `recovery` | `SYSTEM RESTORE REPLICA`, `SYSTEM DROP REPLICA` | High: wrong use loses replicas |
| `read_only` (top level) | `true` switches off everything except `sql_read` | |

Rules:
1. The default is off. The person responsible for the cluster decides, not the person who needs it once.
2. Turn on one flag, for a reason. Write down who asked and until when.
3. Turn `tables`, `sql_write` and `recovery` off again when the work is done.
4. A flag gives no rights. It only shows a form. Limit the rights of the ClickHouse user as well.
5. During an incident or an upgrade set `read_only` to `true`.

The console cannot stop or restart a server. Use `scripts/deploy.sh`.

## How a change works
1. You fill in a form. The console builds the SQL and checks it.
2. A confirmation page shows the SQL and the node. Generated or typed passwords are hidden. For deletions you type the name.
3. The change runs once. The confirmation expires after 10 minutes or after use.
4. The result page shows each statement. If a step fails, the steps that need it do not run.

If a node does not answer in time, the page says **may have been executed**. Check before you repeat it. The console never sends a statement twice.

| Topic | Behaviour |
|---|---|
| `ON CLUSTER` | Added only for tables outside `Replicated` databases |
| Several shards | OPTIMIZE and DROP PARTITION run on one node of every shard. A shard without a reachable node stops the change before it starts |
| Users in XML files | Shown, but not editable. Change `20-users.xml` or `secrets.env` |
| Passwords | At least 16 characters, or generated and shown once. Only a salted hash is sent |
| New password | Add the new one, switch the application, then remove the old one |
| Row policies | One policy per table shows all rows to everybody else. The console adds each restricted role to its exceptions |
| Backups | `manual-<time>`, always full. The scheduled backup does not use or delete them |
| TTL | At most 10000 days. Longer values overflow `DateTime` in 2106, and ClickHouse then deletes all rows |
| Recovery | Drop: refused while the replica is active or its node answers. Restore: refused unless the table is read-only |
| Restore | Only into a new `Replicated` database, like `scripts/restore.sh` |

## Load on ClickHouse
The console asks only when somebody opens a page. There is no background work.

| Protection | Value |
|---|---|
| Same panel, same person | Answer is kept for 5 seconds to 1 hour, depending on the panel |
| Many people at once | One query, the others wait for its answer |
| Queries at the same time | 6 for the whole console (`limits.concurrent_queries`) |
| Each query of a page | 10 seconds, 2 threads, 512 MB, low priority |
| Log tables | Always with a date range and a `LIMIT`. Never on the overview |
| Automatic refresh | Off. If on: 30 seconds or slower, only while the tab is visible, stops after 15 minutes without activity, waits longer after errors, does not extend the session |

Answers are kept **per user**, because rights differ. With a monitor account these are shared by all: health of the nodes, charts, age of the backup, disks, Keeper, versions.

### Measured
Three small test servers with ClickHouse 26.8 and little data, from `system.query_log`. All viewers used **the same ClickHouse account** and no monitor account.

| Automatic refresh every 30 seconds | Queries per minute | Rows read per minute | ClickHouse CPU per minute, all nodes |
|---|---|---|---|
| Overview, 1 viewer | 25 | 17,000 | 0.21 s |
| Overview, 20 viewers | 25 | 35,000 | 0.39 s |
| Running queries, 20 viewers | 26 | 26 | 0.09 s |

20 viewers cause as many queries as one. With 20 **different** accounts the cache is separate, so expect up to 20 times the numbers of one viewer. The monitor account avoids that for the whole overview.

| Page, opened once with an empty cache | Queries | Rows read | ClickHouse CPU |
|---|---|---|---|
| Overview | 12 | 8,800 | 0.14 s |
| Metrics, 1 hour | 3 | 800 | 0.06 s |
| Query patterns, 1 day | 1 | 8,200 | 0.03 s |
| Errors | 10 | 8,300 | 0.03 s |
| Storage | 4 | 7 | 0.05 s |
| Replication | 12 | 15 | 0.03 s |
| Settings of all nodes | 29 | 27,000 | 0.12 s |

No query of a page used more than 16 MB. Pages with log tables read more on a busy cluster: the time range and the 10 second limit bound them.

The console itself used 0.3 s CPU per minute with 20 viewers. Memory: 42 MB after the start, 75 MB after long use of all pages. The container limit is 256 MB.

## HTTPS
Without HTTPS the ClickHouse password crosses the network as plain text. Never set `CONSOLE_BIND` to a network address without it.

**Reverse proxy** (recommended). Add the name to `web.allowed_hosts` and keep the `Host` header. Example for nginx on the same machine:
```nginx
server {
    listen 443 ssl;
    server_name console.example.internal;
    ssl_certificate     /etc/nginx/console.crt;
    ssl_certificate_key /etc/nginx/console.key;
    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_read_timeout 620s;
    }
}
```
Log in once through the proxy and look at `address` in the audit log. Set `web.trusted_proxies` to it. The log then shows the real client addresses.

**Without a proxy:** put the files into `config/`, set `web.tls_cert` to `/config/console.crt` and `web.tls_key` to `/config/console.key`, and give the key the rights of a [secret](#files-and-rights). A password of the key goes into `secret.json`. Start with `CONSOLE_BIND=0.0.0.0 podman compose up -d`.

The way from the console to ClickHouse is plain HTTP like everything else in this cluster. Keep it in the private network.

## Security
| Protection | Detail |
|---|---|
| Passwords | In memory only, for the length of the session. A restart logs everybody out |
| Session | Random ID, new at each login. Cookie is HttpOnly, SameSite=Strict, Secure |
| Forms | Token and Origin check on every POST |
| Login | 5 failed attempts per user and address, 30 per address, in 5 minutes |
| Browser | Strict Content-Security-Policy: only the three files of the console itself, no inline scripts, no frames, no caching |
| SQL | Names and values are quoted in one place, `app/sqlgen.py`. Row policy conditions and free SQL are shown before they run |
| Read-only SQL | `readonly = 1`, and only statements that read. The second check is needed because ClickHouse permits BACKUP and KILL QUERY with `readonly = 1` |
| Limits | The console never raises a limit of the account. It only lowers it |
| Container | User 10001, read-only file system, no capabilities, memory and process limit |

A person who controls the console host can read the passwords of people who are logged in. Protect it like an administration host.

## Audit log
One JSON line per login, change and SQL query: `podman logs clickhouse-console | grep '"audit"'`.
```json
{"audit": "change", "time": "2027-01-10T09:12:44Z", "user": "ayse", "address": "10.0.2.15", "feature": "tables", "result": "ok", "node": "10.0.0.11", "query_id": "console-5f0c...", "sql": "TRUNCATE TABLE `app`.`events`"}
```
- Text from the SQL page is **not** written, only its SHA-256 and the query ID, because it can contain passwords.
- ClickHouse has the same query ID in `system.query_log`, for 14 days. The `log_comment` starts with `console`, except those of users with `readonly = 1`.
- The log is limited to 20 MB. Send it to your log system if you must keep it.

## Upgrade
```bash
podman compose build --pull && podman compose up -d
```
From version 1: move the values of `console.env` to `config/config.json`, then delete `console.env`. The names are in `config.json.example`.

New Python packages: change `requirements.in`, run the command in the first lines of `requirements.txt`, run the tests, build. To go back, start the old image. The console has no data of its own.

Tests:
```bash
uv venv && uv pip install -r requirements.txt pytest
.venv/bin/python -m pytest tests                            # no cluster needed
CONSOLE_TEST_NODES=10.0.0.11,10.0.0.12,10.0.0.13 CONSOLE_TEST_PASSWORD=... CONSOLE_TEST_BACKUP=1 .venv/bin/python -m pytest tests
```
The last command creates and deletes the databases `console_test*` and users `console_*`. Use a test cluster. It leaves one small `manual-` backup in S3.

## Troubleshooting
| Problem | Solution |
|---|---|
| `Configuration error` in `podman logs` | The message names the file and the key |
| `secret.json has mode ...` or `is not readable for UID 10001` | See [Files and rights](#files-and-rights) |
| `Invalid host header` | Add the name in the address bar to `web.allowed_hosts` |
| "Your browser did not send the cookie back" | You use plain HTTP with another name than localhost. Use the tunnel or HTTPS |
| "The request did not come from this site" | The proxy changes the `Host` header, see the example |
| "Wrong user name or password" but the password is right | The user may not log in from the console host, see [Who can log in](#who-can-log-in) |
| "ClickHouse is not reachable from the console" | Firewall or `clickhouse.nodes`. Test on the host: `curl http://10.0.0.11:8123/ping` |
| A node is Down, but it runs | Only the console cannot reach it. Same test |
| "You do not have the rights for this part" | Grant the role `operator`, or ignore that part |
| `TOO_MANY_SIMULTANEOUS_QUERIES` | The user has other queries running. Wait, or raise `max_concurrent_queries_for_user` in the profile of the user |
| Everybody is logged out | The console was restarted. This is normal |

## Limits
- One process, one instance. Do not start several behind a load balancer: sessions are in memory.
- No alerts. The charts show what ClickHouse keeps in its own log tables. Use Prometheus for alerts ([monitoring/](../monitoring)).
- The history of the SQL page is gone after logout.
- Results are kept in memory, up to `limits.max_response_mb`. The CSV download is streamed.
- CSV values are not changed. A spreadsheet program may run a value that starts with `=` as a formula.

## Tested
Unit tests, and integration tests against three servers with ClickHouse 26.8.73.10 and 26.12.5.12. Dropping and restoring a replica was done by hand on 26.8.

Rootless Podman, with the steps of this document: Ubuntu 24.04 (Podman 4.9.3) and Rocky Linux 9 (Podman 5.8.2), both as test machines in containers. Build, rights of `secret.json`, health check, login, all main pages, an SQL query, a confirmed change, and the automatic start after the user session was restarted.

## Not tested
- SELinux and AppArmor in enforcing mode, and a reboot of a real machine.
- Backup, restore and cancelling a backup from version 2 of the console: the test servers had no S3.
- Several shards. The rules for shards are only covered by unit tests with a simulated server.
- A cluster with much data, a screen reader, Firefox and Safari. Pages were checked in Chrome.
