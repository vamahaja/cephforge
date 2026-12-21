"""The ``provision up`` command: arguments, validation and the run.

``run()`` exit codes: 0 success, 1 run failure, 2 usage or validation error,
130 interrupted (systems that were created are kept). Messages printed to the
user never contain secrets; details go to the log file.
"""

import argparse
import os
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
    prepare_run,
    provider_conf_dir,
    resolve_ssh_pub_key_path,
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
from cephforge.providers.provisioner import Provisioner

OCPVIRT_CONF_DIR = provider_conf_dir("ocpvirt")

_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
_ENV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,254}$")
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
    """Add the arguments of ``provision up`` to ``parser``."""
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
        "--output-cluster-conf",
        required=True,
        metavar="PATH",
        help="File to which the generated cluster-conf YAML, listing the "
        "provisioned systems, is written.",
    )
    required.add_argument(
        "--os-conf",
        required=True,
        metavar="FILE",
        help="OS configuration file.",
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
        "--image",
        help="Image for the instances; overrides the image of the OS "
        "configuration. Image name for ibmc and ocpvirt, positive numeric image "
        "id for onecloud.",
    )
    parser.add_argument(
        "--ssh-private-key",
        metavar="PATH",
        help="Private key used to access the systems as cephuser.",
    )
    parser.add_argument(
        "--ssh-pub-key",
        metavar="PATH",
        help="Public key authorized for cephuser and root on the systems "
        "(default: <ssh-private-key>.pub).",
    )
    parser.add_argument(
        "-c",
        "--custom-config",
        action="append",
        default=[],
        type=_custom_config_arg,
        metavar="KEY=VALUE",
        help="Provisioning option of the provider, e.g. ibmc_vpc, onecloud_site, "
        "ocpvirt_namespace (mandatory for ocpvirt) or use_ipv6. Repeatable.",
    )
    parser.add_argument(
        "--strict-host-key-checking",
        action="store_true",
        help="Reject SSH host keys that are not already known instead of "
        "accepting the keys of newly created systems (default: accept).",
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


def _check_output_cluster_conf(
    output_cluster_conf: Path, inputs: Dict[str, Path]
) -> None:
    """Fail unless the output file can be written without clobbering an input."""
    resolved = output_cluster_conf.resolve()
    for option, path in inputs.items():
        if resolved == path.resolve():
            raise ValidationError(
                f"--output-cluster-conf must not resolve to the same file as {option}."
            )

    if resolved.is_dir():
        raise ValidationError(
            "--output-cluster-conf must be a file path, not a directory."
        )

    ancestor = resolved.parent
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    if not ancestor.is_dir() or not os.access(ancestor, os.W_OK | os.X_OK):
        raise ValidationError("The directory of --output-cluster-conf is not writable.")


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
    """Validate parsed arguments before any resource is touched.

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
    os_conf = _require_file(args.os_conf, "--os-conf")
    credentials = _require_file(args.credentials, "--credentials")

    output_cluster_conf = expand_path(args.output_cluster_conf).absolute()
    _check_output_cluster_conf(
        output_cluster_conf,
        {
            "--topology": topology,
            "--os-conf": os_conf,
            "--credentials": credentials,
        },
    )

    env = (args.env or "").replace(".", "-")
    if not _ENV_RE.match(env):
        raise ValidationError(
            "--env must be 1-63 characters of letters, digits, '_', '-' "
            "or '.', starting with a letter or digit."
        )

    custom_config = parse_custom_config(args.custom_config)
    if provider == "ocpvirt":
        _validate_ocpvirt_namespace(custom_config)

    image = args.image
    if image is not None:
        if not _IMAGE_RE.match(image):
            raise ValidationError("--image contains unsupported characters.")
        if provider == "onecloud" and not (image.isdigit() and int(image) >= 1):
            raise ValidationError(
                "onecloud requires --image to be a positive numeric image id."
            )

    ssh_private_key = None
    if args.ssh_private_key:
        ssh_private_key = _require_file(args.ssh_private_key, "--ssh-private-key")
    ssh_pub_key = None
    if args.ssh_private_key or args.ssh_pub_key:
        ssh_pub_key = resolve_ssh_pub_key_path(args.ssh_private_key, args.ssh_pub_key)

    return RunInputs(
        provider=provider,
        topology=topology,
        os_conf=os_conf,
        output_cluster_conf=output_cluster_conf,
        env=env,
        credentials=credentials,
        image=image,
        ssh_private_key=ssh_private_key,
        ssh_pub_key=ssh_pub_key,
        custom_config=custom_config,
        use_ipv6=resolve_use_ipv6(custom_config),
        strict_host_key_checking=bool(args.strict_host_key_checking),
    )


def run(args: argparse.Namespace) -> int:
    """Run ``provision up``; returns the exit code (see the module docstring)."""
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
        prepared = prepare_run(inputs, run_dir)
        return Provisioner(inputs, prepared, run_dir, logger, run_id).run()
    except CephForgeError as exc:
        logger.error("Run failed: %s", exc)
        logger.debug("Details", exc_info=True)
        if args.disable_console_log:
            print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE if isinstance(exc, ValidationError) else EXIT_FAILURE
    except KeyboardInterrupt:
        logger.error("Run interrupted")
        print(
            "Interrupted. Systems that were already created were NOT deleted; "
            f"see {run_dir / LOG_FILE_NAME} and remove them manually.",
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
