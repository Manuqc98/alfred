"""Catálogo del LLM sin herramientas ocultas (H8a) y reconexión de servidores MCP HTTP (H8c)."""

import json
from unittest.mock import AsyncMock, MagicMock

from alfred.agent.loop import LLM_HIDDEN_TOOLS, AgentOrchestrator
from alfred.config import Settings
from alfred.llm.base import LLMProvider
from alfred.llm.types import LLMResponse, ToolCall, ToolSpec
from alfred.mcp.client import MCPManager, MCPToolError
from alfred.memory.db import get_recent_messages, init_db
from alfred.security.permissions import PermissionGate, PermissionLevel


class _OneCallProvider(LLMProvider):
    def __init__(self, tool: str) -> None:
        self.tool = tool
        self.offered: list = []

    @property
    def provider_name(self) -> str:
        return "mock"

    @property
    def model_name(self) -> str:
        return "mock-model"

    async def generate(self, messages, tools=None, options=None):
        self.offered.append([t.name for t in tools or []])
        if any(m.tool_results for m in messages):
            return LLMResponse(content="Listo.")
        return LLMResponse(content="", tool_calls=[ToolCall(id="c1", name=self.tool, arguments={})])


def _settings(tmp_path) -> Settings:
    return Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=1,
        database_path=tmp_path / "t.db",
    )


def _orchestrator(tmp_path, provider, mcp) -> AgentOrchestrator:
    gate = MagicMock(spec=PermissionGate)
    gate.filter_tools_for_llm.side_effect = lambda tools: tools
    gate.get_level.return_value = PermissionLevel.AUTO
    return AgentOrchestrator(
        settings=_settings(tmp_path),
        provider=provider,
        mcp_manager=mcp,
        permission_gate=gate,
        db_path=tmp_path / "t.db",
    )


def _mcp(names) -> MagicMock:
    mcp = MagicMock()
    mcp.get_tools.return_value = [ToolSpec(name=n, description="d", parameters={}) for n in names]
    mcp.call_tool = AsyncMock(return_value="ok")
    mcp.ensure_http_servers = AsyncMock()
    return mcp


async def test_hidden_tools_are_not_offered_and_are_rejected(tmp_path):
    await init_db(tmp_path / "t.db")
    provider = _OneCallProvider("hevy_exercise_catalog")
    mcp = _mcp(["vault_search", "hevy_exercise_catalog", "obsidian_get_file_contents"])
    orchestrator = _orchestrator(tmp_path, provider, mcp)

    result = await orchestrator.process_user_message("hola", session_id="s")

    assert provider.offered[0] == ["vault_search"]
    mcp.call_tool.assert_not_awaited()
    assert result.text == "Listo."
    history = await get_recent_messages(tmp_path / "t.db", limit=10, session_id="s")
    tool_msgs = [m for m in history if m.tool_results]
    # Invariante 7: la llamada rechazada tiene su resultado de error guardado
    assert tool_msgs and tool_msgs[0].tool_results[0].is_error
    assert "no está disponible" in tool_msgs[0].tool_results[0].content
    mcp.ensure_http_servers.assert_awaited_once()


async def test_hidden_tools_are_excluded_from_background_catalogs(tmp_path):
    orchestrator = _orchestrator(
        tmp_path, _OneCallProvider("x"), _mcp(["gmail_list_attachments", "gmail_search"])
    )
    names = {t.name for t in orchestrator._available_tools(only_auto=True)}
    assert names == {"gmail_search"}
    included = orchestrator._available_tools(include=frozenset({"gmail_list_attachments"}))
    assert included == []


async def test_code_prefetch_still_reaches_hidden_tools(tmp_path):
    mcp = _mcp(["gcal_status"])
    orchestrator = _orchestrator(tmp_path, _OneCallProvider("x"), mcp)
    results = await orchestrator.collect_tool_results([("gcal_status", {})])
    assert results and not results[0].is_error


def test_catalog_stats_counts_visible_and_hidden(tmp_path):
    orchestrator = _orchestrator(
        tmp_path, _OneCallProvider("x"), _mcp(["vault_search", "gcal_status", "hevy_sync_csv"])
    )
    visible, hidden, chars = orchestrator.catalog_stats()
    assert (visible, hidden) == (1, 2)
    assert chars > len("vault_search")


def test_hidden_list_keeps_folio_and_periodic_notes_visible():
    assert not any(name.startswith("ledger_") for name in LLM_HIDDEN_TOOLS)
    for name in (
        "hevy_sync",
        "obsidian_get_periodic_note",
        "obsidian_get_active_note",
        "obsidian_open_in_ui",
        "obsidian_patch_content",
    ):
        assert name not in LLM_HIDDEN_TOOLS


# ----------------------------------------------------------------------
# Reconexión MCP HTTP
# ----------------------------------------------------------------------


