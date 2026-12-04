"""Unit tests for sortafit.adapters.config_loader — the one shell-assignment parser.

Covers both adapter ``*.config.sh`` files and the ``.env`` lines that
``sortafit.config.parse_env_file`` delegates to it.
"""
from sortafit.adapters.config_loader import (
    load_adapter_config,
    parse_assignment_line,
    parse_assignments,
)


HAND_EDITED_SAMPLE = (
    "﻿#!/usr/bin/env bash\r\n"
    "# Jira adapter configuration -- status and transition IDs\r\n"
    "\r\n"
    "# Status ID -> display name\r\n"
    'STATUS_10000="To Do"\r\n'
    "export STATUS_10070='Refined'   # refined lane\r\n"
    "STATUS_10069=Agent # unquoted with a comment\r\n"
    '   STATUS_10036="QA #1"  # quoted hash survives\r\n'
    "STATUS_10002=Done\r\n"
    "\r\n"
    "# How to transition a card TO each status\r\n"
    "TRANSITION_TO_10000=11\r\n"
    "export TRANSITION_TO_10070=5  # refine\r\n"
    'TRANSITION_TO_10002="31"\r\n'
    "SOMETHING_ELSE=ignored\r\n"
    "this line has no equals sign\r\n"
)


class TestLoadAdapterConfig:
    def test_missing_file_returns_empty(self, tmp_path):
        assert load_adapter_config(tmp_path / "nope.config.sh") == ({}, {})

    def test_hand_edited_sample(self, tmp_path):
        path = tmp_path / "jira.config.sh"
        path.write_bytes(HAND_EDITED_SAMPLE.encode("utf-8"))
        statuses, transitions = load_adapter_config(path)
        assert statuses == {
            "STATUS_10000": "To Do",
            "STATUS_10070": "Refined",
            "STATUS_10069": "Agent",
            "STATUS_10036": "QA #1",
            "STATUS_10002": "Done",
        }
        assert transitions == {
            "TRANSITION_TO_10000": "11",
            "TRANSITION_TO_10070": "5",
            "TRANSITION_TO_10002": "31",
        }

    def test_wizard_written_format(self, tmp_path):
        path = tmp_path / "linear.config.sh"
        path.write_text(
            'STATUS_abc_123="Todo"\nTRANSITION_TO_abc_123=abc-123\n',
            encoding="utf-8",
        )
        statuses, transitions = load_adapter_config(path)
        assert statuses == {"STATUS_abc_123": "Todo"}
        assert transitions == {"TRANSITION_TO_abc_123": "abc-123"}


class TestParseAssignmentLine:
    def test_blank_and_comment_lines(self):
        assert parse_assignment_line("") is None
        assert parse_assignment_line("   ") is None
        assert parse_assignment_line("# KEY=value") is None
        assert parse_assignment_line("no equals here") is None

    def test_plain(self):
        assert parse_assignment_line("KEY=value") == ("KEY", "value")

    def test_export_prefix(self):
        assert parse_assignment_line("export KEY=value") == ("KEY", "value")
        assert parse_assignment_line("export   KEY=value") == ("KEY", "value")

    def test_key_named_export_is_not_a_prefix(self):
        assert parse_assignment_line("exported=1") == ("exported", "1")

    def test_double_and_single_quotes(self):
        assert parse_assignment_line('K="a b"') == ("K", "a b")
        assert parse_assignment_line("K='a b'") == ("K", "a b")

    def test_inline_comments(self):
        assert parse_assignment_line("K=300  # five minutes") == ("K", "300")
        assert parse_assignment_line("K=	300	# tab") == ("K", "300")
        assert parse_assignment_line('K="x" # trailing') == ("K", "x")
        assert parse_assignment_line("K= # nothing") == ("K", "")

    def test_hash_inside_token_kept(self):
        assert parse_assignment_line("K=a#b") == ("K", "a#b")
        assert parse_assignment_line("K=#1") == ("K", "#1")

    def test_trailing_carriage_return(self):
        assert parse_assignment_line("K=v\r") == ("K", "v")

    def test_value_containing_equals(self):
        assert parse_assignment_line("TARGET_REPOS=a=/x,b=/y") == ("TARGET_REPOS", "a=/x,b=/y")

    def test_quoted_value_with_inner_unescaped_quotes(self):
        """The wizard writes ``"{v}"`` without escaping; keep the old outer-strip behavior."""
        assert parse_assignment_line('K="say "hi" now"') == ("K", 'say "hi" now')

    def test_wizard_quoted_values_round_trip(self):
        """Every value the setup wizard wraps in double quotes reads back unchanged."""
        for value in ['my "agent" #1', '"quoted"', "a=b", 'x"', "  padded  ",
                      "C:\\Repos\\my project", "$HOME", "it's", "'single'", "a # b"]:
            assert parse_assignment_line(f'K="{value}"') == ("K", value), value


class TestParseAssignments:
    def test_later_assignments_win(self):
        assert parse_assignments("A=1\nA=2\n") == {"A": "2"}

    def test_bom_is_stripped(self):
        assert parse_assignments("﻿A=1\n") == {"A": "1"}
