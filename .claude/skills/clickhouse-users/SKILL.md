---
name: clickhouse-users
description: Create, change, review or remove users, roles, grants, quotas, row policies and passwords in this ClickHouse cluster, and size client connection pools. Use for access requests, access reviews, ACCESS_DENIED errors and TOO_MANY_SIMULTANEOUS_QUERIES.
---

# Users and access

Reference: `docs/USERS.md`. Take the SQL from there; every statement in it was tested on this version.

1. Clarify: person or application, which tables, read or write, from which network, until when.
2. Built-in user or SQL user? New ones are always SQL users.
3. Choose the smallest existing role. Create a new role instead of granting to a user directly.
4. Always set `HOST IP`. Never `HOST ANY`, never `GRANT ALL`, never a grant on `*.*` for application users.
5. Show the SQL and **wait for approval**. Do not write passwords into files, tickets or the chat history; let the user set them.
6. Check: `SHOW GRANTS FOR <user> WITH IMPLICIT FINAL`, then log in as the user, test one allowed and one forbidden query.

**Pools** (`docs/CONNECTING.md`): processes x pool size must stay below `max_concurrent_queries_for_user`. First reduce the pool or fix slow queries. Raise the limit only with the skill `clickhouse-size`.

**Access review:** run the queries under "Who can do what" and list users without a login in 90 days, without a host restriction, or with direct grants.
