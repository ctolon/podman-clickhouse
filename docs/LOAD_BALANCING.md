# Load balancing

A production setup with **HAProxy 3.2 LTS** and **keepalived**: one address for all clients, no single point of failure. The files below are also in [`examples/load-balancer/`](../examples/load-balancer/).

## Do you need it?
Applications you write can try the three nodes themselves, see [CONNECTING.md](CONNECTING.md). That needs no extra machine. Use a load balancer when:

- programs accept only one address (BI tools, DBeaver, JDBC),
- many teams connect, and you want one place for limits, TLS, logs and maintenance,
- heavy reads should use all nodes.

| Product | Verdict |
|---|---|
| **HAProxy** | **Recommended.** Checks replication and not only the port, queues requests, drains nodes, reloads without interruption, has metrics, handles HTTP and the native protocol |
| nginx (free version) | No active health checks. A node that is behind still gets queries |
| chproxy | Good for limits and caching per ClickHouse user. HTTP only. Can run behind HAProxy |
| Cloud load balancer | Right choice where virtual IPs are not possible. Use the health check `GET /replicas_status` on port 8123 for all ports |
| Kubernetes Service, DNS | Not enough: no check of the replication state |

## Architecture
```
                 clients
                    |
          virtual IP 10.0.1.30            keepalived
            /               \
   lb1 10.0.1.31        lb2 10.0.1.32     HAProxy, the same file on both
            \               /
   node1 10.0.0.11   node2 10.0.0.12   node3 10.0.0.13
```
Two small machines are enough (1 CPU, 1 GB). Do not use the ClickHouse nodes: the ports are the same, and the proxy would fail together with a node.

| Port | For | Behavior |
|---|---|---|
| **8123** | HTTP, reads and writes. The default | One active node: 1, then 2, then 3. A client always reads its own writes |
| **8124** | HTTP, heavy reads | The node with the fewest requests. Data can be a moment behind |
| **9000** | Native: `clickhouse-client`, Go, Python driver | One active node, like 8123 |
| 8405 | `/healthz`, `/metrics` (Prometheus), `/` (status page) | Only for monitoring |

Langfuse keeps its own proxy, because it prefers node 2: [LANGFUSE.md](LANGFUSE.md).

