"""Tests for cephforge.cli.parser: hints for options placed before the action."""

import pytest

from cephforge import cli
from cephforge.cli import exit_codes


def _error(capsys, argv):
    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args(argv)
    assert exc.value.code == exit_codes.EXIT_USAGE
    return capsys.readouterr().err


class TestActionHint:
    def test_action_given_as_option(self, capsys):
        err = _error(
            capsys, ["manifest", "--list", "--flavor", "redhat", "--release", "9.1"]
        )
        assert "invalid choice: 'redhat'" in err
        assert "hint: 'list' is an action, not an option" in err
        assert "use 'cephforge manifest list ...'" in err

    def test_action_given_as_option_only(self, capsys):
        err = _error(capsys, ["manifest", "--list"])
        assert "the following arguments are required: ACTION" in err
        assert "hint: 'list' is an action, not an option" in err

    def test_action_with_equals(self, capsys):
        err = _error(capsys, ["provision", "--up=1", "x"])
        assert "hint: 'up' is an action, not an option" in err

    def test_unknown_option_before_action(self, capsys):
        err = _error(capsys, ["provision", "--foo", "x"])
        assert "invalid choice: 'x'" in err
        assert "hint: '--foo' was given before the action" in err
        assert "{up,destroy,status,datasource,ds}" in err

    def test_no_hint_for_plain_typo(self, capsys):
        err = _error(capsys, ["manifest", "bogus"])
        assert "invalid choice: 'bogus'" in err
        assert "hint" not in err

    def test_no_hint_when_action_missing_without_options(self, capsys):
        err = _error(capsys, ["manifest"])
        assert "the following arguments are required: ACTION" in err
        assert "hint" not in err

    def test_no_hint_for_errors_after_the_action(self, capsys):
        err = _error(capsys, ["manifest", "list", "--flavor", "x"])
        assert "argument --flavor: invalid choice: 'x'" in err
        assert "hint" not in err

    def test_no_action_hint_at_top_level(self, capsys):
        err = _error(capsys, ["--foo"])
        assert "the following arguments are required: TOOL" in err
        assert "hint" not in err

    def test_no_action_hint_for_invalid_tool(self, capsys):
        err = _error(capsys, ["--foo", "bar"])
        assert "argument TOOL: invalid choice: 'bar'" in err
        assert "hint" not in err

    def test_valid_command_still_parses(self):
        args = cli.build_parser().parse_args(["manifest", "list", "--flavor", "redhat"])
        assert args.action == "list"
        assert args.flavor == "redhat"
