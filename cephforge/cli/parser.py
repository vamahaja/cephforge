"""Argument parser that explains misplaced options before an action.

argparse validates the positional ACTION before it reports unknown options.
``cephforge manifest --list --flavor redhat`` therefore fails with "invalid
choice: 'redhat'", which points at the wrong token. This parser adds a hint to
that error. Sub-parsers created with ``add_parser`` use the same class, but
only the parsers of the tools (``manifest``, ``provision``), whose positional
is the ACTION, give the hint. The top-level parser, whose positional is the
TOOL, does not.
"""

import argparse
import re
import sys
from typing import Optional

_INVALID_CHOICE = re.compile(r"invalid choice: '(?P<value>[^']*)'")
_HELP_OPTIONS = ("-h", "--help")
ACTION_DEST = "action"


class CephForgeParser(argparse.ArgumentParser):
    """``ArgumentParser`` that hints at options placed before the action."""

    _raw_args: list

    def parse_known_args(self, args=None, namespace=None):
        """Remember the arguments of this parser for the error hint."""
        self._raw_args = list(sys.argv[1:] if args is None else args)
        return super().parse_known_args(args, namespace)

    def error(self, message: str):
        """Print the usage and the message, plus a hint when one applies."""
        hint = self._hint(message)
        super().error(f"{message}\n{hint}" if hint else message)

    def _choices(self) -> list:
        """Return the names of the actions of this parser (none for TOOL)."""
        for action in self._actions:
            if (
                isinstance(action, argparse._SubParsersAction)
                and action.dest == ACTION_DEST
            ):
                return list(action.choices)
        return []

    def _hint(self, message: str) -> Optional[str]:
        """Return a hint for a misplaced option, or None."""
        choices = self._choices()
        raw_args = getattr(self, "_raw_args", [])
        if not choices:
            return None
        match = _INVALID_CHOICE.search(message)
        if match:
            value = match.group("value")
            if value not in raw_args:
                return None
            leading = raw_args[: raw_args.index(value)]
        elif "arguments are required" in message:
            leading = raw_args
        else:
            return None
        stray = [
            arg for arg in leading if arg.startswith("-") and arg not in _HELP_OPTIONS
        ]
        if not stray:
            return None
        for arg in stray:
            name = arg.lstrip("-").split("=", 1)[0]
            if name in choices:
                return (
                    f"hint: '{name}' is an action, not an option: use "
                    f"'{self.prog} {name} ...' (see '{self.prog} {name} --help')"
                )
        return (
            f"hint: '{stray[0]}' was given before the action. Options go after "
            f"it: '{self.prog} {{{','.join(choices)}}} [options]' "
            f"(see '{self.prog} <action> --help')"
        )
