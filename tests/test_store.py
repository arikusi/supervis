"""Tests for supervis.store — saved sessions."""

import json
import stat
import time
from unittest.mock import MagicMock

from supervis import store
from supervis.paths import sessions_dir
from supervis.session import Session


def _session(request: str = "add a health endpoint", project: str = "/proj", **kw) -> Session:
    session = Session(client=MagicMock(), project_dir=project, **kw)
    session.messages = [{"role": "system", "content": "sys"}]
    session.add_user_message(request)
    return session


class TestSaveAndLoad:
    def test_round_trip(self):
        session = _session()
        session.set_plan([{"title": "implement", "status": "done"}])
        session.claude_session_id = "claude-abc"

        path = store.save(session)
        data = store.load(session.session_id)

        assert path == sessions_dir() / f"{session.session_id}.json"
        assert data["session_id"] == session.session_id
        assert data["messages"] == session.messages
        assert data["plan"] == session.plan
        assert data["claude_session_id"] == "claude-abc"

    def test_the_file_is_private(self):
        """It holds everything that was said, so nobody else on the machine gets to read it."""
        path = store.save(_session())
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    def test_no_credentials_reach_the_disk(self):
        session = _session()
        session.client.api_key = "sk-very-secret-key"
        path = store.save(session)
        assert "sk-very-secret-key" not in path.read_text()

    def test_unicode_is_stored_readably(self):
        path = store.save(_session("şu hatayı düzelt"))
        assert "şu hatayı düzelt" in path.read_text(encoding="utf-8")

    def test_saving_again_replaces_and_leaves_no_temp_file(self):
        session = _session()
        store.save(session)
        session.add_user_message("and add tests")
        store.save(session)

        assert len(store.load(session.session_id)["messages"]) == 3
        assert [p.name for p in sessions_dir().iterdir()] == [f"{session.session_id}.json"]

    def test_a_failed_write_is_survivable(self, monkeypatch, tmp_path):
        blocker = tmp_path / "file-in-the-way"
        blocker.write_text("")
        monkeypatch.setenv("SUPERVIS_DATA_DIR", str(blocker))
        assert store.save(_session()) is None

    def test_load_missing_or_corrupt(self):
        assert store.load("nope") is None

        sessions_dir().mkdir(parents=True, exist_ok=True)
        (sessions_dir() / "broken.json").write_text("{not json")
        (sessions_dir() / "list.json").write_text("[1, 2]")
        (sessions_dir() / "anonymous.json").write_text('{"messages": []}')
        assert store.load("broken") is None
        assert store.load("list") is None
        assert store.load("anonymous") is None

    def test_save_if_enabled_respects_the_switch(self):
        off = _session(persist=False)
        store.save_if_enabled(off)
        assert store.load(off.session_id) is None

        on = _session(persist=True)
        store.save_if_enabled(on)
        assert store.load(on.session_id) is not None


class TestListing:
    def _save_at(self, session: Session, when: float) -> None:
        path = store.save(session)
        data = json.loads(path.read_text())
        data["updated_at"] = when
        path.write_text(json.dumps(data))

    def test_newest_first_and_filtered_by_project(self):
        old = _session("old work")
        new = _session("new work")
        other = _session("other project", project="/elsewhere")
        self._save_at(old, 1000.0)
        self._save_at(new, 2000.0)
        self._save_at(other, 3000.0)

        mine = store.list_sessions("/proj")
        assert [e["title"] for e in mine] == ["new work", "old work"]
        assert [e["title"] for e in store.list_sessions()] == ["other project", "new work", "old work"]

    def test_entries_carry_a_count_instead_of_the_messages(self):
        session = _session()
        session.messages.append({"role": "assistant", "content": "done"})
        store.save(session)

        entry = store.list_sessions("/proj")[0]
        assert "messages" not in entry
        assert entry["message_count"] == 2  # the system prompt is not a message anyone sent

    def test_broken_files_are_skipped(self):
        store.save(_session())
        (sessions_dir() / "broken.json").write_text("{not json")
        assert len(store.list_sessions()) == 1

    def test_no_directory_yet(self):
        assert store.list_sessions() == []


class TestFind:
    def test_no_reference_means_the_latest_for_this_project(self):
        first = _session("first")
        second = _session("second")
        store.save(first)
        path = store.save(second)
        data = json.loads(path.read_text())
        data["updated_at"] = time.time() + 100
        path.write_text(json.dumps(data))
        store.save(_session("elsewhere", project="/elsewhere"))

        assert store.find(None, "/proj")["session_id"] == second.session_id
        assert store.find("", "/proj")["session_id"] == second.session_id

    def test_nothing_saved_for_this_project(self):
        store.save(_session(project="/elsewhere"))
        assert store.find(None, "/proj") is None

    def test_exact_id(self):
        session = _session()
        store.save(session)
        assert store.find(session.session_id, "/proj")["session_id"] == session.session_id

    def test_an_id_from_another_project_can_be_named_explicitly(self):
        session = _session(project="/elsewhere")
        store.save(session)
        assert store.find(session.session_id, "/proj")["project_dir"] == "/elsewhere"

    def test_unique_prefix(self):
        a = _session()
        a.session_id = "abc111aaaaaa"
        b = _session()
        b.session_id = "abd222bbbbbb"
        store.save(a)
        store.save(b)

        assert store.find("abc", "/proj")["session_id"] == "abc111aaaaaa"
        assert store.find("ab", "/proj") is None, "an ambiguous prefix must not pick one at random"
        assert store.find("zzz", "/proj") is None


class TestDescribe:
    def test_one_line_with_the_essentials(self):
        entry = {
            "session_id": "abc123def456",
            "updated_at": 0,
            "title": "add a health endpoint",
            "message_count": 7,
            "plan": [{"title": "a", "status": "done"}, {"title": "b", "status": "skipped"}, {"title": "c"}],
        }
        line = store.describe(entry)
        assert line.startswith("abc123def456  ")
        assert "  7 msgs" in line
        assert "plan 2/3" in line
        assert line.endswith("add a health endpoint")
        assert "\n" not in line

    def test_a_session_with_nothing_in_it(self):
        line = store.describe({"session_id": "abc"})
        assert "(no messages)" in line
        assert "plan" not in line
