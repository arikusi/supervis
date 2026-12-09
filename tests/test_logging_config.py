"""Tests for supervis.logging_config module."""

import logging
import stat

import pytest

from supervis.logging_config import log_file, setup_logging


def _flush() -> None:
    for handler in logging.getLogger("supervis").handlers:
        handler.flush()


def _stream_handlers() -> list[logging.Handler]:
    handlers = logging.getLogger("supervis").handlers
    return [h for h in handlers if isinstance(h, logging.StreamHandler) and not hasattr(h, "baseFilename")]


class TestSetupLogging:
    @pytest.fixture(autouse=True)
    def _clean_handlers(self):
        root = logging.getLogger("supervis")
        saved, root.handlers = root.handlers, []
        yield
        for handler in root.handlers:
            handler.close()
        root.handlers = saved

    def test_the_log_lives_in_the_data_directory(self, monkeypatch, tmp_path):
        monkeypatch.setenv("SUPERVIS_DATA_DIR", str(tmp_path / "data"))
        assert log_file() == tmp_path / "data" / "supervis.log"

    def test_creates_file_handler(self):
        setup_logging(debug=False)
        root = logging.getLogger("supervis")
        assert any(hasattr(h, "baseFilename") for h in root.handlers)
        assert log_file().exists()

    def test_the_log_is_private(self):
        setup_logging()
        assert stat.S_IMODE(log_file().stat().st_mode) == 0o600

    def test_info_is_recorded_by_default_and_debug_is_not(self):
        setup_logging(debug=False)
        logger = logging.getLogger("supervis.test")
        logger.info("worth keeping")
        logger.debug("noisy detail")
        _flush()

        text = log_file().read_text()
        assert "worth keeping" in text
        assert "noisy detail" not in text

    def test_debug_records_everything(self):
        setup_logging(debug=True)
        logging.getLogger("supervis.test").debug("noisy detail")
        _flush()
        assert "noisy detail" in log_file().read_text()

    def test_debug_adds_stream_handler(self):
        setup_logging(debug=True)
        assert len(_stream_handlers()) == 1

    def test_no_stream_handler_without_debug(self):
        setup_logging(debug=False)
        assert len(_stream_handlers()) == 0

    def test_console_can_be_set_apart_from_debug(self):
        setup_logging(debug=True, console=False)
        assert len(_stream_handlers()) == 0

    def test_calling_it_twice_does_not_stack_handlers(self):
        setup_logging(debug=True)
        setup_logging(debug=True)
        assert len(logging.getLogger("supervis").handlers) == 2

    def test_an_unwritable_data_directory_does_not_stop_startup(self, monkeypatch, tmp_path, capsys):
        blocker = tmp_path / "not-a-directory"
        blocker.write_text("")
        monkeypatch.setenv("SUPERVIS_DATA_DIR", str(blocker / "data"))

        setup_logging(debug=False)

        assert "no log file" in capsys.readouterr().err
        assert logging.getLogger("supervis").handlers == []
