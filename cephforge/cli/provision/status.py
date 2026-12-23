"""The ``provision status`` command: arguments, validation and the run.

Collects the details of the systems created by ``provision up`` and writes them
to ``--output-cluster-conf``. It takes the options of ``provision up`` that
select and reach the systems; nothing is created, changed or deleted.

``run()`` exit codes: 0 success, 1 run failure, 2 usage or validation error,
130 interrupted. Messages printed to the user never contain secrets; details
go to the log file.
"""

import argparse
import re

from cephforge.cli.provision.common import (
    check_output_cluster_conf as _check_output_cluster_conf,
)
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
    expand_path,
    parse_custom_config,
    prepare_topology_run,
    provider_conf_dir,
    resolve_config_path,
    resolve_use_ipv6,
)
from cephforge.core.exceptions import ValidationError
from cephforge.core.logger import LOG_LEVELS
from cephforge.providers.factory import registered_providers
from cephforge.providers.status import ClusterStatus

OCPVIRT_CONF_DIR = provider_conf_dir("ocpvirt")

_RUN_ID_RE = re.compile(r"^[A-Za-z0-9]{1,32}$")


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the arguments of ``provision status`` to ``parser``."""
    required = parser.add_argument_group("required arguments")
    required.add_argument(
        "--topology",
        required=True,
        metavar="FILE",
        help="Cluster topology file used by provision up.",
    )
    required.add_argument(
        "--provider",
        required=True,
        choices=registered_providers(),
        help="Provider type.",
    )
    required.add_argument(
        "--output-cluster-conf",
        required=True,
        metavar="PATH",
        help="File to which the generated cluster-conf YAML, listing the "
        "systems, is written.",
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
        "--run-id",
        metavar="ID",
        help="Run id of the systems (printed by provision up); needed when "
        "the systems of several runs exist for the same topology and env.",
    )
    parser.add_argument(
        "--ssh-private-key",
        metavar="PATH",
        help="Private key used to access the systems as cephuser.",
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
        "--strict-host-key-checking",
        action="store_true",
        help="Reject SSH host keys that are not already known instead of "
        "accepting them (default: accept).",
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
    """Validate parsed arguments before any system is contacted.

    Returns:
        :class:`RunInputs` with expanded paths and the resolved options.

    Raises:
        ValidationError: When an input is missing or the combination is
            unusable. Messages name options only, never file contents.
    """
    provider = validate_provider(args.provider)

    topology = _require_file(args.topology, "--topology")
    config = resolve_config_path(args.config)
    credentials = require_optional_file(args.credentials, "--credentials")

    output_cluster_conf = expand_path(args.output_cluster_conf).absolute()
    _check_output_cluster_conf(
        output_cluster_conf,
        {
            "--topology": topology,
            "--config": config,
            "--credentials": credentials,
        },
    )

    env = validate_env(args.env)

    run_id = args.run_id
    if run_id is not None and not _RUN_ID_RE.match(run_id):
        raise ValidationError("--run-id may only contain letters and digits.")

    custom_config = parse_custom_config(args.custom_config)
    if provider == "ocpvirt":
        validate_ocpvirt_namespace(custom_config, conf_dir=OCPVIRT_CONF_DIR)

    ssh_private_key = None
    if args.ssh_private_key:
        ssh_private_key = _require_file(args.ssh_private_key, "--ssh-private-key")

    return RunInputs(
        provider=provider,
        topology=topology,
        output_cluster_conf=output_cluster_conf,
        run_id=run_id,
        env=env,
        config=config,
        credentials=credentials,
        ssh_private_key=ssh_private_key,
        custom_config=custom_config,
        use_ipv6=resolve_use_ipv6(custom_config),
        strict_host_key_checking=bool(args.strict_host_key_checking),
    )


def run(args: argparse.Namespace) -> int:
    """Run ``provision status``; returns the exit code (see the module docstring)."""

    def _action(inputs: RunInputs, run_dir, logger, run_id: str) -> int:
        prepared = prepare_topology_run(inputs, run_dir)
        return ClusterStatus(inputs, prepared, run_dir, logger, run_id).run()

    return execute_provision_command(
        args,
        validate_inputs,
        _action,
        interrupt_message="Interrupted. See {log_file}",
    )
