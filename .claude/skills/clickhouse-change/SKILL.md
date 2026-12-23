---
name: clickhouse-change
description: Change configuration, deploy, restart or upgrade this ClickHouse cluster safely, one node at a time. Use when editing files in clickhouse/, keeper/, compose.yml or cluster.env, when changing the ClickHouse version, or when a node must be restarted or replaced.
---

# Change or upgrade

1. Was it installed with Ansible? `head -1 .env` shows `# Managed by Ansible`. Then change the repository and use `ansible/README.md`; the steps below are done by the playbook.
2. Read the matching section completely:
   - Setting: `docs/OPERATIONS.md`, "Changing configuration"
   - Version: `docs/UPGRADE.md`. Read the release notes of every version in between. Take a full backup first
   - Replace a VM: `docs/OPERATIONS.md`, "Replacing a VM"
   - Memory, pools, machine size: use the skill `clickhouse-size` first
3. All nodes healthy? If not, stop here.
4. `./scripts/validate-config.py` must report no errors. Show the user the diff, the order of the nodes and the way back. **Wait for approval.**
5. For each node, node 1 last if it serves most clients:
   ```bash
   ./scripts/deploy.sh <node_id> && ./scripts/healthcheck.sh
   ```
   Go on only after OK **and** when this returns 0:
   ```sql
   SELECT count() FROM system.replicas WHERE is_readonly OR absolute_delay > 5;
   ```
6. If a node does not come up: do not touch the others. Undo the change on this node, deploy it, and diagnose.
7. At the end: `./scripts/smoke-test.sh` on one node, `healthcheck.sh` on all.
