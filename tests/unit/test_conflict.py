"""Unit tests for sortafit.conflict — implicit conflict detection."""
from __future__ import annotations

import json
import time
from unittest.mock import MagicMock

import pytest

from sortafit.config import Config
from sortafit.conflict import (
    _files_overlap,
    _paths_overlap,
    detect_conflicts,
    extract_files_from_architect_plan,
    extract_files_from_text,
)


def _make_config(tmp_path, conflict_prevention=True, project_key="TEST"):
    config = Config(
        board_adapter="jira",
        board_domain="test.atlassian.net",
        board_project_key=project_key,
        board_api_token="test-token-do-not-use",
        target_repo=str(tmp_path),
        event_logging="on",
        sorta_root=str(tmp_path),
        conflict_prevention=conflict_prevention,
    )
    (tmp_path / ".sorta").mkdir(exist_ok=True)
    return config


def _adapter_with_descriptions(descriptions: dict[str, str], links: dict[str, str] | None = None):
    """Build a MagicMock adapter that returns the given descriptions and links."""
    adapter = MagicMock()
    adapter.get_card_description.side_effect = lambda key: descriptions.get(key, "")
    link_map = links or {}
    adapter.get_card_links.side_effect = lambda key: link_map.get(key, "")
    return adapter


def _read_events(tmp_path):
    events_file = tmp_path / ".sorta" / "events.jsonl"
    if not events_file.exists():
        return []
    return [json.loads(line) for line in events_file.read_text().strip().splitlines() if line.strip()]


class TestExtractFilesFromText:
    def test_backtick_fenced_path(self):
        text = "Updates `sortafit/foo.py` and adds tests."
        assert "sortafit/foo.py" in extract_files_from_text(text)

    def test_bare_path_with_extension(self):
        text = "Touches sortafit/foo.py for the fix."
        assert "sortafit/foo.py" in extract_files_from_text(text)

    def test_glob_pattern_extracted(self):
        text = "Touches sortafit/runners/*.py to refactor logging."
        assert "sortafit/runners/*.py" in extract_files_from_text(text)

    def test_english_words_not_matched(self):
        text = "The system config is updated."
        assert extract_files_from_text(text) == set()

    def test_empty_text_returns_empty(self):
        assert extract_files_from_text("") == set()


class TestExtractFilesFromArchitectPlan:
    def test_explicit_files_line(self):
        desc = (
            "Original description.\n\n"
            "## Architecture Plan (Sorta)\n"
            "Some preamble.\n"
            "Files: sortafit/foo.py, sortafit/bar.py\n"
        )
        result = extract_files_from_architect_plan(desc)
        assert "sortafit/foo.py" in result
        assert "sortafit/bar.py" in result

    def test_files_line_with_bullet(self):
        desc = (
            "## Architecture Plan (Sorta)\n"
            "- Files: sortafit/baz.py, tests/unit/test_baz.py\n"
        )
        result = extract_files_from_architect_plan(desc)
        assert "sortafit/baz.py" in result
        assert "tests/unit/test_baz.py" in result

    def test_falls_back_to_text_extraction(self):
        desc = (
            "## Architecture Plan (Sorta)\n"
            "Updates `sortafit/foo.py` and `sortafit/bar.py`.\n"
        )
        result = extract_files_from_architect_plan(desc)
        assert "sortafit/foo.py" in result
        assert "sortafit/bar.py" in result

    def test_no_section_returns_empty(self):
        assert extract_files_from_architect_plan("plain description") == set()


class TestPathsOverlap:
    def test_identical_paths_overlap(self):
        assert _paths_overlap("sortafit/foo.py", "sortafit/foo.py")

    def test_glob_matches_concrete_path(self):
        assert _paths_overlap("sortafit/runners/*.py", "sortafit/runners/code.py")
        assert _paths_overlap("sortafit/runners/code.py", "sortafit/runners/*.py")

    def test_disjoint_paths_do_not_overlap(self):
        assert not _paths_overlap("sortafit/foo.py", "sortafit/bar.py")


class TestFilesOverlap:
    def test_returns_descriptors_for_each_overlap(self):
        a = {"sortafit/foo.py"}
        b = {"sortafit/foo.py"}
        assert _files_overlap(a, b) == {"sortafit/foo.py"}

    def test_disjoint_sets_return_empty(self):
        a = {"sortafit/foo.py"}
        b = {"sortafit/bar.py"}
        assert _files_overlap(a, b) == set()


