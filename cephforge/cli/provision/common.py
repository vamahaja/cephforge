"""Shared argument validation and run scaffolding for ``provision`` commands."""

import argparse
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, Optional, TypeVar

from cephforge.cli.exit_codes import (
    EXIT_FAILURE,
    EXIT_INTERRUPTED,
    EXIT_USAGE,
)
from cephforge.core.config import expand_path, provider_conf_dir
from cephforge.core.exceptions import CephForgeError, ValidationError
from cephforge.core.logger import (
    LOG_FILE_NAME,
    create_run_dir,
    generate_run_id,
    setup_logger,
)
from cephforge.providers.factory import registered_providers

OCPVIRT_CONF_DIR = provider_conf_dir("ocpvirt")

InputsT = TypeVar("InputsT")

NAMESPACE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
ENV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
CUSTOM_CONFIG_ARG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*=")


def custom_config_arg(value: str) -> str:
    """argparse type for ``--custom-config``; never echoes the value."""
    if not CUSTOM_CONFIG_ARG_RE.match(value):
        raise argparse.ArgumentTypeError(
            "expected KEY=VALUE where KEY contains only letters, digits, "
            "'_', '.' or '-'"
        )
    return value


def require_file(path: Any, option: str) -> Path:
    """Return the expanded path of an existing regular file."""
    resolved = expand_path(path)
    if not resolved.is_file():
        raise ValidationError(f"The file provided to {option} does not exist.")
    return resolved


def validate_provider(provider: str) -> str:
    """Ensure ``provider`` is registered and return it."""
    if provider not in registered_providers():
        supported = ", ".join(registered_providers())
        raise ValidationError(
            f"Unsupported provider. Supported providers are: {supported}"
        )
    return provider


def validate_env(raw_env: str) -> str:
    """Normalize dots to hyphens and validate the ``--env`` name."""
    env = (raw_env or "").replace(".", "-")
    if not ENV_RE.match(env):
        raise ValidationError(
            "--env must be 1-63 characters of letters, digits, '_', '-' "
            "or '.', starting with a letter or digit."
        )
    return env


def validate_ocpvirt_namespace(
    custom_config: Dict[str, str], conf_dir: Optional[Path] = None
) -> None:
    """Require ``ocpvirt_namespace`` and its namespace config file."""
    namespace = custom_config.get("ocpvirt_namespace")
    if not namespace:
        raise ValidationError(
            "ocpvirt requires --custom-config ocpvirt_namespace=<name>."
        )
    if not NAMESPACE_RE.match(namespace):
        raise ValidationError(
            "ocpvirt_namespace may only contain letters, digits, '_' and '-' "
            "(at most 63 characters, starting with a letter or digit)."
        )
    target_dir = OCPVIRT_CONF_DIR if conf_dir is None else conf_dir
    if not (target_dir / f"{namespace}.yaml").is_file():
        raise ValidationError(
            "OCP Virt namespace config "
            f"conf/providers/ocpvirt/{namespace}.yaml not found."
        )


def require_optional_file(path: Any, option: str) -> Optional[Path]:
    """Return the expanded path of an existing file, or None when not given."""
    if path is None:
        return None
    return require_file(path, option)


def check_output_cluster_conf(
    output_cluster_conf: Path, inputs: Dict[str, Optional[Path]]
) -> None:
    """Fail unless the output file can be written without clobbering an input.

    Inputs that were not provided (``None``) are skipped.
    """
    resolved = output_cluster_conf.resolve()
    for option, path in inputs.items():
        if path is not None and resolved == path.resolve():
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


def execute_provision_command(
    args: argparse.Namespace,
    validate_fn: Callable[[argparse.Namespace], InputsT],
    action_fn: Callable[[InputsT, Path, Any, str], int],
    *,
    interrupt_message: str,
) -> int:
    """Validate inputs, configure logging and run a ``provision`` command."""
    try:
        inputs = validate_fn(args)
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
        return action_fn(inputs, run_dir, logger, run_id)
    except CephForgeError as exc:
        logger.error("Run failed: %s", exc)
        logger.debug("Details", exc_info=True)
        if args.disable_console_log:
            print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE if isinstance(exc, ValidationError) else EXIT_FAILURE
    except KeyboardInterrupt:
        logger.error("Run interrupted")
        print(
            interrupt_message.format(log_file=run_dir / LOG_FILE_NAME),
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