## haproxy.cfg
Save as `haproxy/haproxy.cfg`. Change the node addresses, and the networks in the lines `acl allowed` and `acl monitoring`.
```haproxy
# HAProxy 3.2 LTS in front of the ClickHouse cluster. Explained in docs/LOAD_BALANCING.md
# Change: the node addresses (5 places) and the networks in the two "allowed" / "monitoring" lines.
#   8123  HTTP, one active node: node 1, then 2, then 3. The default for reads and writes
#   8124  HTTP, spread over all healthy nodes. Reads that may be a moment behind
#   9000  native protocol, one active node
#   8405  health and metrics
global
    log stdout format raw local0 info
    maxconn 4000
    # Commands for maintenance: drain, disable, show
    stats socket /run/haproxy/admin.sock mode 600 level admin
    # After a reload, old processes finish running queries for at most this time
    hard-stop-after 10m
    ssl-default-bind-options ssl-min-ver TLSv1.2 no-tls-tickets

defaults base
    log global
    option dontlognull
    # Finds dead peers during long silent queries
    option clitcpka
    option srvtcpka
    timeout connect 3s
    timeout check 3s
    # Time without a single byte. Longer than the longest query (max_execution_time of app_rw is 300 s)
    timeout client 310s
    timeout server 310s
    # Waiting for a free slot (maxconn of the server). Then the client gets 503
    timeout queue 30s
    timeout http-request 10s
    # Idle client connections. Clients should close theirs after 8 s
    timeout http-keep-alive 10s
    # A failed CONNECTION is tried again on another node. A query that was sent is never repeated
    retries 2
    option redispatch 1
    default-server check port 8123 inter 3s fastinter 1s downinter 3s fall 3 rise 5 on-marked-down shutdown-sessions

# ---- HTTP ----
defaults http from base
    mode http
    option forwardfor
    # Not "option httplog": it writes the whole URL, and clients may put passwords and SQL there
    log-format "%ci:%cp [%tr] %ft %b/%s %TR/%Tw/%Tc/%Tr/%Ta %ST %B %ts %ac/%fc/%bc/%sc/%rc %sq/%bq %HM %HPO"

frontend http_primary from http
    bind :8123
    # TLS for clients outside the private network. The file holds certificate and key:
    # bind :8443 ssl crt /usr/local/etc/haproxy/clickhouse.pem alpn http/1.1
    acl allowed src 10.0.0.0/16 127.0.0.0/8
    tcp-request connection reject if !allowed
    http-response set-header X-Served-By %s
    # When EVERY replica is behind or read-only, old data is better than no data
    use_backend be_http_any if { nbsrv(be_http_primary) eq 0 }
    default_backend be_http_primary

frontend http_read from http
    bind :8124
    acl allowed src 10.0.0.0/16 127.0.0.0/8
    tcp-request connection reject if !allowed
    http-response set-header X-Served-By %s
    use_backend be_http_any if { nbsrv(be_http_read) eq 0 }
    default_backend be_http_read

# /replicas_status answers 503 while a replica is too far behind
backend be_http_primary from http
    option httpchk GET /replicas_status
    http-check expect status 200
    server node1 10.0.0.11:8123 maxconn 100
    server node2 10.0.0.12:8123 maxconn 100 backup
    server node3 10.0.0.13:8123 maxconn 100 backup

backend be_http_read from http
    balance leastconn
    option httpchk GET /replicas_status
    http-check expect status 200
    # slowstart: a restarted node has cold caches and gets its full share only after a minute
    default-server slowstart 60s
    server node1 10.0.0.11:8123 maxconn 40
    server node2 10.0.0.12:8123 maxconn 40
    server node3 10.0.0.13:8123 maxconn 40

# /ping only says that the server runs
backend be_http_any from http
    option httpchk GET /ping
    http-check expect status 200
    server node1 10.0.0.11:8123 maxconn 60
    server node2 10.0.0.12:8123 maxconn 60 backup
    server node3 10.0.0.13:8123 maxconn 60 backup

# ---- Native protocol ----
defaults tcp from base
    mode tcp
    option tcplog
    # Pools keep native connections open
    timeout client 1h
    timeout server 1h

frontend native from tcp
    bind :9000
    acl allowed src 10.0.0.0/16 127.0.0.0/8
    tcp-request connection reject if !allowed
    use_backend be_native_any if { nbsrv(be_native_primary) eq 0 }
    default_backend be_native_primary

backend be_native_primary from tcp
    option httpchk GET /replicas_status
    http-check expect status 200
    server node1 10.0.0.11:9000 maxconn 300
    server node2 10.0.0.12:9000 maxconn 300 backup
    server node3 10.0.0.13:9000 maxconn 300 backup

backend be_native_any from tcp
    option httpchk GET /ping
    http-check expect status 200
    server node1 10.0.0.11:9000 maxconn 300
    server node2 10.0.0.12:9000 maxconn 300 backup
    server node3 10.0.0.13:9000 maxconn 300 backup

# ---- Health and metrics ----
frontend monitoring from base
    mode http
    bind :8405
    no log
    acl monitoring src 10.0.0.0/16 127.0.0.0/8
    # 503 when this proxy reaches no node at all. keepalived asks this
    monitor-uri /healthz
    monitor fail if { nbsrv(be_http_any) eq 0 }
    http-request deny if !monitoring
    http-request use-service prometheus-exporter if { path /metrics }
    stats enable
    stats uri /
```

### Why it is built like this
| Decision | Reason |
|---|---|
| Check `/replicas_status`, not `/ping` | `/ping` answers although the node is read-only or hours behind |
| Second backend `be_http_any` | If all replicas are behind at the same time, a strict check would remove all of them. Reads then still work |
| `retry-on` is not set | HAProxy repeats only failed connections. A query that was sent may have been executed, so only the client can decide |
| `maxconn` per node | More requests wait in HAProxy for up to 30 s, instead of failing with `TOO_MANY_SIMULTANEOUS_QUERIES`. Keep the sum below `max_concurrent_queries` (150 on 12 GB). Limits per user still apply in ClickHouse |
| Own log format | The usual one contains the complete URL, and with it `password=` and the SQL |
| `timeout server` 310 s | Must be longer than the longest silent query. Raise it if users raise `max_execution_time` |
| `on-marked-down shutdown-sessions` | Clients of a frozen node get an error at once and can repeat, instead of waiting 310 s |
| `slowstart` on 8124 | A restarted node has empty caches |

