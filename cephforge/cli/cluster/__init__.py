"""The ``cluster`` tool: deploys Ceph clusters on provisioned systems."""

import argparse

from cephforge.cli.cluster import deploy


def register(tools: "argparse._SubParsersAction") -> None:
    """Add the ``cluster`` tool and its commands to ``tools``."""
    cluster = tools.add_parser(
        "cluster",
        help="Deploy Ceph clusters.",
        description="Deploy Ceph clusters.",
    )
    actions = cluster.add_subparsers(dest="action", required=True, metavar="ACTION")
    deploy_parser = actions.add_parser(
        "deploy",
        help="Provision the systems of a topology and bootstrap Ceph on them.",
        description="Resolve the Ceph build, provision the systems of a cluster "
        "topology, install the prerequisites, then bootstrap and validate "
        "every Ceph cluster with cephadm.",
    )
    deploy.add_arguments(deploy_parser)
    deploy_parser.set_defaults(func=deploy.run)
