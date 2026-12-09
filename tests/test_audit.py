"""Tests for supervis.audit — the JSONL trail of what happened in a session."""

import json
import stat

from supervis.audit import AuditLog
from supervis.paths import audit_dir, config_dir, data_dir, sessions_dir


def _records(log: AuditLog) -> list[dict]:
    return [json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines()]


class TestAuditLog:
    def test_off_by_default(self, tmp_path):
        log = AuditLog()
        assert not log.enabled
        log.write("anything", detail="ignored")  # must not raise, must not create files
        assert not audit_dir().exists()

    def test_one_json_object_per_line(self):
        log = AuditLog.for_session("abc123")
        log.write("user_message", text="add a /health endpoint")
        log.write("worker_run", status="done", tool_calls=4, cost_usd=0.12)

        first, second = _records(log)
        assert first["kind"] == "user_message"
        assert first["session"] == "abc123"
        assert first["text"] == "add a /health endpoint"
        assert first["ts"].endswith("+00:00")
        assert second == {**second, "kind": "worker_run", "status": "done", "tool_calls": 4, "cost_usd": 0.12}

    def test_named_after_the_session_and_private(self):
        log = AuditLog.for_session("abc123")
        log.write("session_start")
        assert log.path == audit_dir() / "abc123.jsonl"
        assert stat.S_IMODE(log.path.stat().st_mode) == 0o600

    def test_long_text_is_clipped(self):
        """One runaway reply must not turn the log into a copy of the conversation."""
        log = AuditLog.for_session("abc123")
        log.write("supervisor_turn", content="x" * 10_000, model="deepseek-flash")

        record = _records(log)[0]
        assert len(record["content"]) < 4100
        assert "6000 more chars" in record["content"]
        assert record["model"] == "deepseek-flash"

    def test_unicode_and_odd_values_survive(self):
        log = AuditLog.for_session("abc123")
        log.write("tool", name="read_file", arguments={"path": "çalışma/notlar.md"}, when=object())

        text = log.path.read_text(encoding="utf-8")
        assert "çalışma/notlar.md" in text
        assert _records(log)[0]["arguments"] == {"path": "çalışma/notlar.md"}

    def test_a_write_failure_switches_it_off_instead_of_breaking_the_run(self, tmp_path):
        blocker = tmp_path / "file-in-the-way"
        blocker.write_text("")
        log = AuditLog(blocker / "audit" / "abc.jsonl", "abc")

        log.write("first")  # fails, and must not raise
        assert not log.enabled
        log.write("second")  # silently skipped from here on


class TestPaths:
    def test_the_override_wins(self, monkeypatch, tmp_path):
        monkeypatch.setenv("SUPERVIS_DATA_DIR", str(tmp_path / "custom"))
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
        assert data_dir() == tmp_path / "custom"
        assert sessions_dir() == tmp_path / "custom" / "sessions"
        assert audit_dir() == tmp_path / "custom" / "audit"

    def test_xdg_data_home(self, monkeypatch, tmp_path):
        monkeypatch.delenv("SUPERVIS_DATA_DIR")
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
        assert data_dir() == tmp_path / "xdg" / "supervis"

    def test_default_is_under_local_share(self, monkeypatch, tmp_path):
        monkeypatch.delenv("SUPERVIS_DATA_DIR")
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        assert data_dir() == tmp_path / ".local" / "share" / "supervis"

    def test_config_dir_honours_xdg(self, monkeypatch, tmp_path):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
        assert config_dir() == tmp_path / "cfg" / "supervis"
        monkeypatch.delenv("XDG_CONFIG_HOME")
        monkeypatch.setenv("HOME", str(tmp_path))
        assert config_dir() == tmp_path / ".config" / "supervis"
