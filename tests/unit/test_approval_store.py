"""Unit tests for sortafit.approval_store -- HITL approval persistence."""
from __future__ import annotations

import json

import pytest

from sortafit.approval_store import (
    ApprovalRecord,
    approvals_dir,
    clear,
    read_decision,
    record_decision,
    record_path,
    write_request,
)


class TestRecordPath:
    def test_includes_card_and_checkpoint(self, tmp_path):
        path = record_path(tmp_path, "TEST-1", "pre-pr")
        assert path.parent == approvals_dir(tmp_path)
        assert path.name == "TEST-1__pre-pr.json"

    def test_sanitizes_unsafe_characters(self, tmp_path):
        path = record_path(tmp_path, "FOO/BAR\\BAZ", "weird:check")
        assert "/" not in path.name
        assert "\\" not in path.name
        assert ":" not in path.name


class TestWriteRequest:
    def test_creates_pending_record(self, tmp_path):
        record = write_request(
            tmp_path, "TEST-1", "pre-pr",
            runner_name="code", correlation_id="abc12345",
        )
        assert record.status == "pending"
        assert record.correlation_id == "abc12345"
        assert record.runner_name == "code"
        assert record.card_key == "TEST-1"
        assert record.checkpoint == "pre-pr"
        assert record.requested_at  # populated
        assert record.decided_at is None

    def test_writes_to_disk(self, tmp_path):
        write_request(
            tmp_path, "TEST-1", "pre-pr",
            runner_name="code", correlation_id="abc12345",
        )
        path = record_path(tmp_path, "TEST-1", "pre-pr")
        assert path.exists()
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["status"] == "pending"
        assert data["correlation_id"] == "abc12345"

    def test_creates_parent_dir(self, tmp_path):
        nested = tmp_path / "fresh-root"
        write_request(
            nested, "TEST-1", "pre-pr",
            runner_name="code", correlation_id="abc",
        )
        assert (nested / ".sorta" / "approvals" / "TEST-1__pre-pr.json").exists()


class TestReadDecision:
    def test_returns_none_when_missing(self, tmp_path):
        assert read_decision(tmp_path, "TEST-1", "pre-pr") is None

    def test_round_trip(self, tmp_path):
        write_request(
            tmp_path, "TEST-1", "pre-pr",
            runner_name="code", correlation_id="abc",
        )
        record = read_decision(tmp_path, "TEST-1", "pre-pr")
        assert record is not None
        assert record.status == "pending"
        assert record.correlation_id == "abc"

    def test_corrupt_json_returns_none(self, tmp_path, capsys):
        path = record_path(tmp_path, "TEST-1", "pre-pr")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not valid json", encoding="utf-8")
        assert read_decision(tmp_path, "TEST-1", "pre-pr") is None
        err = capsys.readouterr().err
        assert "unreadable" in err

    def test_unknown_status_returns_none(self, tmp_path, capsys):
        path = record_path(tmp_path, "TEST-1", "pre-pr")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"status": "wat"}), encoding="utf-8")
        assert read_decision(tmp_path, "TEST-1", "pre-pr") is None
        err = capsys.readouterr().err
        assert "wat" in err

    def test_non_object_payload_returns_none(self, tmp_path, capsys):
        path = record_path(tmp_path, "TEST-1", "pre-pr")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
        assert read_decision(tmp_path, "TEST-1", "pre-pr") is None


class TestRecordDecision:
    def test_promotes_pending_to_approved(self, tmp_path):
        write_request(
            tmp_path, "TEST-1", "pre-pr",
            runner_name="code", correlation_id="abc",
        )
        record = record_decision(
            tmp_path, "TEST-1", "pre-pr",
            status="approved", decided_by="ops@example.com",
        )
        assert record.status == "approved"
        assert record.decided_at
        assert record.decided_by == "ops@example.com"
        # correlation id preserved from original request
        assert record.correlation_id == "abc"

    def test_promotes_pending_to_rejected_with_reason(self, tmp_path):
        write_request(
            tmp_path, "TEST-1", "pre-pr",
            runner_name="code", correlation_id="abc",
        )
        record = record_decision(
            tmp_path, "TEST-1", "pre-pr",
            status="rejected", reason="needs more thought",
        )
        assert record.status == "rejected"
        assert record.reason == "needs more thought"

    def test_creates_record_when_missing(self, tmp_path):
        record = record_decision(
            tmp_path, "TEST-1", "pre-pr",
            status="approved", decided_by="ops@example.com",
            runner_name="code", correlation_id="abc",
        )
        assert record.status == "approved"
        # Must persist to disk so a later read sees it.
        assert read_decision(tmp_path, "TEST-1", "pre-pr") is not None

    def test_invalid_status_raises(self, tmp_path):
        with pytest.raises(ValueError, match="Invalid approval status"):
            record_decision(tmp_path, "TEST-1", "pre-pr", status="maybe")


