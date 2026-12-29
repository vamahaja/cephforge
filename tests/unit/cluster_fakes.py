"""Helpers shared by the cluster deploy tests (no SSH, no network)."""

from typing import Callable, Dict, List, Optional, Tuple

from cephforge.core.models import Cluster, ClusterNode

Handler = Callable[[ClusterNode, str], Optional[Tuple[str, str, int]]]


def make_cluster(name: str = "ceph", layout: Optional[Dict[str, List[str]]] = None):
    """Return a cluster of nodes ``{id: roles}`` (default: 3 nodes)."""
    layout = layout or {
        "node1": ["installer", "mon", "mgr"],
        "node2": ["mon", "osd"],
        "node3": ["osd", "client"],
    }
    nodes = [
        ClusterNode(
            node_id,
            f"{node_id}.example.com",
            f"10.0.0.{index}",
            "cephuser",
            roles=roles,
        )
        for index, (node_id, roles) in enumerate(layout.items(), start=1)
    ]
    return Cluster(name, nodes)


class FakeExec:
    """Replaces ``ClusterNode.exec_command``; records ``(node id, command)``."""

    def __init__(self) -> None:
        self.calls: List[Tuple[str, str]] = []
        self.stdins: List[Tuple[str, str, Optional[str]]] = []
        self.handlers: List[Handler] = []

    def install(self, monkeypatch) -> "FakeExec":
        fake = self

        def exec_command(
            node, cmd, timeout=600, check_ec=True, as_root=False, stdin=None
        ):
            fake.calls.append((node.id, cmd))
            fake.stdins.append((node.id, cmd, stdin))
            for handler in fake.handlers:
                result = handler(node, cmd)
                if result is not None:
                    out, err, status = result
                    if status and check_ec:
                        from cephforge.core.exceptions import NodeError

                        raise NodeError(f"Command failed on {node.id}")
                    return out, err, status
            return "", "", 0

        monkeypatch.setattr(ClusterNode, "exec_command", exec_command)
        return self

    def commands(self, node_id: Optional[str] = None) -> List[str]:
        return [cmd for nid, cmd in self.calls if node_id in (None, nid)]

    def all_commands_text(self) -> str:
        """Every command line sent, joined; secrets must never be in it."""
        return "\n".join(cmd for _, cmd in self.calls)

    def matching(self, text: str) -> List[Tuple[str, str]]:
        return [(nid, cmd) for nid, cmd in self.calls if text in cmd]
