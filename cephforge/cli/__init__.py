"""The ``cephforge`` command line: one sub-command per tool."""

import argparse
from typing import List, Optional

from cephforge.cli import cluster, manifest, provision
from cephforge.cli.exit_codes import EXIT_USAGE
from cephforge.cli.parser import CephForgeParser


def build_parser() -> argparse.ArgumentParser:
    """Return the top-level parser with one sub-command per tool."""
    parser = CephForgeParser(
        prog="cephforge",
        description="Ceph cluster deployment tools used for testing.",
    )
    tools = parser.add_subparsers(dest="tool", required=True, metavar="TOOL")
    provision.register(tools)
    cluster.register(tools)
    manifest.register(tools)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    """Run the selected tool; returns its exit code."""
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE
    return int(args.func(args))
