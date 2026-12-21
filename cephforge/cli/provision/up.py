"""The ``provision up`` command: arguments, validation and the run.

``run()`` exit codes: 0 success, 1 run failure, 2 usage or validation error,
130 interrupted (systems that were created are kept). Messages printed to the
user never contain secrets; details go to the log file.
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
    prepare_run,
    provider_conf_dir,
    resolve_ssh_pub_key_path,
    resolve_use_ipv6,
)
from cephforge.core.exceptions import ValidationError
from cephforge.core.logger import LOG_LEVELS
from cephforge.providers.factory import registered_providers
from cephforge.providers.provisioner import Provisioner

OCPVIRT_CONF_DIR = provider_conf_dir("ocpvirt")

_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,254}$")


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


def validate_inputs(args: argparse.Namespace) -> RunInputs:
    """Validate parsed arguments before any resource is touched.

    Returns:
        :class:`RunInputs` with expanded paths and the resolved options.

    Raises:
        ValidationError: When an input is missing or the combination is
            unusable. Messages name options only, never file contents.
    """
    provider = validate_provider(args.provider)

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

    env = validate_env(args.env)

    custom_config = parse_custom_config(args.custom_config)
    if provider == "ocpvirt":
        validate_ocpvirt_namespace(custom_config, conf_dir=OCPVIRT_CONF_DIR)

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

    def _action(inputs: RunInputs, run_dir, logger, run_id: str) -> int:
        prepared = prepare_run(inputs, run_dir)
        return Provisioner(inputs, prepared, run_dir, logger, run_id).run()

    return execute_provision_command(
        args,
        validate_inputs,
        _action,
        interrupt_message=(
            "Interrupted. Systems that were already created were NOT deleted; "
            "see {log_file} and remove them manually."
        ),
    )
