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
import sys

from cephforge.cli.exit_codes import (
    EXIT_FAILURE,
    EXIT_INTERRUPTED,
    EXIT_USAGE,
)
from cephforge.cli.provision.up import (
    _ENV_RE,
    _check_output_cluster_conf,
    _custom_config_arg,
    _require_file,
    _validate_ocpvirt_namespace,
)
from cephforge.core.config import (
    RunInputs,
    expand_path,
    parse_custom_config,
    prepare_destroy_run,
    resolve_use_ipv6,
)
from cephforge.core.exceptions import CephForgeError, ValidationError
from cephforge.core.logger import (
    LOG_FILE_NAME,
    LOG_LEVELS,
    create_run_dir,
    generate_run_id,
    setup_logger,
)
from cephforge.providers.factory import registered_providers
from cephforge.providers.status import ClusterStatus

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

    required.add_argument(
        "--credentials",
        required=True,
        metavar="FILE",
        help="Credentials file.",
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
    provider = args.provider
    if provider not in registered_providers():
        supported = ", ".join(registered_providers())
        raise ValidationError(
            f"Unsupported provider. Supported providers are: {supported}"
        )

    topology = _require_file(args.topology, "--topology")
    credentials = _require_file(args.credentials, "--credentials")

    output_cluster_conf = expand_path(args.output_cluster_conf).absolute()
    _check_output_cluster_conf(
        output_cluster_conf,
        {"--topology": topology, "--credentials": credentials},
    )

    env = (args.env or "").replace(".", "-")
    if not _ENV_RE.match(env):
        raise ValidationError(
            "--env must be 1-63 characters of letters, digits, '_', '-' "
            "or '.', starting with a letter or digit."
        )

    run_id = args.run_id
    if run_id is not None and not _RUN_ID_RE.match(run_id):
        raise ValidationError("--run-id may only contain letters and digits.")

    custom_config = parse_custom_config(args.custom_config)
    if provider == "ocpvirt":
        _validate_ocpvirt_namespace(custom_config)

    ssh_private_key = None
    if args.ssh_private_key:
        ssh_private_key = _require_file(args.ssh_private_key, "--ssh-private-key")

    return RunInputs(
        provider=provider,
        topology=topology,
        output_cluster_conf=output_cluster_conf,
        run_id=run_id,
        env=env,
        credentials=credentials,
        ssh_private_key=ssh_private_key,
        custom_config=custom_config,
        use_ipv6=resolve_use_ipv6(custom_config),
        strict_host_key_checking=bool(args.strict_host_key_checking),
    )


def run(args: argparse.Namespace) -> int:
    """Run ``provision status``; returns the exit code (see the module docstring)."""
    try:
        inputs = validate_inputs(args)
    except ValidationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    try:
        run_id = generate_run_id()
        run_dir = create_run_dir(run_id, args.log_dir)
        logger = setup_logger(run_dir, args.log_level, args.disable_console_log)
    except CephForgeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE if isinstance(exc, ValidationError) else EXIT_FAILURE

    logger.info("Run id: %s, run directory: %s", run_id, run_dir)
    try:
        prepared = prepare_destroy_run(inputs, run_dir)
        return ClusterStatus(inputs, prepared, run_dir, logger, run_id).run()
    except CephForgeError as exc:
        logger.error("Run failed: %s", exc)
        logger.debug("Details", exc_info=True)
        if args.disable_console_log:
            print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE if isinstance(exc, ValidationError) else EXIT_FAILURE
    except KeyboardInterrupt:
        logger.error("Run interrupted")
        print(f"Interrupted. See {run_dir / LOG_FILE_NAME}", file=sys.stderr)
        return EXIT_INTERRUPTED
    except Exception as exc:
        logger.error("Run failed: unexpected error (%s)", type(exc).__name__)
        logger.debug("Details", exc_info=True)
        print(
            "error: the run failed unexpectedly; see "
            f"{run_dir / LOG_FILE_NAME} (re-run with --log-level debug for "
            "details).",
            file=sys.stderr,
        )
        return EXIT_FAILURE
