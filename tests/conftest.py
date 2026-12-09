"""Shared fixtures."""

import pytest


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path_factory, monkeypatch):
    """Keep saved sessions, audit logs and the log file out of the real home directory."""
    monkeypatch.setenv("SUPERVIS_DATA_DIR", str(tmp_path_factory.mktemp("supervis-data")))


@pytest.fixture(autouse=True)
def _off_peak(monkeypatch):
    """Price everything at the off-peak rate, so cost assertions do not depend on the clock."""
    monkeypatch.setattr("supervis.pricing.is_peak", lambda when=None: False)
