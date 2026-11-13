"""Configuración común de los tests."""

import pytest

from alfred.config import Settings


@pytest.fixture(autouse=True)
def _ignore_local_env_file(monkeypatch):
    """Los tests no leen el .env local: solo ven los valores por defecto y los que se les pasan."""
    monkeypatch.setitem(Settings.model_config, "env_file", None)
