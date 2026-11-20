"""Tests para el gestor de clientes MCP."""

import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from alfred.config import Settings
from alfred.mcp.client import MCPManager, _expand_env_vars


def test_expand_env_vars():
    """Verifica la expansión de variables ${VAR} y $VAR."""
    env_source = {
        "API_KEY": "secret_123",
        "PORT": "8080",
    }

    raw = "http://localhost:${PORT}/v1?key=${API_KEY}&other=$API_KEY"
    expanded = _expand_env_vars(raw, env_source)

    assert expanded == "http://localhost:8080/v1?key=secret_123&other=secret_123"

    # Fallback to os.environ
    os.environ["TEST_SYSTEM_VAR"] = "system_val"
    assert _expand_env_vars("${TEST_SYSTEM_VAR}/app", {}) == "system_val/app"


@pytest.mark.asyncio
async def test_vault_search_goes_straight_to_segundo_cerebro():
    """Las alternativas (OR, comas) y los resultados parciales los resuelve el servidor.

    Una sola llamada: su orden de relevancia y su límite de tamaño llegan intactos al modelo.
    """
    settings = Settings(telegram_bot_token="fake:token", telegram_allowed_user_id=123)
    manager = MCPManager(settings=settings, config_path=Path("tests/fixtures/nonexistent.yaml"))
    manager._sessions = {"segundo-cerebro": MagicMock()}
    manager._tool_to_server = {"vault_search": "segundo-cerebro"}
    reply = json.dumps({"count": 2, "results": [{"path": "A.md"}, {"path": "B.md"}]})
    manager._execute_session_tool = AsyncMock(return_value=reply)  # type: ignore[method-assign]

    arguments = {"query": "contrato OR proyecto"}
    assert await manager.call_tool("vault_search", arguments) == reply
    manager._execute_session_tool.assert_awaited_once_with(
        "segundo-cerebro", "vault_search", arguments
    )

    # La búsqueda de mcp-obsidian con Obsidian cerrado cae a la misma herramienta
    manager._execute_session_tool.reset_mock()
    assert (
        await manager._handle_obsidian_fallback("obsidian_simple_search", {"query": "x"}) == reply
    )
    manager._execute_session_tool.assert_awaited_once_with(
        "segundo-cerebro", "vault_search", {"query": "x"}
    )


@pytest.mark.asyncio
async def test_handle_obsidian_fallback():
    """Verifica la redirección a herramientas directas de disco cuando falla mcp-obsidian."""
    settings = Settings(telegram_bot_token="fake:token", telegram_allowed_user_id=123)
    manager = MCPManager(settings=settings, config_path=Path("tests/fixtures/nonexistent.yaml"))
    manager._sessions = {"segundo-cerebro": MagicMock()}

    manager._execute_session_tool = AsyncMock(return_value="content on disk")  # type: ignore[method-assign]

    # obsidian_list_files_in_vault -> vault_status_and_index
    res = await manager._handle_obsidian_fallback("obsidian_list_files_in_vault", {})
    assert res == "content on disk"
    manager._execute_session_tool.assert_called_with(
        "segundo-cerebro", "vault_status_and_index", {}
    )

    # obsidian_get_file_contents -> vault_read_note
    res_note = await manager._handle_obsidian_fallback(
        "obsidian_get_file_contents", {"filepath": "Notas/Test.md"}
    )
    assert res_note == "content on disk"
    manager._execute_session_tool.assert_called_with(
        "segundo-cerebro", "vault_read_note", {"relative_path": "Notas/Test.md"}
    )
