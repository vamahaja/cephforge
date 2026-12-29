"""The ``cluster deploy`` command: arguments, validation and the run.

``run()`` exit codes: 0 success, 1 run failure, 2 usage or validation error,
130 interrupted (systems that were created are kept). Messages printed to the
user never contain secrets; details go to the log file.

Everything that can be checked is checked before the first system is created:
the arguments, the topology, the ``-c`` values and the build.
"""

import argparse
from typing import List

from cephforge.cli.provision import up
from cephforge.cli.provision.common import execute_provision_command
from cephforge.cluster.build import (
    BuildInputs,
    build_inputs_from_args,
    resolve_build,
)
from cephforge.cluster.deploy import ClusterDeployer
from cephforge.cluster.options import check_topology_for_deploy, parse_custom_options
from cephforge.core.config import RunInputs, prepare_run
from cephforge.manifest.models import FLAVORS
from cephforge.providers.prereq import resolve_os_key
from cephforge.providers.runner import cluster_entries


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the arguments of ``cluster deploy`` to ``parser``."""
    up.add_arguments(parser)
    build = parser.add_argument_group(
        "build arguments",
        "Select the Ceph build from the qe-ceph-manifest repository with "
        "--release and --build, or give both --ceph-repo-url and "
        "--ceph-base-image.",
    )
    build.add_argument(
        "--flavor",
        choices=FLAVORS,
        default="redhat",
        help="Ceph flavor (default: %(default)s).",
    )
    build.add_argument(
        "--release", metavar="RELEASE", help="Ceph release, for example 9.1."
    )
    build.add_argument(
        "--build",
        metavar="BUILD",
        help="Build of the release, for example a build id or 'latest' "
        "(the nightly builds of the release).",
    )
    build.add_argument(
        "--datacenter",
        metavar="NAME",
        help="Datacenter whose repository of the build is used (default: default).",
    )
    build.add_argument(
        "--ceph-repo-url",
        metavar="URL",
        help="https URL of the Ceph repository; overrides the manifest.",
    )
    build.add_argument(
        "--ceph-base-image",
        metavar="IMAGE",
        help="Ceph container image to bootstrap with; overrides the manifest.",
    )


def run(args: argparse.Namespace) -> int:
    """Run ``cluster deploy``; returns the exit code (see the module docstring)."""
    captured: List[BuildInputs] = []

    def _validate(parsed: argparse.Namespace) -> RunInputs:
        captured.append(build_inputs_from_args(parsed))
        return up.validate_inputs(parsed)

    def _action(inputs: RunInputs, run_dir, logger, run_id: str) -> int:
        prepared = prepare_run(inputs, run_dir)
        assert inputs.prereq is not None  # noqa: S101 - set by validate_inputs
        prereq_plan = up.resolve_prereq_plan(
            inputs.prereq, prepared, logger, inputs.custom_config
        )
        _, _, os_key = resolve_os_key(prepared.os_conf)
        entries = cluster_entries(prepared.topology)
        custom = parse_custom_options(inputs.custom_config, len(entries))
        check_topology_for_deploy(entries)
        build = resolve_build(captured[0], os_key, prepared.credentials)
        return ClusterDeployer(
            inputs,
            prepared,
            run_dir,
            logger,
            run_id,
            build,
            custom,
            prereq_plan=prereq_plan,
        ).run()

    return execute_provision_command(
        args,
        _validate,
        _action,
        interrupt_message=(
            "Interrupted. Systems that were already created were NOT deleted; "
            "see {log_file} and remove them manually."
        ),
    )
