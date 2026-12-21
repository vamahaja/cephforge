"""The ``provision destroy`` command: arguments, validation and the run.

``run()`` exit codes: 0 success, 1 run failure, 2 usage or validation error,
130 interrupted. Messages printed to the user never contain secrets; details
go to the log file.
"""

import argparse
import re
import sys
from pathlib import Path
from typing import Any, Dict

from cephforge.cli.exit_codes import (
    EXIT_FAILURE,
    EXIT_INTERRUPTED,
    EXIT_USAGE,
)
from cephforge.core.config import (
    RunInputs,
    expand_path,
    parse_custom_config,
    prepare_destroy_run,
    provider_conf_dir,
)
from cephforge.core.exceptions import CephForgeError, ValidationError
from cephforge.core.logger import (
    LOG_FILE_NAME,
    LOG_LEVELS,
    create_run_dir,
    generate_run_id,
    setup_logger,
)
from cephforge.providers.destroyer import ClusterDestroyer
from cephforge.providers.factory import registered_providers

OCPVIRT_CONF_DIR = provider_conf_dir("ocpvirt")

_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
_ENV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
_CUSTOM_CONFIG_ARG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*=")


def _custom_config_arg(value: str) -> str:
    """argparse type for ``--custom-config``; never echoes the value."""
    if not _CUSTOM_CONFIG_ARG_RE.match(value):
        raise argparse.ArgumentTypeError(
            "expected KEY=VALUE where KEY contains only letters, digits, "
            "'_', '.' or '-'"
        )
    return value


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
    required.add_argument(
        "--credentials",
        required=True,
        metavar="FILE",
        help="Credentials file.",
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


def _require_file(path: Any, option: str) -> Path:
    """Return the expanded path of an existing regular file."""
    resolved = expand_path(path)
    if not resolved.is_file():
        raise ValidationError(f"The file provided to {option} does not exist.")
    return resolved


def _validate_ocpvirt_namespace(custom_config: Dict[str, str]) -> None:
    """Require ``ocpvirt_namespace`` and its namespace config file."""
    namespace = custom_config.get("ocpvirt_namespace")
    if not namespace:
        raise ValidationError(
            "ocpvirt requires --custom-config ocpvirt_namespace=<name>."
        )
    if not _NAMESPACE_RE.match(namespace):
        raise ValidationError(
            "ocpvirt_namespace may only contain letters, digits, '_' and '-' "
            "(at most 63 characters, starting with a letter or digit)."
        )
    if not (OCPVIRT_CONF_DIR / f"{namespace}.yaml").is_file():
        raise ValidationError(
            "OCP Virt namespace config "
            f"conf/providers/ocpvirt/{namespace}.yaml not found."
        )


def validate_inputs(args: argparse.Namespace) -> RunInputs:
    """Validate parsed arguments before any resource is touched."""
    provider = args.provider
    if provider not in registered_providers():
        supported = ", ".join(registered_providers())
        raise ValidationError(
            f"Unsupported provider. Supported providers are: {supported}"
        )

    topology = _require_file(args.topology, "--topology")
    credentials = _require_file(args.credentials, "--credentials")

    env = (args.env or "").replace(".", "-")
    if not _ENV_RE.match(env):
        raise ValidationError(
            "--env must be 1-63 characters of letters, digits, '_', '-' "
            "or '.', starting with a letter or digit."
        )

    custom_config = parse_custom_config(args.custom_config)
    if provider == "ocpvirt":
        _validate_ocpvirt_namespace(custom_config)

    return RunInputs(
        provider=provider,
        topology=topology,
        env=env,
        credentials=credentials,
        custom_config=custom_config,
    )


def run(args: argparse.Namespace) -> int:
    """Run ``provision destroy``; returns the exit code."""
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
        dry_run = getattr(args, "dry_run", False)
        return ClusterDestroyer(
            inputs, prepared, run_dir, logger, run_id, dry_run=dry_run
        ).run()
    except CephForgeError as exc:
        logger.error("Run failed: %s", exc)
        logger.debug("Details", exc_info=True)
        if args.disable_console_log:
            print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE if isinstance(exc, ValidationError) else EXIT_FAILURE
    except KeyboardInterrupt:
        logger.error("Run interrupted")
        print(
            f"Interrupted. See {run_dir / LOG_FILE_NAME}",
            file=sys.stderr,
        )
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
