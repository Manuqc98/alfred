"""Tests de integración para el orquestador con ejecución de herramientas y Permission Gate."""

from unittest.mock import AsyncMock, MagicMock
import pytest

from norberto.agent.loop import AgentOrchestrator
from norberto.config import Settings
from norberto.llm.base import LLMProvider
from norberto.llm.types import LLMResponse, Message, ToolCall, ToolSpec
from norberto.memory.db import init_db
from norberto.security.approval import ActionRegistry
from norberto.security.permissions import PermissionGate, PermissionLevel


class ToolMockProvider(LLMProvider):
    """Proveedor mock que propone una herramienta en el turno 1 y responde en el turno 2."""

    def __init__(self, tool_to_call: str, tool_args: dict) -> None:
        self.tool_to_call = tool_to_call
        self.tool_args = tool_args
        self.call_count = 0

    @property
    def provider_name(self) -> str:
        return "mock-tools"

    @property
    def model_name(self) -> str:
        return "mock-model"

    async def generate(self, messages, tools=None, options=None):
        self.call_count += 1
        # Si el último mensaje es de herramienta o ya se ejecutó:
        if any(m.tool_results for m in messages):
            return LLMResponse(content="Acción completada con éxito.")

        # Primer turno: proponer la llamada a la herramienta
        return LLMResponse(
            content="Voy a consultar la herramienta.",
            tool_calls=[ToolCall(id="c1", name=self.tool_to_call, arguments=self.tool_args)],
        )


@pytest.mark.asyncio
async def test_agent_auto_tool_execution(tmp_path):
    """Herramienta con nivel AUTO se ejecuta de forma autónoma y concluye el turno."""
    db_file = tmp_path / "agent_auto.db"
    await init_db(db_file)

    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123,
        database_path=db_file,
    )

    # Permission Gate que clasifica 'vault_search' como AUTO
    gate = MagicMock(spec=PermissionGate)
    gate.filter_tools_for_llm.side_effect = lambda tools: tools
    gate.get_level.return_value = PermissionLevel.AUTO

    # Mock de MCPManager
    mcp_mock = MagicMock()
    mcp_mock.get_tools.return_value = [
        ToolSpec(name="vault_search", description="Buscar", parameters={})
    ]
    mcp_mock.call_tool = AsyncMock(return_value="nota1.md, nota2.md")

    provider = ToolMockProvider(tool_to_call="vault_search", tool_args={"query": "test"})
    orchestrator = AgentOrchestrator(
        settings=settings,
        provider=provider,
        mcp_manager=mcp_mock,
        permission_gate=gate,
        db_path=db_file,
    )

    result = await orchestrator.process_user_message("Busca mis notas", session_id="user_1")

    assert not result.requires_approval
    assert result.text == "Acción completada con éxito."
    mcp_mock.call_tool.assert_called_once_with("vault_search", {"query": "test"})


@pytest.mark.asyncio
async def test_agent_confirm_tool_interception(tmp_path):
    """Herramienta con nivel CONFIRM se intercepta y requiere aprobación del usuario."""
    db_file = tmp_path / "agent_confirm.db"
    await init_db(db_file)

    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123,
        database_path=db_file,
    )

    gate = MagicMock(spec=PermissionGate)
    gate.filter_tools_for_llm.side_effect = lambda tools: tools
    gate.get_level.return_value = PermissionLevel.CONFIRM

    mcp_mock = MagicMock()
    mcp_mock.get_tools.return_value = [
        ToolSpec(name="vault_write_note", description="Escribir", parameters={})
    ]
    mcp_mock.call_tool = AsyncMock(return_value="Nota guardada.")

    action_registry = ActionRegistry()
    provider = ToolMockProvider(
        tool_to_call="vault_write_note",
        tool_args={"relative_path": "00_Inbox/test.md", "content": "Hola"},
    )

    orchestrator = AgentOrchestrator(
        settings=settings,
        provider=provider,
        mcp_manager=mcp_mock,
        permission_gate=gate,
        action_registry=action_registry,
        db_path=db_file,
    )

    result = await orchestrator.process_user_message("Crea una nota", session_id="user_1")

    # Debe requerir confirmación interactiva
    assert result.requires_approval
    assert result.pending_action is not None
    assert result.pending_action.tool_call.name == "vault_write_note"
    # La herramienta NO debe haberse ejecutado todavía
    mcp_mock.call_tool.assert_not_called()

    # Ahora simulamos que el usuario pulsa [Aprobar]
    action = result.pending_action
    final_text = await orchestrator.execute_approved_action(action)
    assert "Acción completada" in final_text or "ejecutada" in final_text
    mcp_mock.call_tool.assert_called_once_with(
        "vault_write_note",
        {"relative_path": "00_Inbox/test.md", "content": "Hola"},
    )