class TestDetectConflictsDescriptionSignal:
    def test_overlapping_paths_in_descriptions_returned_as_conflict(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = _adapter_with_descriptions({
            "TEST-1": "Updates `sortafit/foo.py`.",
            "TEST-2": "Refactors `sortafit/foo.py` for clarity.",
        })
        result = detect_conflicts(["TEST-1", "TEST-2"], adapter, config)
        assert len(result) == 1
        a, b, reason = result[0]
        assert {a, b} == {"TEST-1", "TEST-2"}
        assert "sortafit/foo.py" in reason

    def test_disjoint_file_sets_no_conflict(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = _adapter_with_descriptions({
            "TEST-1": "Updates `sortafit/foo.py`.",
            "TEST-2": "Refactors `sortafit/bar.py`.",
        })
        assert detect_conflicts(["TEST-1", "TEST-2"], adapter, config) == []

    def test_glob_vs_concrete_path_overlap(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = _adapter_with_descriptions({
            "TEST-1": "Refactors all files matching sortafit/runners/*.py.",
            "TEST-2": "Touches `sortafit/runners/code.py`.",
        })
        result = detect_conflicts(["TEST-1", "TEST-2"], adapter, config)
        assert len(result) == 1


class TestDetectConflictsArchitectSignal:
    def test_architect_plan_signal_source(self, tmp_path):
        config = _make_config(tmp_path)
        descriptions = {
            "TEST-1": (
                "Card spec.\n\n"
                "## Architecture Plan (Sorta)\n"
                "Files: sortafit/foo.py\n"
            ),
            "TEST-2": "Plain card mentioning `sortafit/foo.py`.",
        }
        adapter = _adapter_with_descriptions(descriptions)
        result = detect_conflicts(["TEST-1", "TEST-2"], adapter, config)
        assert len(result) == 1

        events = _read_events(tmp_path)
        detected = [e for e in events if e["event"] == "conflict_detected"]
        assert len(detected) == 1
        sources = detected[0]["data"]["signal_source"]
        assert "architect_plan" in sources
        assert "description" in sources


class TestDetectConflictsExplicitLinks:
    def test_explicit_link_excluded(self, tmp_path):
        config = _make_config(tmp_path)
        descriptions = {
            "TEST-1": "Updates `sortafit/foo.py`.",
            "TEST-2": "Updates `sortafit/foo.py`.",
        }
        # TEST-2 is blocked by TEST-1 via an inward "blocks" link.
        links = {"TEST-2": "blocks|inward|TEST-1|In Progress|10069"}
        adapter = _adapter_with_descriptions(descriptions, links=links)
        result = detect_conflicts(["TEST-1", "TEST-2"], adapter, config)
        assert result == []


class TestDetectConflictsGating:
    def test_conflict_prevention_disabled_returns_empty(self, tmp_path):
        config = _make_config(tmp_path, conflict_prevention=False)
        adapter = _adapter_with_descriptions({
            "TEST-1": "Updates `sortafit/foo.py`.",
            "TEST-2": "Updates `sortafit/foo.py`.",
        })
        result = detect_conflicts(["TEST-1", "TEST-2"], adapter, config)
        assert result == []
        assert _read_events(tmp_path) == []


class TestDetectConflictsHistoryFallback:
    def test_history_fallback_used_when_signals_empty(self, tmp_path, monkeypatch):
        config = _make_config(tmp_path)
        adapter = _adapter_with_descriptions({
            "TEST-1": "",
            "TEST-2": "",
        })
        monkeypatch.setattr(
            "sortafit.conflict.extract_files_from_history",
            lambda key, cfg: {"sortafit/x.py"},
        )
        result = detect_conflicts(["TEST-1", "TEST-2"], adapter, config)
        assert len(result) == 1

        events = _read_events(tmp_path)
        detected = [e for e in events if e["event"] == "conflict_detected"]
        assert len(detected) == 1
        assert "history" in detected[0]["data"]["signal_source"]


class TestDetectConflictsEdgeCases:
    def test_self_pair_is_noop(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = _adapter_with_descriptions({
            "TEST-1": "Updates `sortafit/foo.py`.",
        })
        result = detect_conflicts(["TEST-1", "TEST-1"], adapter, config)
        assert result == []
        # No events because no real pair was evaluated.
        events = _read_events(tmp_path)
        assert all(e["event"] not in ("conflict_detected", "conflict_check_passed") for e in events)

    def test_cross_project_pairs_excluded(self, tmp_path):
        config = _make_config(tmp_path, project_key="TEST")
        adapter = _adapter_with_descriptions({
            "TEST-1": "Updates `sortafit/foo.py`.",
            "OTHER-9": "Updates `sortafit/foo.py`.",
        })
        result = detect_conflicts(["TEST-1", "OTHER-9"], adapter, config)
        assert result == []

    def test_empty_description_handled(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = _adapter_with_descriptions({
            "TEST-1": "",
            "TEST-2": "",
        })
        result = detect_conflicts(["TEST-1", "TEST-2"], adapter, config)
        assert result == []

    def test_perf_sanity(self, tmp_path):
        config = _make_config(tmp_path)
        # 50 cards, 20 disjoint paths each.
        descriptions = {}
        for i in range(50):
            paths = [f"`sortafit/group{i}/file{j}.py`" for j in range(20)]
            descriptions[f"TEST-{i + 1}"] = "Touches " + ", ".join(paths)
        adapter = _adapter_with_descriptions(descriptions)
        keys = list(descriptions.keys())
        start = time.perf_counter()
        result = detect_conflicts(keys, adapter, config)
        elapsed = time.perf_counter() - start
        assert result == []
        # Generous bound — just guarding against quadratic blow-up.
        assert elapsed < 5.0


class TestDetectConflictsEvents:
    def test_event_emitted_with_expected_keys(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = _adapter_with_descriptions({
            "TEST-1": "Updates `sortafit/foo.py`.",
            "TEST-2": "Updates `sortafit/foo.py`.",
        })
        detect_conflicts(["TEST-1", "TEST-2"], adapter, config)

        events = _read_events(tmp_path)
        detected = [e for e in events if e["event"] == "conflict_detected"]
        assert len(detected) == 1
        data = detected[0]["data"]
        assert {data["card_a"], data["card_b"]} == {"TEST-1", "TEST-2"}
        assert "sortafit/foo.py" in data["overlap"]
        assert "description" in data["signal_source"]
        assert data["action"] == "serialized"

    def test_check_passed_event_emitted_on_clean_pair(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = _adapter_with_descriptions({
            "TEST-1": "Updates `sortafit/foo.py`.",
            "TEST-2": "Updates `sortafit/bar.py`.",
        })
        detect_conflicts(["TEST-1", "TEST-2"], adapter, config)

        events = _read_events(tmp_path)
        passed = [e for e in events if e["event"] == "conflict_check_passed"]
        assert len(passed) == 1
        assert {passed[0]["data"]["card_a"], passed[0]["data"]["card_b"]} == {"TEST-1", "TEST-2"}

    def test_excluded_pair_emits_no_event(self, tmp_path):
        config = _make_config(tmp_path)
        adapter = _adapter_with_descriptions(
            {
                "TEST-1": "Updates `sortafit/foo.py`.",
                "TEST-2": "Updates `sortafit/foo.py`.",
            },
            links={"TEST-2": "blocks|inward|TEST-1|In Progress|10069"},
        )
        detect_conflicts(["TEST-1", "TEST-2"], adapter, config)

        events = _read_events(tmp_path)
        # Excluded pair: no conflict_detected and no conflict_check_passed.
        assert not any(
            e["event"] in ("conflict_detected", "conflict_check_passed") for e in events
        )


class TestExtractFilesNoiseFiltering:
    """Tokens that merely contain a dot are not file paths. With
    CONFLICT_PREVENTION feeding the scheduler, noise like ``e.g`` would
    serialize every pair of cards."""

    @pytest.mark.parametrize("text", [
        "Use the cache, e.g. redis, i.e. something fast.",
        "Bump to v1.2.3 and 2.0.1.",
        "Sorta.Fit posts a comment.",
        "See https://example.com/docs for details.",
    ])
    def test_prose_noise_not_extracted(self, text):
        assert extract_files_from_text(text) == set()

    def test_real_paths_still_extracted_next_to_noise(self):
        text = "Update `config.py` and sortafit/utils.py, e.g. the logger."
        assert extract_files_from_text(text) == {"config.py", "sortafit/utils.py"}


class TestParseFilesLine:
    def test_splits_comma_list_and_strips_markup(self):
        from sortafit.conflict import parse_files_line
        assert parse_files_line("- Files: `a/b.py`, c/d.py., tests/*.py") == {
            "a/b.py", "c/d.py", "tests/*.py",
        }

    def test_non_files_line_returns_none(self):
        from sortafit.conflict import parse_files_line
        assert parse_files_line("- a/b.py — description") is None

    def test_rejects_non_path_tokens(self):
        from sortafit.conflict import parse_files_line
        assert parse_files_line("Files: none, TBD") == set()


class TestCardFootprint:
    def test_union_of_description_and_plan(self):
        from sortafit.conflict import card_footprint
        desc = (
            "Touch `sortafit/x.py`.\n\n---\n## Architecture Plan (Sorta)\n"
            "- Files: sortafit/y.py\n"
        )
        assert card_footprint("TEST-1", desc, None) == {"sortafit/x.py", "sortafit/y.py"}

    def test_history_hook_included(self, monkeypatch, tmp_path):
        from sortafit.conflict import card_footprint
        config = _make_config(tmp_path)
        monkeypatch.setattr(
            "sortafit.conflict.extract_files_from_history",
            lambda key, cfg: {"hist/file.py"},
        )
        assert card_footprint("TEST-1", "", config) == {"hist/file.py"}

    def test_no_adapter_calls(self):
        from sortafit.conflict import card_footprint
        # Pure function of the already-fetched description.
        assert card_footprint("TEST-1", "", None) == set()


class TestFilesOverlapForTracker:
    def test_glob_aware_overlap_helper(self):
        from sortafit.conflict import files_overlap
        assert files_overlap({"sortafit/runners/*.py"}, {"sortafit/runners/code.py"})
        assert not files_overlap({"a/x.py"}, {"b/y.py"})