def _manager(tmp_path) -> MCPManager:
    config = tmp_path / "mcp.json"
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "folio": {"url": "http://127.0.0.1:8791/mcp"},
                    "local": {"command": "echo"},
                }
            }
        ),
        encoding="utf-8",
    )
    return MCPManager(settings=_settings(tmp_path), config_path=config)


async def test_http_transport_failure_reconnects_once_and_retries(tmp_path):
    manager = _manager(tmp_path)
    broken = MagicMock()
    broken.call_tool = AsyncMock(side_effect=ConnectionError("caído"))
    manager._sessions = {"folio": broken}
    manager._tool_to_server = {"ledger_balances": "folio"}

    healthy = MagicMock()
    healthy.call_tool = AsyncMock(
        return_value=MagicMock(content=[MagicMock(text='{"ok": true}')], isError=False)
    )

    async def fake_connect(name, conf):
        manager._sessions[name] = healthy
        manager._tool_to_server["ledger_balances"] = name
        return True

    manager._connect = fake_connect  # type: ignore[method-assign]
    assert await manager.call_tool("ledger_balances", {}) == '{"ok": true}'
    healthy.call_tool.assert_awaited_once()


async def test_tool_errors_do_not_trigger_reconnection(tmp_path):
    manager = _manager(tmp_path)
    session = MagicMock()
    session.call_tool = AsyncMock(
        return_value=MagicMock(content=[MagicMock(text="mal")], isError=True)
    )
    manager._sessions = {"folio": session}
    manager._tool_to_server = {"ledger_balances": "folio"}
    manager._connect = AsyncMock(return_value=True)  # type: ignore[method-assign]
    try:
        await manager.call_tool("ledger_balances", {})
    except MCPToolError:
        pass
    else:  # pragma: no cover
        raise AssertionError("se esperaba MCPToolError")
    manager._connect.assert_not_awaited()


async def test_reconnect_respects_cooldown_unless_forced(tmp_path):
    manager = _manager(tmp_path)
    manager._connect = AsyncMock(return_value=False)  # type: ignore[method-assign]

    await manager.ensure_http_servers()
    await manager.ensure_http_servers()
    assert manager._connect.await_count == 1  # Solo folio, y una vez en 5 minutos

    assert await manager.reconnect_server("folio", force=True) is False
    assert manager._connect.await_count == 2
    assert await manager.reconnect_server("desconocido", force=True) is False


async def test_reconnect_drops_old_session_and_tools(tmp_path):
    manager = _manager(tmp_path)
    manager._sessions = {"folio": MagicMock()}
    manager._tool_to_server = {"ledger_balances": "folio", "otra": "local"}
    manager._tools = {
        "ledger_balances": ToolSpec(name="ledger_balances", description="", parameters={}),
        "otra": ToolSpec(name="otra", description="", parameters={}),
    }
    manager._connect = AsyncMock(return_value=False)  # type: ignore[method-assign]
    assert await manager.reconnect_server("folio", force=True) is False
    assert "folio" not in manager._sessions
    assert set(manager._tools) == {"otra"}
    assert not manager.is_connected("folio")


async def test_permission_error_does_not_trigger_reconnection(tmp_path):
    manager = _manager(tmp_path)
    session = MagicMock()
    session.call_tool = AsyncMock(side_effect=PermissionError("denegada"))
    manager._sessions = {"folio": session}
    manager._tool_to_server = {"ledger_balances": "folio"}
    manager._connect = AsyncMock(return_value=True)  # type: ignore[method-assign]
    try:
        await manager.call_tool("ledger_balances", {})
    except PermissionError:
        pass
    else:  # pragma: no cover
        raise AssertionError("se esperaba PermissionError")
    manager._connect.assert_not_awaited()


async def test_second_transport_failure_in_cooldown_does_not_retry_dead_session(tmp_path):
    manager = _manager(tmp_path)
    first_broken = MagicMock()
    first_broken.call_tool = AsyncMock(side_effect=ConnectionError("corte 1"))
    manager._sessions = {"folio": first_broken}
    manager._tool_to_server = {"ledger_balances": "folio"}

    second_broken = MagicMock()
    second_broken.call_tool = AsyncMock(
        side_effect=[
            MagicMock(content=[MagicMock(text='{"ok": true}')], isError=False),
            ConnectionError("corte 2"),
            ConnectionError("reintento indebido sobre sesión muerta"),
        ]
    )

    async def fake_connect(name, conf):
        manager._sessions[name] = second_broken
        manager._tool_to_server["ledger_balances"] = name
        return True

    manager._connect = fake_connect  # type: ignore[method-assign]
    # Primer corte: reconecta y funciona
    assert await manager.call_tool("ledger_balances", {}) == '{"ok": true}'

    # Segundo corte dentro del cooldown de 5 min: no debe reintentar sobre la misma sesión muerta
    try:
        await manager.call_tool("ledger_balances", {})
    except ConnectionError:
        pass
    else:  # pragma: no cover
        raise AssertionError("se esperaba ConnectionError")
    assert second_broken.call_tool.await_count == 2
    assert not manager.is_connected("folio")