**Sizes.** The values fit nodes with 12 GB and 4 CPU. For others, take `max_concurrent_queries` from `./generator/chgen.py plan` and set the `maxconn` values of 8123 to 65%, of 8124 to 25% and of `be_http_any` to 40% of it.

## compose.yml
Save next to the directory `haproxy/`.
```yaml
# On each load balancer machine, as a normal user: podman compose up -d
name: clickhouse-lb

x-podman:
  in_pod: false

services:
  haproxy:
    image: docker.io/library/haproxy:3.2.29-alpine
    container_name: clickhouse-lb
    network_mode: host                    # ClickHouse and the logs see real addresses
    restart: always
    read_only: true
    tmpfs: ["/run/haproxy:rw,nosuid,nodev,noexec,size=1m,mode=1777"]
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    ulimits:
      nofile: { soft: 16384, hard: 16384 }
    mem_limit: 512m
    pids_limit: 128
    stop_grace_period: 60s                # running queries may finish
    volumes:
      - ./haproxy:/usr/local/etc/haproxy:ro,z      # the directory, so that a reload sees a replaced file
    healthcheck:
      test: ["CMD", "wget", "-qO", "/dev/null", "http://127.0.0.1:8405/metrics"]
      interval: 30s
      timeout: 5s
      retries: 3
    logging:
      driver: k8s-file
      options: { max-size: 100m }
```
On both machines, as a normal user:
```bash
podman run --rm -v ./haproxy:/usr/local/etc/haproxy:ro,z --tmpfs /run/haproxy docker.io/library/haproxy:3.2.29-alpine \
    haproxy -c -f /usr/local/etc/haproxy/haproxy.cfg     # must print nothing or "valid"
podman compose up -d
sudo loginctl enable-linger "$USER"                      # start at boot
systemctl --user enable podman-restart.service
curl -i http://127.0.0.1:8405/healthz
```

## keepalived.conf
Install the packages `keepalived` and `curl` on both machines (as root, not in a container).
```
# /etc/keepalived/keepalived.conf on machine 1.
# Machine 2: priority 100, and swap unicast_src_ip and unicast_peer.
global_defs {
    enable_script_security
    script_user nobody
}

vrrp_script haproxy_answers {
    script "/usr/bin/curl -sf -m 2 -o /dev/null http://127.0.0.1:8405/healthz"
    interval 2
    fall 3
    rise 10                      # healthy for 20 s before the address moves back
    weight -20                   # lowers the priority. If both proxies fail, the address stays
}

vrrp_instance clickhouse {
    state BACKUP                 # the same on both: the priority decides
    interface eth0               # network card of the private network
    virtual_router_id 51         # must be unique in this network
    priority 110                 # machine 2: 100
    advert_int 1
    unicast_src_ip 10.0.1.31     # this machine
    unicast_peer {
        10.0.1.32                # the other machine
    }
    virtual_ipaddress {
        10.0.1.30/24             # clients connect to this address
    }
    track_script {
        haproxy_answers
    }
}
```
```bash
sudo keepalived -t -f /etc/keepalived/keepalived.conf    # check
sudo systemctl enable --now keepalived
ip -4 addr show eth0                                     # machine 1 has the virtual IP
```
Many cloud networks do not allow virtual IPs. Use their load balancer there.

## Firewall and users
| From | To | Port |
|---|---|---|
| Clients | lb1, lb2, virtual IP | 8123, 8124, 9000 (8443 with TLS) |
| lb1, lb2 | All ClickHouse nodes | 8123, 9000 |
| lb1 | lb2 and back | IP protocol 112 (VRRP) |
| Monitoring | lb1, lb2 | 8405 |

On the machines with firewalld: `sudo firewall-cmd --permanent --add-rich-rule='rule protocol value="vrrp" accept' && sudo firewall-cmd --reload`. With ufw add this line before `COMMIT` in `/etc/ufw/before.rules`: `-A ufw-before-input -p vrrp -s 10.0.1.32 -j ACCEPT`.

