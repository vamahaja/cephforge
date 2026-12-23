"""The ``provision destroy`` command: arguments, validation and the run.

``run()`` exit codes: 0 success, 1 run failure, 2 usage or validation error,
130 interrupted. Messages printed to the user never contain secrets; details
go to the log file.
"""

import argparse

from cephforge.cli.provision.common import (
    custom_config_arg as _custom_config_arg,
)
from cephforge.cli.provision.common import (
    execute_provision_command,
    require_optional_file,
    validate_env,
    validate_ocpvirt_namespace,
    validate_provider,
)
from cephforge.cli.provision.common import (
    require_file as _require_file,
)
from cephforge.core.config import (
    RunInputs,
    parse_custom_config,
    prepare_topology_run,
    provider_conf_dir,
    resolve_config_path,
)
from cephforge.core.logger import LOG_LEVELS
from cephforge.providers.destroyer import ClusterDestroyer
from cephforge.providers.factory import registered_providers

OCPVIRT_CONF_DIR = provider_conf_dir("ocpvirt")


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the arguments of ``provision destroy`` to ``parser``."""
    required = parser.add_argument_group("required arguments")
    required.add_argument(
        "--topology",
        required=True,
        metavar="FILE",
        help="Cluster topology file.",
    )
    required.add_argument(
        "--provider",
        required=True,
        choices=registered_providers(),
        help="Provider type.",
    )
    required.add_argument(
        "--env",
        required=True,
        metavar="NAME",
        help="Environment name used for the instances ('.' is replaced by '-').",
    )
    parser.add_argument(
        "--config",
        metavar="FILE",
        help="Base configuration file (default: $CEPHFORGE_CONFIG or "
        "~/.cephforge.yaml if present).",
    )
    parser.add_argument(
        "--credentials",
        required=False,
        default=None,
        metavar="FILE",
        help="Credentials file; its sections override the base configuration.",
    )
    parser.add_argument(
        "-c",
        "--custom-config",
        action="append",
        default=[],
        type=_custom_config_arg,
        metavar="KEY=VALUE",
        help="Option of the provider, e.g. ocpvirt_namespace "
        "(mandatory for ocpvirt) or onecloud_site. Repeatable.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview resources to be destroyed without deleting them.",
    )
    parser.add_argument(
        "--log-level",
        choices=sorted(LOG_LEVELS),
        default="info",
        help="Log level for the console and the log file (default: %(default)s).",
    )
    parser.add_argument(
        "--log-dir",
        help="Directory for the log file (default: <tmp>/cephforge-run-<run id>).",
    )
    parser.add_argument(
        "--disable-console-log",
        action="store_true",
        help="Write logs to the log file only.",
    )


def validate_inputs(args: argparse.Namespace) -> RunInputs:
    """Validate parsed arguments before any resource is touched."""
    provider = validate_provider(args.provider)
    topology = _require_file(args.topology, "--topology")
    config = resolve_config_path(args.config)
    credentials = require_optional_file(args.credentials, "--credentials")
    env = validate_env(args.env)

    custom_config = parse_custom_config(args.custom_config)
    if provider == "ocpvirt":
        validate_ocpvirt_namespace(custom_config, conf_dir=OCPVIRT_CONF_DIR)

    return RunInputs(
        provider=provider,
        topology=topology,
        env=env,
        config=config,
        credentials=credentials,
        custom_config=custom_config,
    )


def run(args: argparse.Namespace) -> int:
    """Run ``provision destroy``; returns the exit code."""

    def _action(inputs: RunInputs, run_dir, logger, run_id: str) -> int:
        prepared = prepare_topology_run(inputs, run_dir)
        dry_run = getattr(args, "dry_run", False)
        return ClusterDestroyer(
            inputs, prepared, run_dir, logger, run_id, dry_run=dry_run
        ).run()

    return execute_provision_command(
        args,
        validate_inputs,
        _action,
        interrupt_message="Interrupted. See {log_file}",
    )
