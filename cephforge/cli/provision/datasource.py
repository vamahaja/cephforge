"""The ``provision datasource`` command: arguments, validation and the run.

Imports a QCOW2 or ISO image from a URL into OpenShift Virtualization as a
snapshot-backed DataSource (provider ``ocpvirt`` only).

``run()`` exit codes: 0 success, 1 run failure, 2 usage or validation error,
130 interrupted. Messages printed to the user never contain secrets; details
go to the log file.
"""

import argparse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional

from cephforge.cli.provision.common import (
    custom_config_arg as _custom_config_arg,
)
from cephforge.cli.provision.common import (
    execute_provision_command,
    require_optional_file,
    validate_ocpvirt_namespace,
    validate_provider,
)
from cephforge.core.config import (
    parse_custom_config,
    provider_conf_dir,
    resolve_config_path,
    resolve_merged_config,
)
from cephforge.core.exceptions import ValidationError
from cephforge.core.logger import LOG_LEVELS
from cephforge.providers.factory import registered_providers
from cephforge.providers.ocpvirt.api import KubeApi
from cephforge.providers.ocpvirt.config import OcpVirtConfig, artifactory_token
from cephforge.providers.ocpvirt.datasource import (
    DataSourceImporter,
    validate_datasource_name,
    validate_source_url,
)

OCPVIRT_CONF_DIR = provider_conf_dir("ocpvirt")
PROVIDER = "ocpvirt"


@dataclass(frozen=True)
class DatasourceInputs:
    """Validated command line inputs of ``provision datasource``."""

    name: str
    source_url: str
    config: Optional[Path] = None
    credentials: Optional[Path] = None
    custom_config: Dict[str, str] = field(default_factory=dict)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the arguments of ``provision datasource`` to ``parser``."""
    required = parser.add_argument_group("required arguments")
    required.add_argument(
        "--source-url",
        required=True,
        metavar="URL",
        help="https URL of the QCOW2 or ISO image to import.",
    )
    required.add_argument(
        "--name",
        required=True,
        help="Name of the DataSource (and of its VolumeSnapshot).",
    )
    parser.add_argument(
        "--provider",
        choices=registered_providers(),
        default=PROVIDER,
        help="Provider type; only ocpvirt is supported (default: %(default)s).",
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
        help="Option of the provider: ocpvirt_namespace (mandatory) and "
        "storage_class (overrides the namespace config). Repeatable.",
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


def validate_inputs(args: argparse.Namespace) -> DatasourceInputs:
    """Validate parsed arguments before any resource is touched."""
    if validate_provider(args.provider) != PROVIDER:
        raise ValidationError(
            f"provision datasource supports only --provider {PROVIDER}."
        )
    source_url = validate_source_url(args.source_url)
    name = validate_datasource_name(args.name)
    config = resolve_config_path(args.config)
    credentials = require_optional_file(args.credentials, "--credentials")
    custom_config = parse_custom_config(args.custom_config)
    validate_ocpvirt_namespace(custom_config, conf_dir=OCPVIRT_CONF_DIR)
    return DatasourceInputs(
        name=name,
        source_url=source_url,
        config=config,
        credentials=credentials,
        custom_config=custom_config,
    )


def run(args: argparse.Namespace) -> int:
    """Run ``provision datasource``; returns the exit code."""

    def _action(inputs: DatasourceInputs, run_dir, logger, run_id: str) -> int:
        merged = resolve_merged_config(inputs.config, inputs.credentials)
        config = OcpVirtConfig.from_sources(
            merged, inputs.custom_config.get("ocpvirt_namespace"), OCPVIRT_CONF_DIR
        ).with_storage_class(inputs.custom_config.get("storage_class"))
        DataSourceImporter(
            KubeApi.from_config(config),
            config,
            inputs.name,
            inputs.source_url,
            artifactory_token=artifactory_token(merged),
        ).run()
        return 0

    return execute_provision_command(
        args,
        validate_inputs,
        _action,
        interrupt_message="Interrupted. See {log_file}",
    )
