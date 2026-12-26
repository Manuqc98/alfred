"""Configuración común de los tests."""

import pytest

from alfred.config import Settings
from alfred.memory import db as memory_db


@pytest.fixture(autouse=True)
def _ignore_local_env_file(monkeypatch):
    """Los tests no leen el .env local: solo ven los valores por defecto y los que se les pasan."""
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    # Evitar fsync físicos en BD temporales de tests (mantiene WAL real y ahorra >30s de I/O)
    monkeypatch.setattr(memory_db, "_TEST_SYNCHRONOUS_OFF", True)
