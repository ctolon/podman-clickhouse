"""Makes generator/chgen.py available to the playbooks. All calculations live there."""
import pathlib
import sys

from ansible.errors import AnsibleFilterError

sys.dont_write_bytecode = True
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "generator"))
import chgen  # noqa: E402


def _call(func, *args, **kwargs):
    try:
        return func(*args, **kwargs)
    except (chgen.SpecError, ValueError, TypeError) as e:
        raise AnsibleFilterError("chgen: %s" % e) from e


def ch_node(o):
    """Input: plain facts and options of one host. Output: plan, summary, files, node.env and .containers.d values."""
    def run():
        shards = [[int(i) for i in ids] for ids in o["shards"]]
        node_id = int(o["node_id"])
        shard_no = next((n + 1 for n, ids in enumerate(shards) if node_id in ids), 0)
        keeper_ids = sorted(int(i) for i in o["keeper_ids"])

        def optional(name):
            return int(o[name]) if o.get(name) not in (None, "") else None

        plan = chgen.plan_node(o["ram_mb"], o["cpus"], o["disk_gb"], shard_no > 0, node_id in keeper_ids, len(shards[0]),
                               optional("server_mem_mb"), optional("keeper_mem_mb"), optional("insert_quorum"))
        files = chgen.render_node(plan, shards, shard_no, keeper_ids, bool(o["langfuse"]), o["registry"], bool(o["selinux"]))
        return {"plan": plan, "summary": chgen.summary(plan), "files": files,
                "env": chgen.node_env(plan, node_id, shard_no, len(shards[0]), len(shards))}
    return _call(run)


class FilterModule:
    def filters(self):
        return {"ch_node": ch_node}
