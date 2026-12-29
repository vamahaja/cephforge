"""The ``manifest list`` command: arguments, the run and the output.

The builds are written to stdout as JSON (default) or YAML: a list of records.
Notes and errors go to stderr, so stdout stays machine readable.

``run()`` exit codes: 0 success (also when nothing matches, the output is then
an empty list), 1 manifest download or parse failure, 2 usage or validation
error. Messages never contain the access token.
"""

import argparse
import json
import logging
import sys

import yaml

from cephforge.cli.exit_codes import EXIT_FAILURE, EXIT_OK, EXIT_USAGE
from cephforge.core.exceptions import CephForgeError, ValidationError
from cephforge.core.logger import (
    LOG_FORMAT,
    LOG_LEVELS,
    SensitiveLogFilter,
    close_handlers,
    get_logger,
)
from cephforge.manifest import list_builds, load_config
from cephforge.manifest.config import DEFAULT_CONFIG_FILE
from cephforge.manifest.models import FLAVORS

OUTPUT_FORMATS = ("json", "yaml")


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the arguments of ``manifest list`` to ``parser``."""
    parser.add_argument(
        "--flavor",
        required=True,
        choices=FLAVORS,
        help="Build flavor: the manifest directory (community is ceph/).",
    )
    parser.add_argument(
        "--release",
        metavar="NAME",
        help="Release, the manifest file name without .yaml, e.g. squid or 9.0 "
        "(default: all known releases of the flavor).",
    )
    parser.add_argument(
        "--build",
        metavar="NAME",
        help="Build section, e.g. nightly, stable, rc, respin, released, hotfix "
        "or z3. 'latest' means nightly and 'sanity' means stable "
        "(default: all).",
    )
    parser.add_argument(
        "--os",
        dest="os_name",
        metavar="NAME",
        help="Only builds with this OS, e.g. rhel-9 or centos-9. The "
        "repositories and repo ids are reduced to it (default: all).",
    )
    parser.add_argument(
        "--datacenter",
        metavar="NAME",
        help="Only repositories of this datacenter, e.g. default or eu-de "
        "(default: all).",
    )
    parser.add_argument(
        "--output",
        choices=OUTPUT_FORMATS,
        default="json",
        help="Output format (default: %(default)s).",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Only show the summary fields (flavor, release, build, "
        "ceph_version, os) instead of also the repositories, images and repo ids.",
    )
    parser.add_argument(
        "--config",
        metavar="FILE",
        help="Manifest tool configuration: manifest repository and its "
        f"authentication (default: $CEPHFORGE_CONFIG or {DEFAULT_CONFIG_FILE} "
        "if it exists).",
    )
    parser.add_argument(
        "--log-level",
        choices=sorted(LOG_LEVELS),
        default="warning",
        help="Log level, logs go to stderr (default: %(default)s).",
    )


def _setup_logging(level_name: str) -> None:
    """Log to stderr only; the manifest tool writes no log file."""
    level = LOG_LEVELS[level_name]
    logger = get_logger()
    close_handlers(logger)
    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    handler.addFilter(SensitiveLogFilter())
    logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False


def render(records: list, output: str) -> str:
    """Return ``records`` (a list of dicts) as JSON or YAML text."""
    if output == "yaml":
        return str(yaml.safe_dump(records, sort_keys=False, default_flow_style=False))
    return json.dumps(records, indent=2) + "\n"


def run(args: argparse.Namespace) -> int:
    """Run ``manifest list``; returns the exit code (see the module docstring)."""
    _setup_logging(args.log_level)
    try:
        config = load_config(args.config)
        result = list_builds(
            config,
            args.flavor,
            release=args.release,
            build=args.build,
            os_name=args.os_name,
            datacenter=args.datacenter,
        )
    except CephForgeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE if isinstance(exc, ValidationError) else EXIT_FAILURE
    finally:
        close_handlers(get_logger())

    records = [record.to_dict(summary=args.summary) for record in result.records]
    sys.stdout.write(render(records, args.output))
    if not records:
        if args.release and result.missing_releases:
            print(
                f"No manifest file found for release {args.release}.", file=sys.stderr
            )
        else:
            print("No builds found.", file=sys.stderr)
    return EXIT_OK
