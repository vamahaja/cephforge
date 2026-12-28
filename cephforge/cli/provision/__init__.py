"""The ``provision`` tool: creates the systems of Ceph test clusters."""

import argparse

from cephforge.cli.provision import datasource, destroy, status, up


def register(tools: "argparse._SubParsersAction") -> None:
    """Add the ``provision`` tool and its commands to ``tools``."""
    provision = tools.add_parser(
        "provision",
        help="Provision the systems of Ceph test clusters.",
        description="Provision the systems of Ceph test clusters.",
    )
    actions = provision.add_subparsers(dest="action", required=True, metavar="ACTION")
    up_parser = actions.add_parser(
        "up",
        help="Create the systems of the clusters in a cluster topology.",
        description="Create the systems of the clusters in a cluster topology.",
    )
    up.add_arguments(up_parser)
    up_parser.set_defaults(func=up.run)

    destroy_parser = actions.add_parser(
        "destroy",
        help="Destroy the systems and cloud resources of a cluster topology.",
        description="Destroy the systems and cloud resources of a cluster topology.",
    )
    destroy.add_arguments(destroy_parser)
    destroy_parser.set_defaults(func=destroy.run)

    status_parser = actions.add_parser(
        "status",
        help="Collect the details of existing systems into a cluster-conf.",
        description="Collect the details of the systems created by provision up "
        "and write them to a cluster-conf. Nothing is changed.",
    )
    status.add_arguments(status_parser)
    status_parser.set_defaults(func=status.run)

    datasource_parser = actions.add_parser(
        "datasource",
        aliases=["ds"],
        help="Import a QCOW2 or ISO image as an OCP Virt DataSource.",
        description="Import a QCOW2 or ISO image from a URL into OpenShift "
        "Virtualization as a snapshot-backed DataSource (provider ocpvirt).",
    )
    datasource.add_arguments(datasource_parser)
    datasource_parser.set_defaults(func=datasource.run)
