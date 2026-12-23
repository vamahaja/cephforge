"""The ``provision up`` command: arguments, validation and the run.

``run()`` exit codes: 0 success, 1 run failure, 2 usage or validation error,
130 interrupted (systems that were created are kept). Messages printed to the
user never contain secrets; details go to the log file.
"""

import argparse
import re
from typing import Any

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
    REPO_MODES,
    PrereqInputs,
    RunInputs,
    expand_path,
    parse_bool_flag,
    parse_custom_config,
    prepare_run,
    provider_conf_dir,
    resolve_config_path,
    resolve_ssh_pub_key_path,
    resolve_use_ipv6,
)
from cephforge.core.exceptions import ValidationError
from cephforge.core.logger import LOG_LEVELS
from cephforge.providers.factory import registered_providers
from cephforge.providers.prereq import (
    PrereqPlan,
    resolve_os_key,
    resolve_repos,
)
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

    prereq = parser.add_argument_group("prerequisites")
    prereq.add_argument(
        "--repo-mode",
        choices=REPO_MODES,
        default="auto",
        help="OS repository/subscription mode (default: %(default)s).",
    )
    prereq.add_argument(
        "--os-upgrade",
        default="true",
        metavar="BOOL",
        help="Run dnf -y upgrade (yes|no|0|1|true|false, default: %(default)s).",
    )
    prereq.add_argument(
        "--enable-fips",
        default="false",
        metavar="BOOL",
        help="Enable FIPS mode, reboot and verify "
        "(yes|no|0|1|true|false, default: %(default)s).",
    )
    prereq.add_argument(
        "--enable-firewall",
        default="false",
        metavar="BOOL",
        help="Start firewalld and verify it is active "
        "(yes|no|0|1|true|false, default: %(default)s).",
    )


def _validate_prereq_inputs(args: argparse.Namespace) -> PrereqInputs:
    """Validate prerequisite arguments and return :class:`PrereqInputs`."""
    os_upgrade = parse_bool_flag(getattr(args, "os_upgrade", "true"), "--os-upgrade")
    enable_fips = parse_bool_flag(
        getattr(args, "enable_fips", "false"), "--enable-fips"
    )
    enable_firewall = parse_bool_flag(
        getattr(args, "enable_firewall", "false"), "--enable-firewall"
    )
    repo_mode = getattr(args, "repo_mode", "auto") or "auto"
    if repo_mode not in REPO_MODES:
        raise ValidationError(
            f"Unsupported --repo-mode. Supported modes: {', '.join(REPO_MODES)}."
        )

    return PrereqInputs(
        repo_mode=repo_mode,
        os_upgrade=os_upgrade,
        enable_fips=enable_fips,
        enable_firewall=enable_firewall,
    )


def _resolve_prereq_plan(
    prereq: PrereqInputs,
    prepared: Any,
    logger: Any,
    custom_config: Any = None,
) -> PrereqPlan:
    """Resolve OS key and repos into a PrereqPlan."""
    os_id, version_id, os_key = resolve_os_key(prepared.os_conf)
    cdn_repos, stage_repos, local_repos = resolve_repos(
        prepared.os_conf,
        custom_config or {},
        prepared.credentials,
        os_key,
    )
    logger.info(
        "Resolved OS key %s (%s %s) for prerequisites", os_key, os_id, version_id
    )
    return PrereqPlan(
        os_id=os_id,
        version_id=version_id,
        os_key=os_key,
        repo_mode=prereq.repo_mode,
        os_upgrade=prereq.os_upgrade,
        enable_fips=prereq.enable_fips,
        enable_firewall=prereq.enable_firewall,
        cdn_repos=cdn_repos,
        stage_repos=stage_repos,
        local_repos=local_repos,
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
    config = resolve_config_path(args.config)
    credentials = require_optional_file(args.credentials, "--credentials")

    output_cluster_conf = expand_path(args.output_cluster_conf).absolute()
    _check_output_cluster_conf(
        output_cluster_conf,
        {
            "--topology": topology,
            "--os-conf": os_conf,
            "--config": config,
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

    prereq = _validate_prereq_inputs(args)

    return RunInputs(
        provider=provider,
        topology=topology,
        os_conf=os_conf,
        output_cluster_conf=output_cluster_conf,
        env=env,
        config=config,
        credentials=credentials,
        image=image,
        ssh_private_key=ssh_private_key,
        ssh_pub_key=ssh_pub_key,
        custom_config=custom_config,
        use_ipv6=resolve_use_ipv6(custom_config),
        strict_host_key_checking=bool(args.strict_host_key_checking),
        prereq=prereq,
    )


def run(args: argparse.Namespace) -> int:
    """Run ``provision up``; returns the exit code (see the module docstring)."""

    def _action(inputs: RunInputs, run_dir, logger, run_id: str) -> int:
        prepared = prepare_run(inputs, run_dir)
        prereq_plan = None
        if inputs.prereq is not None:
            prereq_plan = _resolve_prereq_plan(
                inputs.prereq, prepared, logger, inputs.custom_config
            )
        return Provisioner(
            inputs,
            prepared,
            run_dir,
            logger,
            run_id,
            prereq_plan=prereq_plan,
        ).run()

    return execute_provision_command(
        args,
        validate_inputs,
        _action,
        interrupt_message=(
            "Interrupted. Systems that were already created were NOT deleted; "
            "see {log_file} and remove them manually."
        ),
    )
