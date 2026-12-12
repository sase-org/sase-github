"""Shared pytest isolation for the GitHub plugin."""

import pytest


@pytest.fixture(autouse=True)
def _isolate_sase_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Point every test at a throwaway SASE home instead of the real ~/.sase.

    The plugin reads and writes projects, workspace claims, and caches through
    sase, which resolves them all from ``SASE_HOME``. sase refuses to resolve
    the real state home while a test runs, so a test that drops this redirect
    fails instead of touching live state.
    """
    monkeypatch.setenv("SASE_HOME", str(tmp_path_factory.mktemp("sase-home")))