class TestClear:
    def test_clear_removes_record(self, tmp_path):
        write_request(
            tmp_path, "TEST-1", "pre-pr",
            runner_name="code", correlation_id="abc",
        )
        clear(tmp_path, "TEST-1", "pre-pr")
        assert read_decision(tmp_path, "TEST-1", "pre-pr") is None

    def test_clear_missing_is_noop(self, tmp_path):
        # Should not raise even if the file doesn't exist.
        clear(tmp_path, "GONE-1", "pre-pr")


class TestApprovalRecord:
    def test_to_dict_round_trip(self):
        record = ApprovalRecord(
            card_key="TEST-1", checkpoint="pre-pr", runner_name="code",
            status="approved", correlation_id="abc",
            requested_at="2024-01-01T00:00:00Z",
            decided_at="2024-01-02T00:00:00Z",
            decided_by="ops",
            reason="ok",
        )
        result = ApprovalRecord.from_dict(record.to_dict())
        assert result == record

    def test_from_dict_drops_unknown_keys(self):
        record = ApprovalRecord.from_dict(
            {"card_key": "TEST-1", "status": "approved", "extra": "ignored"},
        )
        assert record.card_key == "TEST-1"
        assert record.status == "approved"


class TestGateContextFields:
    """The gate persists the approval code and the approved head SHA so the
    code runner can open the PR from exactly the approved commit."""

    def test_write_request_persists_code_sha_and_context(self, tmp_path):
        write_request(
            tmp_path, "TEST-1", "pre-pr",
            runner_name="code", correlation_id="abc",
            approval_code="secret-code-1", head_sha="deadbeef",
            context={"branch": "claude/TEST-1-x", "summary": "did things"},
        )
        record = read_decision(tmp_path, "TEST-1", "pre-pr")
        assert record.approval_code == "secret-code-1"
        assert record.head_sha == "deadbeef"
        assert record.context == {"branch": "claude/TEST-1-x", "summary": "did things"}

    def test_record_decision_preserves_code_sha_and_context(self, tmp_path):
        write_request(
            tmp_path, "TEST-1", "pre-pr",
            runner_name="code", correlation_id="abc",
            approval_code="secret-code-1", head_sha="deadbeef",
            context={"branch": "b"},
        )
        record = record_decision(
            tmp_path, "TEST-1", "pre-pr", status="approved", decided_by="cli",
        )
        assert record.approval_code == "secret-code-1"
        assert record.head_sha == "deadbeef"
        assert record.context == {"branch": "b"}

    def test_legacy_record_without_new_fields_loads(self, tmp_path):
        path = record_path(tmp_path, "TEST-1", "pre-pr")
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({
            "card_key": "TEST-1", "checkpoint": "pre-pr",
            "status": "pending", "correlation_id": "abc",
        }), encoding="utf-8")
        record = read_decision(tmp_path, "TEST-1", "pre-pr")
        assert record.approval_code == ""
        assert record.head_sha == ""
        assert record.context == {}


class TestAtomicWrite:
    def test_failed_replace_leaves_previous_record_intact(self, tmp_path, monkeypatch):
        write_request(
            tmp_path, "TEST-1", "pre-pr",
            runner_name="code", correlation_id="original",
        )

        def _boom(src, dst):
            raise OSError("disk full")

        monkeypatch.setattr("sortafit.approval_store.os.replace", _boom)
        record_decision(
            tmp_path, "TEST-1", "pre-pr", status="approved", decided_by="cli",
        )
        monkeypatch.undo()

        record = read_decision(tmp_path, "TEST-1", "pre-pr")
        # The interrupted write never clobbered the existing record...
        assert record.status == "pending"
        assert record.correlation_id == "original"
        # ...and left no temp files behind.
        leftovers = [
            p.name for p in approvals_dir(tmp_path).iterdir()
            if p.name != "TEST-1__pre-pr.json"
        ]
        assert leftovers == []

    def test_write_uses_replace(self, tmp_path, monkeypatch):
        calls = []
        import os as _os
        real_replace = _os.replace

        def _spy(src, dst):
            calls.append((str(src), str(dst)))
            return real_replace(src, dst)

        monkeypatch.setattr("sortafit.approval_store.os.replace", _spy)
        write_request(
            tmp_path, "TEST-1", "pre-pr",
            runner_name="code", correlation_id="abc",
        )
        assert len(calls) == 1
        assert calls[0][1] == str(record_path(tmp_path, "TEST-1", "pre-pr"))
        assert read_decision(tmp_path, "TEST-1", "pre-pr").correlation_id == "abc"