**ClickHouse now sees the address of the proxy, not of the client.** Three consequences:
1. The proxy addresses must be in `APP_CIDR` in `cluster.env`. Do **not** add them to `ADMIN_CIDR`: administrators connect directly.
2. `HOST IP` limits of a user no longer separate clients. The `acl allowed` lines are now the protection.
3. For HTTP the real address is in `system.query_log`, column `forwarded_for`. For the native protocol it is only in the log of HAProxy.

## TLS
Without TLS, passwords cross the network in clear text. Turn it on when clients are outside the private network:

1. Put certificate, chain and key into one file: `cat fullchain.pem key.pem > haproxy/clickhouse.pem`. It must be readable for user 99 in the container and for nobody else: `chmod 600`, then `podman unshare chown 99:99 haproxy/clickhouse.pem`.
2. Remove the `#` before `bind :8443`, and delete `bind :8123` in the same section once all clients have changed.
3. Clients use `https://` and port 8443.

The way from HAProxy to ClickHouse stays unencrypted, so it must be in the private network. For the native protocol add `ssl crt ...` to a `bind :9440` in the same way.

## Operation
**Take a node out before maintenance**, on both machines. Running requests finish, new ones go elsewhere:
```bash
lb() { echo "$1" | podman exec -i clickhouse-lb socat stdio /run/haproxy/admin.sock; }
for b in be_http_primary be_http_read be_http_any be_native_primary be_native_any; do lb "set server $b/node1 state drain"; done
lb "show servers conn"                                   # wait until node1 has no used connections
# ... maintenance ...
for b in be_http_primary be_http_read be_http_any be_native_primary be_native_any; do lb "set server $b/node1 state ready"; done
```
`deploy.sh` also works without this step, but a few clients then get a connection error. A reload of HAProxy forgets the drain state.

**Change the configuration without interruption:** check the file as above, then `podman kill --signal USR2 clickhouse-lb`. New connections use the new file, running queries finish.

**Update HAProxy:** machine 2 first, then machine 1. Change the version in `compose.yml` and run `podman compose up -d`.

**Alerts** worth having, from `/metrics`:
```yaml
groups:
  - name: clickhouse-lb
    rules:
      - alert: ClickHouseLbNodeDown
        expr: haproxy_server_status{proxy="be_http_primary", state="UP"} == 0
        for: 2m
      - alert: ClickHouseLbDegraded            # all replicas behind or read-only
        expr: sum by (instance) (haproxy_server_status{proxy="be_http_primary", state="UP"}) == 0
        for: 30s
      - alert: ClickHouseLbQueue
        expr: haproxy_backend_current_queue{proxy=~"be_http_.*"} > 0
        for: 2m
      - alert: ClickHouseLbDown
        expr: up{job="clickhouse-lb"} == 0
        for: 1m
```

| Symptom | Cause |
|---|---|
| 503, log shows `<NOSRV>` | No node answers. `curl http://<node>:8123/replicas_status` from the proxy machine |
| 503 after 30 s, flags `sQ` | The queue is full: too many slow queries. See [TROUBLESHOOTING.md](TROUBLESHOOTING.md#queries-and-memory) |
| 504, flags `sH` | No byte for 310 s. Raise `timeout server`, or let the query send progress: `send_progress_in_http_headers=1` |
| Connection closed at once | The client is not in `acl allowed` |
| `AUTHENTICATION_FAILED` only through the proxy | The proxy address is not in `APP_CIDR` |
| `X-Served-By: node2` | Node 1 is out. Look at the status page |

## Tested
On a test cluster with ClickHouse 26.8.73.10 and HAProxy 3.2.29:

| Test | Result |
|---|---|
| Rolling restart of two ClickHouse nodes under load | 3643 reads without an error. 1 of 633 INSERTs had to be repeated, longest pause of the INSERTs 5.4 s |
| Drain of node 1 and two reloads under load | 1380 requests, no error |
| Two of three ClickHouse nodes stopped | Reads went on from the last node after a pause of 3 s: 604 answers, 3 errors. Writes failed, as they must without a majority |
| Password and SQL in the URL | Not in the log of HAProxy |
| Metrics, `/healthz`, `forwarded_for` in `query_log` | Work |
| keepalived: machine with the virtual IP dies | Address moved, clients worked again after 3 s |
| keepalived: HAProxy dies and comes back | Address moved, and moved back after 20 s |

Not tested: TLS, rootless Podman for HAProxy (the image ran with the same limits under Docker), the firewall rules, and VRRP on real networks.
