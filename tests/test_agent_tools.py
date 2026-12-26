"""Tests de integración para el orquestador con ejecución de herramientas y Permission Gate."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import SecretStr

from alfred.agent.loop import AgentOrchestrator
from alfred.config import Settings
from alfred.llm.base import LLMProvider
from alfred.llm.types import LLMResponse, ToolCall, ToolSpec
from alfred.mcp.client import MCPManager
from alfred.memory.db import init_db
from alfred.security.approval import ActionRegistry
from alfred.security.permissions import PermissionGate, PermissionLevel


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
        ToolSpec(name="hevy_delete_account", description="Borrar cuenta", parameters={})
    ]
    mcp_mock.call_tool = AsyncMock()

    provider = ToolMockProvider(
        tool_to_call="hevy_delete_account",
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
    from alfred.agent.loop import _truncate_output

    short_text = "Salida pequeña"
    assert _truncate_output(short_text, max_chars=100) == short_text

    long_text = "A" * 5000
    truncated = _truncate_output(long_text, max_chars=4000)
    assert len(truncated) < 5000
    assert "Truncado: 1000 caracteres omitidos" in truncated


@pytest.mark.asyncio
async def test_orphan_tool_calls_cleanup_on_new_message(tmp_path):
    """Ponytail Must-Fix: Si el usuario ignora una confirmación y envía otro mensaje, los tool_calls huérfanos se cancelan automáticamente en la BD."""
    from alfred.llm.types import Message, Role
    from alfred.memory.db import get_recent_messages, save_message

    db_file = tmp_path / "orphan_test.db"
    await init_db(db_file)

    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123,
        database_path=db_file,
    )
    gate = MagicMock(spec=PermissionGate)
    gate.filter_tools_for_llm.side_effect = lambda tools: tools
    gate.get_level.return_value = PermissionLevel.CONFIRM

    provider = MagicMock(spec=LLMProvider)
    provider.provider_name = "mock"
    provider.model_name = "mock"
    provider.generate = AsyncMock(
        return_value=LLMResponse(content="Nueva respuesta tras ignorar confirmación.")
    )

    orchestrator = AgentOrchestrator(
        settings=settings,
        provider=provider,
        permission_gate=gate,
        db_path=db_file,
    )

    # Simular turno 1: usuario envía mensaje y el LLM propone una llamada a herramienta que queda pendiente
    msg1 = Message.user("Escribe nota")
    await save_message(db_file, msg1, session_id="user_1")
    asst_msg = Message.assistant(
        text="Propongo escribir",
        tool_calls=[
            ToolCall(id="call_orphan_1", name="vault_write_note", arguments={"path": "test.md"})
        ],
    )
    await save_message(db_file, asst_msg, session_id="user_1")

    # Turno 2: El usuario no aprueba ni rechaza; manda un mensaje nuevo
    result = await orchestrator.process_user_message(
        "Cambio de tema, dime qué hora es", session_id="user_1"
    )

    assert result.text == "Nueva respuesta tras ignorar confirmación."

    # Verificar que en la base de datos se insertó el mensaje TOOL intermedio cerrando call_orphan_1
    history = await get_recent_messages(db_file, limit=10, session_id="user_1")
    roles = [m.role for m in history]
    assert Role.TOOL in roles

    tool_msg = next(m for m in history if m.role == Role.TOOL)
    assert tool_msg.tool_results is not None
    assert tool_msg.tool_results[0].call_id == "call_orphan_1"
    assert tool_msg.tool_results[0].is_error is True
    assert "cancelada o ignorada" in tool_msg.tool_results[0].content


@pytest.mark.asyncio
async def test_execute_approved_action_preserves_tone(tmp_path):
    """Ponytail Should-Fix: execute_approved_action preserva el tono activo configurado en action.tone."""
    db_file = tmp_path / "tone_approval_test.db"
    await init_db(db_file)

    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123,
        database_path=db_file,
    )
    gate = MagicMock(spec=PermissionGate)
    gate.get_level.return_value = PermissionLevel.CONFIRM

    mcp_mock = AsyncMock(spec=MCPManager)
    mcp_mock.call_tool = AsyncMock(return_value="OK")

    provider = MagicMock(spec=LLMProvider)
    provider.provider_name = "mock"
    provider.model_name = "mock"
    provider.generate = AsyncMock(
        return_value=LLMResponse(content="Acción completada concisamente.")
    )

    orchestrator = AgentOrchestrator(
        settings=settings,
        provider=provider,
        mcp_manager=mcp_mock,
        permission_gate=gate,
        db_path=db_file,
    )

    action = orchestrator.action_registry.register(
        tool_call=ToolCall(id="c_tone", name="vault_write_note", arguments={"path": "a.md"}),
        permission=PermissionLevel.CONFIRM,
        session_id="user_1",
        tone="ejecutivo",
    )

    await orchestrator.execute_approved_action(action)

    # Verificar que el LLM recibió el system prompt con tono 'ejecutivo'
    call_args = provider.generate.call_args[1]
    messages_sent = call_args["messages"]
    system_msg = messages_sent[0]
    assert "ejecutivo" in system_msg.content.lower()


@pytest.mark.asyncio
async def test_execute_approved_action_continues_multistep_loop(tmp_path):
    """Verifica que tras aprobar una acción, el orquestador continúe el bucle y ejecute llamadas subsiguientes."""
    db_file = tmp_path / "multistep_test.db"
    await init_db(db_file)
    settings = Settings(
        telegram_bot_token=SecretStr("mock_token"),
        telegram_allowed_user_id=123,
        database_path=db_file,
    )
    gate = MagicMock(spec=PermissionGate)
    gate.filter_tools_for_llm.return_value = [
        ToolSpec(name="vault_read_note", description="", parameters={})
    ]
    gate.get_level.side_effect = lambda name: (
        PermissionLevel.AUTO if name == "vault_read_note" else PermissionLevel.CONFIRM
    )

    mcp_mock = AsyncMock(spec=MCPManager)
    mcp_mock.get_tools.return_value = [
        ToolSpec(name="vault_read_note", description="", parameters={})
    ]
    mcp_mock.call_tool = AsyncMock(side_effect=["Nota eliminada", "Contenido leído"])

    provider = MagicMock(spec=LLMProvider)
    provider.provider_name = "mock"
    provider.model_name = "mock"

    # Turno 1: LLM propone vault_read_note tras la acción aprobada
    # Turno 2: LLM finaliza con texto
    provider.generate = AsyncMock(
        side_effect=[
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCall(
                        id="c_step2", name="vault_read_note", arguments={"path": "01_Projects/x.md"}
                    )
                ],
            ),
            LLMResponse(content="Acción aprobada y nota leída con éxito."),
        ]
    )

    orchestrator = AgentOrchestrator(
        settings=settings,
        provider=provider,
        mcp_manager=mcp_mock,
        permission_gate=gate,
        db_path=db_file,
    )

    action = orchestrator.action_registry.register(
        tool_call=ToolCall(id="c_step1", name="obsidian_delete_file", arguments={"path": "old.md"}),
        permission=PermissionLevel.CONFIRM,
        session_id="user_multistep",
    )

    final_text = await orchestrator.execute_approved_action(action)
    assert "Acción aprobada y nota leída con éxito" in final_text
    assert mcp_mock.call_tool.call_count == 2
    assert provider.generate.call_count == 2


@pytest.mark.asyncio
async def test_execute_approved_termo_modo_skips_llm_on_success_and_falls_back_on_error(tmp_path):
    """Tras aprobar termo_modo exitoso, responde en código sin llamar al LLM; si falla, usa LLM."""
    db_file = tmp_path / "agent_termo_direct.db"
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
        ToolSpec(name="termo_modo", description="Cambia modo", parameters={})
    ]
    mcp_mock.call_tool = AsyncMock(
        side_effect=[
            '{"modo": "auto", "hasta": null, "enchufe_encendido": false}',
            '{"error": "El modo off exige indicar hasta"}',
        ]
    )

    provider = MagicMock(spec=LLMProvider)
    provider.provider_name = "mock"
    provider.model_name = "mock"
    provider.generate = AsyncMock(return_value=LLMResponse(content="Hace falta fecha 'hasta'."))

    orchestrator = AgentOrchestrator(
        settings=settings,
        provider=provider,
        mcp_manager=mcp_mock,
        permission_gate=gate,
        db_path=db_file,
    )

    # Caso 1: éxito → respuesta determinista sin invocar al LLM
    action_ok = orchestrator.action_registry.register(
        tool_call=ToolCall(id="c_ok", name="termo_modo", arguments={"modo": "auto"}),
        permission=PermissionLevel.CONFIRM,
        session_id="u_termo",
    )
    reply_ok = await orchestrator.execute_approved_action(action_ok)
    assert "Termo en modo **auto** (enchufe apagado)" in reply_ok
    assert provider.generate.call_count == 0

    # Caso 2: error HTTP 400 en JSON → delega al LLM para corregir o explicar
    action_err = orchestrator.action_registry.register(
        tool_call=ToolCall(id="c_err", name="termo_modo", arguments={"modo": "off"}),
        permission=PermissionLevel.CONFIRM,
        session_id="u_termo",
    )
    reply_err = await orchestrator.execute_approved_action(action_err)
    assert reply_err == "Hace falta fecha 'hasta'."
    assert provider.generate.call_count == 1


@pytest.mark.asyncio
async def test_session_lock_serializes_background_record_exchange_during_active_turn(tmp_path):
    """Un /pensar o aviso concurrente espera a que acabe el turno activo sin corromper Gemini."""
    import asyncio

    from alfred.llm.types import Role
    from alfred.memory.db import get_recent_messages

    db_file = tmp_path / "race.db"
    await init_db(db_file)
    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123,
        database_path=db_file,
    )
    gate = MagicMock(spec=PermissionGate)
    gate.filter_tools_for_llm.side_effect = lambda tools: tools
    gate.get_level.return_value = PermissionLevel.AUTO

    mcp_mock = MagicMock()
    mcp_mock.get_tools.return_value = [
        ToolSpec(name="termo_estado", description="Estado", parameters={})
    ]
    mcp_mock.call_tool = AsyncMock(return_value='{"modo": "auto"}')

    in_first_llm = asyncio.Event()
    release_first_llm = asyncio.Event()
    call_idx = 0

    async def slow_generate(**_kwargs):
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            in_first_llm.set()
            await release_first_llm.wait()
            return LLMResponse(tool_calls=[ToolCall(id="t1", name="termo_estado", arguments={})])
        return LLMResponse(content="El termo está en auto.")

    provider = MagicMock(spec=LLMProvider)
    provider.provider_name = "mock"
    provider.model_name = "mock"
    provider.generate = AsyncMock(side_effect=slow_generate)

    orchestrator = AgentOrchestrator(
        settings=settings,
        provider=provider,
        mcp_manager=mcp_mock,
        permission_gate=gate,
        db_path=db_file,
    )

    chat_task = asyncio.create_task(
        orchestrator.process_user_message("¿Cómo está el termo?", session_id="u1")
    )
    await in_first_llm.wait()
    # Mientras el chat espera a Gemini, /pensar intenta grabar su resultado
    bg_task = asyncio.create_task(
        orchestrator.record_exchange("u1", "🧠 Piensa a fondo: análisis", "Resultado profundo")
    )
    await asyncio.sleep(0.02)
    release_first_llm.set()

    await asyncio.gather(chat_task, bg_task)

    history = await get_recent_messages(db_file, limit=20, session_id="u1")
    roles = [m.role for m in history]
    # Alternancia estricta sin dos ASSISTANT seguidos y sin perder el resultado de /pensar
    assert roles == [
        Role.USER,
        Role.ASSISTANT,
        Role.TOOL,
        Role.ASSISTANT,
        Role.USER,
        Role.ASSISTANT,
    ]
    assert history[-1].content == "Resultado profundo"


@pytest.mark.asyncio
async def test_orchestrator_marks_mcp_tool_error_as_is_error_preserving_payload(tmp_path):
    """MCPToolError deja ToolResult.is_error=True y conserva el texto real del servidor MCP."""
    from alfred.mcp.client import MCPToolError

    db_file = tmp_path / "mcp_err.db"
    await init_db(db_file)
    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123,
        database_path=db_file,
    )
    mcp_mock = MagicMock()
    mcp_mock.call_tool = AsyncMock(
        side_effect=MCPToolError("termo_estado", '{"error": "demonio caído"}')
    )
    provider = MagicMock(spec=LLMProvider)
    provider.provider_name = "mock"
    provider.model_name = "mock"
    orchestrator = AgentOrchestrator(
        settings=settings, provider=provider, mcp_manager=mcp_mock, db_path=db_file
    )

    res = await orchestrator._execute_call(ToolCall(id="c1", name="termo_estado", arguments={}))
    assert res.is_error is True
    assert "demonio caído" in res.content


@pytest.mark.asyncio
async def test_collect_tool_results_runs_auto_calls_concurrently_preserving_order(tmp_path):
    """collect_tool_results ejecuta herramientas AUTO en paralelo y conserva el orden de entrada."""
    import asyncio

    db_file = tmp_path / "parallel_prefetch.db"
    await init_db(db_file)
    settings = Settings(
        telegram_bot_token=SecretStr("mock_token"),
        telegram_allowed_user_id=123,
        database_path=db_file,
    )
    gate = MagicMock(spec=PermissionGate)
    gate.get_level.side_effect = lambda name: (
        PermissionLevel.AUTO if name.startswith("read_") else PermissionLevel.CONFIRM
    )

    active = 0
    max_active = 0

    async def fake_call(name: str, _args: dict) -> str:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.03 if name == "read_slow" else 0.01)
        active -= 1
        return f"ok:{name}"

    mcp_mock = MagicMock()
    mcp_mock.call_tool = AsyncMock(side_effect=fake_call)
    provider = MagicMock(spec=LLMProvider)
    provider.provider_name = "mock"
    provider.model_name = "mock"
    orchestrator = AgentOrchestrator(
        settings=settings,
        provider=provider,
        mcp_manager=mcp_mock,
        permission_gate=gate,
        db_path=db_file,
    )

    results = await orchestrator.collect_tool_results(
        [("read_slow", {}), ("write_blocked", {}), ("read_fast", {})]
    )

    assert [r.name for r in results] == ["read_slow", "read_fast"]
    assert "ok:read_slow" in results[0].content
    assert "ok:read_fast" in results[1].content
    assert max_active == 2


class _SequenceProvider(LLMProvider):
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)

    @property
    def provider_name(self) -> str:
        return "mock-seq"

    @property
    def model_name(self) -> str:
        return "mock-seq"

    async def generate(self, messages, tools=None, options=None):
        return self._responses.pop(0)


@pytest.mark.asyncio
async def test_run_tool_loop_executes_independent_auto_calls_in_parallel_preserving_order(tmp_path):
    """Las llamadas AUTO independientes de un mismo turno se ejecutan en paralelo conservando el orden."""
    import asyncio

    db_file = tmp_path / "test_parallel_loop.db"
    await init_db(db_file)
    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123,
        database_path=db_file,
    )
    gate = MagicMock(spec=PermissionGate)
    gate.filter_tools_for_llm.side_effect = lambda specs: specs
    gate.get_level.side_effect = lambda name: (
        PermissionLevel.DENY
        if name == "blocked_tool"
        else PermissionLevel.CONFIRM
        if name == "confirm_tool"
        else PermissionLevel.AUTO
    )

    active = 0
    max_active = 0

    async def fake_call(name: str, _args: dict) -> str:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.05 if name == "read_a" else 0.02)
        active -= 1
        return f"res:{name}"

    mcp_mock = MagicMock()
    mcp_mock.call_tool = AsyncMock(side_effect=fake_call)
    mcp_mock.get_tools.return_value = [
        ToolSpec(name=n, description=n, parameters={})
        for n in ("read_a", "read_b", "read_c", "blocked_tool", "confirm_tool")
    ]
    mcp_mock.ensure_http_servers = AsyncMock()

    provider = _SequenceProvider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(id="1", name="read_a", arguments={}),
                    ToolCall(id="2", name="blocked_tool", arguments={}),
                    ToolCall(id="3", name="read_b", arguments={}),
                    ToolCall(id="4", name="read_c", arguments={}),
                ],
            ),
            LLMResponse(content="Todo consultado."),
        ]
    )
    orchestrator = AgentOrchestrator(
        settings=settings,
        provider=provider,
        mcp_manager=mcp_mock,
        permission_gate=gate,
        db_path=db_file,
    )

    res = await orchestrator.process_user_message("Consulta todo", session_id="par1")
    assert res.text == "Todo consultado."
    assert max_active == 3
    assert [r.call_id for r in res.tool_results] == ["1", "2", "3", "4"]
    assert "res:read_a" in res.tool_results[0].content
    assert res.tool_results[1].is_error is True
    assert "res:read_b" in res.tool_results[2].content
    assert "res:read_c" in res.tool_results[3].content

    # Si hay una confirmación después de varias AUTO, primero concluye el lote previo y luego pausa
    active = 0
    max_active = 0
    provider2 = _SequenceProvider(
        [
            LLMResponse(
                content="Necesito confirmación",
                tool_calls=[
                    ToolCall(id="a", name="read_a", arguments={}),
                    ToolCall(id="b", name="read_b", arguments={}),
                    ToolCall(id="c", name="confirm_tool", arguments={}),
                    ToolCall(id="d", name="read_c", arguments={}),
                ],
            )
        ]
    )
    orchestrator2 = AgentOrchestrator(
        settings=settings,
        provider=provider2,
        mcp_manager=mcp_mock,
        permission_gate=gate,
        db_path=db_file,
    )
    paused = await orchestrator2.process_user_message("Haz esto", session_id="par2")
    assert paused.pending_action is not None
    assert paused.pending_action.tool_call.id == "c"
    assert [r.call_id for r in paused.pending_action.completed_results] == ["a", "b"]
    assert [c.id for c in paused.pending_action.remaining_calls] == ["d"]
    assert max_active == 2


@pytest.mark.asyncio
async def test_run_tool_loop_serializes_memory_tools_to_avoid_file_races(tmp_path):
    """Las herramientas de SERIAL_AUTO_TOOLS (memory_*, vault_append) no se ejecutan a la vez."""
    import asyncio

    from alfred.tools.registry import LocalTool, LocalToolRegistry

    db_file = tmp_path / "test_serial_mem.db"
    await init_db(db_file)
    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123,
        database_path=db_file,
    )
    gate = MagicMock(spec=PermissionGate)
    gate.filter_tools_for_llm.side_effect = lambda specs: specs
    gate.get_level.return_value = PermissionLevel.AUTO

    active = 0
    max_active = 0

    async def fake_mem(_args: dict) -> str:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.02)
        active -= 1
        return "OK"

    local_tools = LocalToolRegistry()
    local_tools.register(
        LocalTool(
            spec=ToolSpec(name="memory_add", description="add", parameters={}),
            handler=fake_mem,
        )
    )
    provider = _SequenceProvider(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(id="m1", name="memory_add", arguments={"file": "memory", "text": "a"}),
                    ToolCall(id="m2", name="memory_add", arguments={"file": "memory", "text": "b"}),
                ],
            ),
            LLMResponse(content="Guardado."),
        ]
    )
    orchestrator = AgentOrchestrator(
        settings=settings,
        provider=provider,
        local_tools=local_tools,
        permission_gate=gate,
        db_path=db_file,
    )
    res = await orchestrator.process_user_message("Guarda dos datos", session_id="ser1")
    assert res.text == "Guardado."
    assert max_active == 1