@pytest.mark.asyncio
async def test_agent_deny_tool_blocked(tmp_path):
    """S1: Si el LLM intenta invocar una herramienta DENY, se bloquea y no se ejecuta."""
    db_file = tmp_path / "agent_deny.db"
    await init_db(db_file)

    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123,
        database_path=db_file,
    )

    gate = MagicMock(spec=PermissionGate)
    gate.filter_tools_for_llm.side_effect = lambda tools: tools
    gate.get_level.return_value = PermissionLevel.DENY

    mcp_mock = MagicMock()
    mcp_mock.get_tools.return_value = [
        ToolSpec(name="broker_live_login", description="2FA", parameters={})
    ]
    mcp_mock.call_tool = AsyncMock()

    provider = ToolMockProvider(
        tool_to_call="broker_live_login",
        tool_args={"pin": "1234"},
    )

    orchestrator = AgentOrchestrator(
        settings=settings,
        provider=provider,
        mcp_manager=mcp_mock,
        permission_gate=gate,
        db_path=db_file,
    )

    result = await orchestrator.process_user_message("Inicia sesión en TR", session_id="user_1")

    # No debe haberse ejecutado la llamada en el servidor MCP
    mcp_mock.call_tool.assert_not_called()
    assert not result.requires_approval


@pytest.mark.asyncio
async def test_agent_multi_tool_auto_and_confirm(tmp_path):
    """B1: Múltiples llamadas donde la 1ª es AUTO y la 2ª es CONFIRM preserva ambos resultados."""
    db_file = tmp_path / "agent_multi.db"
    await init_db(db_file)

    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123,
        database_path=db_file,
    )

    gate = MagicMock(spec=PermissionGate)
    gate.filter_tools_for_llm.side_effect = lambda tools: tools

    def mock_get_level(name: str):
        if name == "vault_search":
            return PermissionLevel.AUTO
        elif name == "vault_write_note":
            return PermissionLevel.CONFIRM
        return PermissionLevel.AUTO

    gate.get_level.side_effect = mock_get_level

    mcp_mock = MagicMock()
    mcp_mock.get_tools.return_value = []
    mcp_mock.call_tool = AsyncMock(side_effect=["res_search", "res_write"])

    class MultiToolMockProvider(LLMProvider):
        @property
        def provider_name(self) -> str:
            return "mock"
        @property
        def model_name(self) -> str:
            return "mock"
        async def generate(self, messages, tools=None, options=None):
            # Si ya se procesaron los resultados de herramientas:
            if any(m.tool_results for m in messages):
                return LLMResponse(content="Ambas herramientas procesadas.")
            return LLMResponse(
                content="Llamando a dos herramientas a la vez.",
                tool_calls=[
                    ToolCall(id="c1", name="vault_search", arguments={"query": "test"}),
                    ToolCall(id="c2", name="vault_write_note", arguments={"content": "test"}),
                ],
            )

    orchestrator = AgentOrchestrator(
        settings=settings,
        provider=MultiToolMockProvider(),
        mcp_manager=mcp_mock,
        permission_gate=gate,
        db_path=db_file,
    )

    result = await orchestrator.process_user_message("Busca y guarda", session_id="user_1")

    # Debe pausar en la 2ª herramienta (CONFIRM)
    assert result.requires_approval
    assert result.pending_action.tool_call.name == "vault_write_note"
    # La 1ª herramienta (AUTO) ya debe haberse ejecutado y guardado en completed_results
    assert len(result.pending_action.completed_results) == 1
    assert result.pending_action.completed_results[0].call_id == "c1"
    mcp_mock.call_tool.assert_called_once_with("vault_search", {"query": "test"})

    # Ahora el usuario aprueba la 2ª herramienta
    final_text = await orchestrator.execute_approved_action(result.pending_action)
    assert final_text == "Ambas herramientas procesadas."
    assert mcp_mock.call_tool.call_count == 2


def test_truncate_tool_output():
    """B3: Las salidas superiores al límite se truncan con un aviso explicativo."""
    from norberto.agent.loop import _truncate_output
    short_text = "Salida pequeña"
    assert _truncate_output(short_text, max_chars=100) == short_text

    long_text = "A" * 5000
    truncated = _truncate_output(long_text, max_chars=4000)
    assert len(truncated) < 5000
    assert "Truncado: 1000 caracteres omitidos" in truncated


