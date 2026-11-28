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

    # obsidian_batch_get_file_contents lee TODAS las rutas, no solo la primera
    manager._execute_session_tool = AsyncMock(side_effect=["nota 1", "nota 2"])  # type: ignore[method-assign]
    res_batch = await manager._handle_obsidian_fallback(
        "obsidian_batch_get_file_contents", {"filepaths": ["A.md", "B.md"]}
    )
    assert res_batch is not None and "# A.md\nnota 1" in res_batch and "# B.md\nnota 2" in res_batch

    # obsidian_complex_search con dict JsonLogic no intenta pasar un dict a vault_search
    assert (
        await manager._handle_obsidian_fallback(
            "obsidian_complex_search", {"query": {"glob": ["*.md"]}}
        )
        is None
    )


@pytest.mark.asyncio
async def test_mcp_propagates_is_error_and_enforces_call_timeout():
    """CallToolResult.isError=True lanza MCPToolError y una herramienta colgada expira."""
    import asyncio
    from types import SimpleNamespace

    from alfred.mcp.client import MCPToolError

    settings = Settings(telegram_bot_token="fake:token", telegram_allowed_user_id=123)
    manager = MCPManager(
        settings=settings,
        config_path=Path("tests/fixtures/nonexistent.yaml"),
        call_timeout_seconds=0.05,
    )

    err_session = MagicMock()
    err_session.call_tool = AsyncMock(
        return_value=SimpleNamespace(
            content=[SimpleNamespace(text='{"error": "off requiere hasta"}')],
            isError=True,
        )
    )
    manager._sessions = {"wiz-termo-pvpc": err_session}
    manager._tool_to_server = {"termo_modo": "wiz-termo-pvpc"}

    with pytest.raises(MCPToolError) as exc_info:
        await manager.call_tool("termo_modo", {"modo": "off"})
    assert exc_info.value.tool_name == "termo_modo"
    assert "off requiere hasta" in exc_info.value.content

    # Herramienta colgada → TimeoutError
    async def hung(**_kwargs):
        await asyncio.sleep(5)

    err_session.call_tool = AsyncMock(side_effect=hung)
    with pytest.raises(TimeoutError):
        await manager.call_tool("termo_modo", {"modo": "auto"})


@pytest.mark.asyncio
async def test_obsidian_fallback_only_triggers_on_obsidian_errors_and_deny_blocks():
    """El texto normal con 'Connection refused' no dispara el fallback; los errores de Obsidian sí."""
    from types import SimpleNamespace

    from alfred.mcp.client import OBSIDIAN_SERVER
    from alfred.security.permissions import PermissionGate, PermissionLevel

    settings = Settings(telegram_bot_token="fake:token", telegram_allowed_user_id=123)
    gate = MagicMock(spec=PermissionGate)
    gate.get_level.side_effect = lambda name: (
        PermissionLevel.DENY if name == "obsidian_delete_file" else PermissionLevel.AUTO
    )
    manager = MCPManager(
        settings=settings,
        config_path=Path("tests/fixtures/nonexistent.yaml"),
        permission_gate=gate,
    )

    # 1) DENY en capa de transporte (defensa en profundidad)
    with pytest.raises(PermissionError):
        await manager.call_tool("obsidian_delete_file", {"filepath": "x.md"})

    # 2) Nota normal leída de mcp-obsidian que menciona "Connection refused" NO dispara fallback
    obs_session = MagicMock()
    obs_session.call_tool = AsyncMock(
        return_value=SimpleNamespace(
            content=[
                SimpleNamespace(text="Apuntes de redes: si sale Connection refused revisa ufw.")
            ],
            isError=False,
        )
    )
    sc_session = MagicMock()
    sc_session.call_tool = AsyncMock(
        return_value=SimpleNamespace(
            content=[SimpleNamespace(text="leído desde disco")],
            isError=False,
        )
    )
    manager._sessions = {OBSIDIAN_SERVER: obs_session, "segundo-cerebro": sc_session}
    manager._tool_to_server = {
        "obsidian_get_file_contents": OBSIDIAN_SERVER,
        "vault_read_note": "segundo-cerebro",
    }

    note = await manager.call_tool("obsidian_get_file_contents", {"filepath": "Redes.md"})
    assert "Apuntes de redes" in note
    sc_session.call_tool.assert_not_awaited()

    # 3) Si mcp-obsidian devuelve isError=True con Connection refused → sí dispara fallback a disco
    obs_session.call_tool = AsyncMock(
        return_value=SimpleNamespace(
            content=[SimpleNamespace(text="Error: Connection refused on 127.0.0.1:27124")],
            isError=True,
        )
    )
    fallback_note = await manager.call_tool("obsidian_get_file_contents", {"filepath": "Redes.md"})
    assert fallback_note == "leído desde disco"
    sc_session.call_tool.assert_awaited_once()


@pytest.mark.asyncio
async def test_mcp_has_tool_and_call_json_uniform_errors():
    """has_tool y call_json unifican el descubrimiento y el manejo de errores JSON en MCPManager."""
    from types import SimpleNamespace

    from alfred.llm.types import ToolSpec
    from alfred.mcp.client import MCPToolError

    settings = Settings(telegram_bot_token="fake:token", telegram_allowed_user_id=123)
    manager = MCPManager(settings=settings, config_path=Path("tests/fixtures/nonexistent.yaml"))
    session = MagicMock()
    manager._sessions = {"srv": session}
    manager._tools = {"termo_estado": ToolSpec(name="termo_estado", description="", parameters={})}
    manager._tool_to_server = {"termo_estado": "srv"}

    assert manager.has_tool("termo_estado") is True
    assert manager.has_tool("inexistente") is False

    # 1) Dict JSON válido → se devuelve tal cual
    session.call_tool = AsyncMock(
        return_value=SimpleNamespace(
            content=[SimpleNamespace(text='{"modo": "auto"}')], isError=False
        )
    )
    assert await manager.call_json("termo_estado") == {"modo": "auto"}

    # 2) Campo "error" no vacío → MCPToolError con el detalle
    session.call_tool = AsyncMock(
        return_value=SimpleNamespace(
            content=[SimpleNamespace(text='{"error": "demonio caído"}')], isError=False
        )
    )
    with pytest.raises(MCPToolError, match="demonio caído"):
        await manager.call_json("termo_estado")

    # 3) status=ERROR / failed → MCPToolError con el mensaje
    session.call_tool = AsyncMock(
        return_value=SimpleNamespace(
            content=[SimpleNamespace(text='{"status": "ERROR", "message": "token caducado"}')],
            isError=False,
        )
    )
    with pytest.raises(MCPToolError, match="token caducado"):
        await manager.call_json("termo_estado")

    # 4) Texto no JSON o JSON no objeto (lista) → MCPToolError
    for bad in ("Error de red plano", "[1, 2, 3]", ""):
        session.call_tool = AsyncMock(
            return_value=SimpleNamespace(content=[SimpleNamespace(text=bad)], isError=False)
        )
        with pytest.raises(MCPToolError):
            await manager.call_json("termo_estado")


def test_mcp_env_map_exposes_wiz_termo_api_url_from_settings(monkeypatch):
    """WIZ_TERMO_API_URL configurada en Settings llega al subproceso aunque no esté en os.environ."""
    monkeypatch.delenv("WIZ_TERMO_API_URL", raising=False)
    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123,
        wiz_termo_api_url="http://127.0.0.1:8765",
    )
    manager = MCPManager(settings=settings, config_path=Path("tests/fixtures/nonexistent.yaml"))

    assert manager._env_map()["WIZ_TERMO_API_URL"] == "http://127.0.0.1:8765"
