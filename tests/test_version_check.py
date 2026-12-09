"""Tests for supervis.version_check module."""

import json
from unittest.mock import MagicMock, patch

import pytest

from supervis.version_check import UPGRADE_HINT, _fetch_latest, _is_newer, check_for_update, check_for_update_sync


class TestFetchLatest:
    def test_returns_version(self):
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({"info": {"version": "2.0.0"}}).encode()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("supervis.version_check.urlopen", return_value=mock_resp):
            result = _fetch_latest()
        assert result == "2.0.0"

    def test_returns_none_on_network_error(self):
        with patch("supervis.version_check.urlopen", side_effect=OSError("no network")):
            result = _fetch_latest()
        assert result is None

    def test_returns_none_on_bad_json(self):
        mock_resp = MagicMock()
        mock_resp.read.return_value = b"not json"
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("supervis.version_check.urlopen", return_value=mock_resp):
            result = _fetch_latest()
        assert result is None


class TestCheckSync:
    def test_update_available(self):
        with patch("supervis.version_check._fetch_latest", return_value="9.9.9"):
            current, latest = check_for_update_sync()
        assert latest == "9.9.9"

    def test_up_to_date(self):
        with patch("supervis.version_check._fetch_latest") as mock:
            with patch("supervis.version_check.__version__", "1.0.1"):
                mock.return_value = "1.0.1"
                current, latest = check_for_update_sync()
        assert latest is None

    def test_network_failure(self):
        with patch("supervis.version_check._fetch_latest", return_value=None):
            current, latest = check_for_update_sync()
        assert latest is None


class TestIsNewer:
    def test_only_a_strictly_higher_version_counts(self):
        assert _is_newer("2.0.1", "2.0.0")
        assert _is_newer("2.10.0", "2.9.9"), "compared as numbers, not as text"
        assert not _is_newer("2.0.0", "2.0.0")

    def test_an_older_release_is_not_an_update(self):
        """A dev build ahead of PyPI must not be told to downgrade."""
        assert not _is_newer("1.3.0", "2.0.0")

    def test_suffixes_do_not_break_the_comparison(self):
        assert _is_newer("2.1.0rc1", "2.0.0")
        assert not _is_newer("2.0.0.dev1", "2.0.0.dev1")


class TestCheckAsync:
    @pytest.mark.asyncio
    async def test_reports_a_newer_release(self):
        with (
            patch("supervis.version_check._fetch_latest", return_value="9.9.9"),
            patch("supervis.version_check.__version__", "2.0.0"),
        ):
            assert await check_for_update() == "9.9.9"

    @pytest.mark.asyncio
    async def test_quiet_when_current_or_offline(self):
        with patch("supervis.version_check.__version__", "2.0.0"):
            with patch("supervis.version_check._fetch_latest", return_value="2.0.0"):
                assert await check_for_update() is None
            with patch("supervis.version_check._fetch_latest", return_value=None):
                assert await check_for_update() is None

    @pytest.mark.asyncio
    async def test_a_failure_never_reaches_the_caller(self):
        with patch("supervis.version_check._fetch_latest", side_effect=RuntimeError("boom")):
            assert await check_for_update() is None


def test_the_upgrade_hint_names_both_installers():
    assert "uv tool upgrade supervis" in UPGRADE_HINT
    assert "pipx upgrade supervis" in UPGRADE_HINT
