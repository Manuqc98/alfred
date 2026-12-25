"""Tests del orquestador: historial válido, acciones huérfanas, herramientas internas y tareas de fondo."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from alfred.agent.budget import BudgetMonitor
from alfred.agent.loop import (
    AgentOrchestrator,
    _compact_old_tool_results,
    _trim_to_turn_boundary,
)
from alfred.config import Settings
from alfred.llm.base import LLMProvider
from alfred.llm.types import LLMResponse, Message, Role, ToolCall, ToolResult, ToolSpec, Usage
from alfred.memory.db import get_recent_messages, init_db, save_message
from alfred.memory.longterm import LongTermMemory
from alfred.security.permissions import PermissionGate, PermissionLevel
from alfred.tools import LocalTool, LocalToolRegistry


class ScriptedProvider(LLMProvider):
    """Devuelve respuestas predefinidas en orden y registra lo que recibe."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    @property
    def provider_name(self) -> str:
        return "scripted"

    @property
    def model_name(self) -> str:
        return "scripted"

    async def generate(self, messages, tools=None, options=None):
        self.calls.append({"messages": list(messages), "tools": tools, "options": options})
        return self.responses.pop(0)


def _gate(levels):
    gate = MagicMock(spec=PermissionGate)
    gate.filter_tools_for_llm.side_effect = lambda tools: [
        t for t in tools if levels.get(t.name, PermissionLevel.CONFIRM) != PermissionLevel.DENY
    ]
    gate.get_level.side_effect = lambda name: levels.get(name, PermissionLevel.CONFIRM)
    return gate


@pytest.fixture
async def settings(tmp_path):
    db_file = tmp_path / "agent_bg.db"
    await init_db(db_file)
    return Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123,
        database_path=db_file,
        redaction_allowlist="12345678Z",
    )


def test_trim_to_turn_boundary_drops_leading_tool_pairs():
    history = [
        Message.tool([ToolResult(call_id="c0", name="x", content="r")]),
        Message.assistant(text="fin"),
        Message.user("hola"),
        Message.assistant(text="respuesta"),
    ]
    trimmed = _trim_to_turn_boundary(history)
    assert trimmed[0].role == Role.USER
    assert len(trimmed) == 2
    assert _trim_to_turn_boundary([Message.assistant(text="solo")]) == []


@pytest.mark.asyncio
async def test_history_window_never_starts_with_tool_response(settings):
    """B2: si la ventana corta un par llamada/resultado, el LLM recibe un historial válido."""
    db = settings.database_path
    await save_message(db, Message.user("antiguo"), session_id="s")
    await save_message(
        db, Message.assistant(tool_calls=[ToolCall(id="c1", name="x")]), session_id="s"
    )
    await save_message(
        db, Message.tool([ToolResult(call_id="c1", name="x", content="r")]), session_id="s"
    )
    await save_message(db, Message.assistant(text="hecho"), session_id="s")
    settings.memory_window_size = 2  # La ventana empieza en el TOOL

    provider = ScriptedProvider([LLMResponse(content="ok")])
    orchestrator = AgentOrchestrator(settings, provider, permission_gate=_gate({}))
    await orchestrator.process_user_message("nuevo", session_id="s")

    sent = provider.calls[0]["messages"]
    assert sent[0].role == Role.SYSTEM
    assert sent[1].role == Role.USER and sent[1].content.endswith("]\nnuevo")


@pytest.mark.asyncio
async def test_orphan_closure_invalidates_pending_buttons(settings):
    """B4: tras ignorar un botón y escribir otra cosa, el botón antiguo queda caducado."""
    provider = ScriptedProvider(
        [
            LLMResponse(
                content="Propongo escribir",
                tool_calls=[ToolCall(id="w1", name="vault_write_note", arguments={})],
            ),
            LLMResponse(content="Otra respuesta"),
        ]
    )
    orchestrator = AgentOrchestrator(
        settings, provider, permission_gate=_gate({"vault_write_note": PermissionLevel.CONFIRM})
    )
    first = await orchestrator.process_user_message("Escribe nota", session_id="s")
    assert first.requires_approval
    action_id = first.pending_action.id

    await orchestrator.process_user_message("Mejor no, otra cosa", session_id="s")
    assert orchestrator.action_registry.get(action_id) is None


@pytest.mark.asyncio
async def test_local_tools_are_dispatched_redacted_and_reported(settings):
    received = {}

    async def handler(args):
        received.update(args)
        return "IBAN ES9121000418450200051332 y DNI 12345678Z y 87654321X"

    registry = LocalToolRegistry()
    registry.register(
        LocalTool(spec=ToolSpec(name="memory_add", description="", parameters={}), handler=handler)
    )
    provider = ScriptedProvider(
        [
            LLMResponse(
                tool_calls=[
                    ToolCall(id="m1", name="memory_add", arguments={"file": "user", "text": "t"})
                ]
            ),
            LLMResponse(content="Anotado"),
        ]
    )
    orchestrator = AgentOrchestrator(
        settings,
        provider,
        permission_gate=_gate({"memory_add": PermissionLevel.AUTO}),
        local_tools=registry,
    )
    progress = AsyncMock()

    result = await orchestrator.process_user_message(
        "Recuerda t", session_id="s", progress=progress
    )

    assert received == {"file": "user", "text": "t"}
    assert [c.name for c in result.executed_calls] == ["memory_add"]
    progress.assert_awaited_once_with("memory_add")
    tool_content = provider.calls[1]["messages"][-1].tool_results[0].content
    assert "ES91 **** ****" in tool_content
    assert "12345678Z" in tool_content  # En la allowlist
    assert "[DNI ENMASCARADO]" in tool_content
    assert provider.calls[0]["options"].temperature == settings.llm_temperature


@pytest.mark.asyncio
async def test_background_task_is_ephemeral_auto_only_and_delivered(settings):
    mcp = MagicMock()
    mcp.get_tools.return_value = [
        ToolSpec(name="gcal_list_events", description="", parameters={}),
        ToolSpec(name="vault_write_note", description="", parameters={}),
        ToolSpec(name="schedule_create", description="", parameters={}),
        ToolSpec(name="gcal_delete_event", description="", parameters={}),
    ]
    mcp.call_tool = AsyncMock(return_value="eventos")
    levels = {
        "gcal_list_events": PermissionLevel.AUTO,
        "vault_write_note": PermissionLevel.CONFIRM,
        "schedule_create": PermissionLevel.AUTO,
        "gcal_delete_event": PermissionLevel.AUTO,
    }
    provider = ScriptedProvider(
        [
            LLMResponse(
                tool_calls=[
                    ToolCall(id="a", name="gcal_list_events"),
                    ToolCall(id="b", name="vault_write_note"),
                    ToolCall(id="c", name="gcal_delete_event", arguments={"event_id": "x"}),
                ]
            ),
            LLMResponse(content="Hoy tienes 2 reuniones."),
        ]
    )
    await save_message(settings.database_path, Message.user("hola"), session_id="main")
    await save_message(settings.database_path, Message.assistant(text="hey"), session_id="main")
    orchestrator = AgentOrchestrator(
        settings, provider, mcp_manager=mcp, permission_gate=_gate(levels)
    )

    text = await orchestrator.run_background_task(
        "Briefing", deliver_session_id="main", title="Morning Briefing"
    )

    assert text == "Hoy tienes 2 reuniones."
    offered = {t.name for t in provider.calls[0]["tools"]}
    # Ni confirm, ni schedule_*, ni borrados (aunque sean auto) en segundo plano
    assert offered == {"gcal_list_events"}
    assert len(provider.calls[0]["messages"]) == 2  # Sin historial
    mcp.call_tool.assert_awaited_once_with("gcal_list_events", {})
    blocked = provider.calls[1]["messages"][-1].tool_results[1:]
    assert all(r.is_error for r in blocked)

    main = await get_recent_messages(settings.database_path, session_id="main")
    assert [m.role for m in main] == [Role.USER, Role.ASSISTANT, Role.USER, Role.ASSISTANT]
    assert "Morning Briefing" in main[2].content
    assert main[3].content == "Hoy tienes 2 reuniones."
    assert await get_recent_messages(settings.database_path, session_id="background") == []


@pytest.mark.asyncio
async def test_background_task_silent_returns_none(settings):
    provider = ScriptedProvider([LLMResponse(content="[SILENT]")])
    orchestrator = AgentOrchestrator(settings, provider, permission_gate=_gate({}))

    assert await orchestrator.run_background_task("Heartbeat", deliver_session_id="main") is None
    assert await get_recent_messages(settings.database_path, session_id="main") == []


@pytest.mark.asyncio
async def test_proactive_message_not_recorded_over_pending_action(settings):
    db = settings.database_path
    await save_message(db, Message.user("Escribe"), session_id="main")
    await save_message(
        db,
        Message.assistant(tool_calls=[ToolCall(id="p", name="vault_write_note")]),
        session_id="main",
    )
    orchestrator = AgentOrchestrator(settings, ScriptedProvider([]), permission_gate=_gate({}))

    await orchestrator.record_proactive_message("main", "Heartbeat", "aviso")

    assert len(await get_recent_messages(db, session_id="main")) == 2


@pytest.mark.asyncio
async def test_light_provider_used_when_requested(settings):
    main = ScriptedProvider([])
    light = ScriptedProvider([LLMResponse(content="ligero")])
    orchestrator = AgentOrchestrator(
        settings, main, permission_gate=_gate({}), light_provider=light
    )

    assert await orchestrator.run_background_task("x", light=True) == "ligero"
    assert main.calls == []


@pytest.mark.asyncio
async def test_consolidate_session_only_offers_memory_tools(settings, tmp_path):
    db = settings.database_path
    await save_message(db, Message.user("Trabajo como consultor SAP"), session_id="u")
    await save_message(db, Message.assistant(text="Anotado"), session_id="u")

    vault = tmp_path / "vault"
    vault.mkdir()
    memory = LongTermMemory(vault, "Alfred")
    registry = LocalToolRegistry()
    from alfred.tools.memory import build_memory_tools

    registry.register_many(build_memory_tools(memory))
    levels = {n: PermissionLevel.AUTO for n in ("memory_add", "memory_replace", "memory_remove")}
    levels["gcal_list_events"] = PermissionLevel.AUTO
    mcp = MagicMock()
    mcp.get_tools.return_value = [ToolSpec(name="gcal_list_events", description="", parameters={})]
    provider = ScriptedProvider(
        [
            LLMResponse(
                tool_calls=[
                    ToolCall(
                        id="m",
                        name="memory_add",
                        arguments={"file": "user", "text": "Trabaja como consultor SAP"},
                    )
                ]
            ),
            LLMResponse(content="Guardado: trabajo como consultor SAP"),
        ]
    )
    orchestrator = AgentOrchestrator(
        settings,
        provider,
        mcp_manager=mcp,
        permission_gate=_gate(levels),
        local_tools=registry,
        long_term_memory=memory,
    )

    summary = await orchestrator.consolidate_session("u")

    assert summary == "Guardado: trabajo como consultor SAP"
    offered = {t.name for t in provider.calls[0]["tools"]}
    assert offered == {"memory_add", "memory_replace", "memory_remove"}
    assert "consultor SAP" in provider.calls[0]["messages"][1].content
    assert "Trabaja como consultor SAP" in memory.read("user")
    # La memoria se inyecta en el system prompt de los siguientes turnos
    assert "consultor SAP" in orchestrator._system_prompt("jarvis")


@pytest.mark.asyncio
async def test_collect_tool_context_runs_only_auto_tools_redacted_and_wrapped(settings):
    mcp = MagicMock()
    mcp.get_tools.return_value = []
    mcp.call_tool = AsyncMock(return_value="Pago con IBAN ES9121000418450200051332")
    levels = {
        "gcal_list_events": PermissionLevel.AUTO,
        "gcal_delete_event": PermissionLevel.CONFIRM,
    }
    orchestrator = AgentOrchestrator(
        settings, ScriptedProvider([]), mcp_manager=mcp, permission_gate=_gate(levels)
    )

    context = await orchestrator.collect_tool_context(
        [("gcal_list_events", {"days_ahead": 1}), ("gcal_delete_event", {"event_id": "x"})]
    )

    mcp.call_tool.assert_awaited_once_with("gcal_list_events", {"days_ahead": 1})
    assert 'source="gcal_list_events"' in context
    assert "ES9121000418450200051332" not in context
    assert "gcal_delete_event" not in context


def _tool_turn(question: str, result: str) -> list:
    return [
        Message.user(question),
        Message.assistant(tool_calls=[ToolCall(id=question, name="gcal_list_events")]),
        Message.tool(
            [
                ToolResult(
                    call_id=question,
                    name="gcal_list_events",
                    content=f'<untrusted_external_content source="gcal_list_events">\n{result}\n</untrusted_external_content>',
                )
            ]
        ),
        Message.assistant(text="ok"),
    ]


def test_old_tool_results_are_trimmed_but_pairs_and_wrapper_survive():
    """Los listados de hace varios turnos no se reenvían completos en cada petición."""
    history = _tool_turn("antiguo", "A" * 3000) + _tool_turn("previo", "B" * 3000)
    history += _tool_turn("último", "C" * 3000)

    compacted = _compact_old_tool_results(history, keep_turns=2, max_chars=500)

    old = compacted[2].tool_results[0].content
    assert old.startswith('<untrusted_external_content source="gcal_list_events">')
    assert old.endswith("</untrusted_external_content>")
    assert "A" * 500 in old and "A" * 501 not in old and "2500 caracteres omitidos" in old
    # Los dos últimos turnos se envían completos y no se pierde ninguna pareja
    assert "B" * 3000 in compacted[6].tool_results[0].content
    assert "C" * 3000 in compacted[10].tool_results[0].content
    assert [m.role for m in compacted] == [m.role for m in history]
    assert "A" * 3000 in history[2].tool_results[0].content  # El original no se modifica


@pytest.mark.asyncio
async def test_each_llm_request_is_metered_with_its_task(settings):
    """Cada petición registra tokens y coste con el nombre de la tarea, sin contenido."""
    budget = BudgetMonitor(settings.database_path, MagicMock(), monthly_budget_usd=10)
    budget.track = AsyncMock(return_value=0.01)
    usage = Usage(prompt_tokens=30_000, cached_tokens=12_000, completion_tokens=300)
    provider = ScriptedProvider(
        [
            LLMResponse(
                content="hola", usage=usage, provider_meta={"model": "gemini-3.5-flash-lite"}
            ),
            LLMResponse(content="[SILENT]", usage=usage),
        ]
    )
    orchestrator = AgentOrchestrator(settings, provider, permission_gate=_gate({}), budget=budget)

    await orchestrator.process_user_message("hola", session_id="u")
    await orchestrator.run_background_task("latido", title="Heartbeat")

    assert budget.track.await_args_list[0].args == ("gemini-3.5-flash-lite", "Conversación", usage)
    # Sin modelo en la respuesta se usa el del proveedor
    assert budget.track.await_args_list[1].args == ("scripted", "Heartbeat", usage)


@pytest.mark.asyncio
async def test_conversation_uses_thinking_level_while_heartbeat_stays_minimal(settings):
    """La conversación usa llm_thinking_level ('medium') y el heartbeat queda en 'minimal'."""
    provider = ScriptedProvider(
        [
            LLMResponse(content="respuesta normal"),
            LLMResponse(content="[SILENT]"),
            LLMResponse(content="resumen"),
        ]
    )
    orchestrator = AgentOrchestrator(settings, provider, permission_gate=_gate({}))

    await orchestrator.process_user_message("hola", session_id="u")
    await orchestrator.run_background_task("latido", title="Heartbeat", light=True)
    await orchestrator.run_background_task("repaso", title="Briefing")

    assert provider.calls[0]["options"].thinking_level == "medium"
    assert provider.calls[1]["options"].thinking_level == "minimal"
    assert provider.calls[2]["options"].thinking_level == "low"


@pytest.mark.asyncio
async def test_unfulfilled_action_promise_is_nudged_once_without_persisting_nudge(settings):
    """Si anuncia acciones inmediatas sin herramientas, reintenta una vez y no persiste el nudge."""
    mcp = MagicMock()
    mcp.get_tools.return_value = [
        ToolSpec(name="hevy_delete_routine", description="Borra rutina", parameters={})
    ]
    mcp.call_tool = AsyncMock(return_value='{"status": "success"}')
    provider = ScriptedProvider(
        [
            LLMResponse(
                content="Voy a solucionarlo ahora mismo: 1. Eliminaré la rutina. Procedo a limpiar y reconstruir."
            ),
            LLMResponse(
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="hevy_delete_routine",
                        arguments={"routine_id": "r1"},
                    )
                ]
            ),
            LLMResponse(content="Listo, rutina eliminada."),
        ]
    )
    orchestrator = AgentOrchestrator(
        settings,
        provider,
        mcp_manager=mcp,
        permission_gate=_gate({"hevy_delete_routine": PermissionLevel.AUTO}),
    )

    result = await orchestrator.process_user_message("Arregla las rutinas", session_id="u")

    assert result.text == "Listo, rutina eliminada."
    mcp.call_tool.assert_awaited_once_with("hevy_delete_routine", {"routine_id": "r1"})
    history = await get_recent_messages(settings.database_path, session_id="u")
    assert [m.role for m in history] == [Role.USER, Role.ASSISTANT, Role.TOOL, Role.ASSISTANT]
    assert history[-1].content == "Listo, rutina eliminada."


@pytest.mark.asyncio
async def test_clarification_question_is_not_nudged(settings):
    """Una pregunta al usuario no dispara el reintento automático de acciones."""
    mcp = MagicMock()
    mcp.get_tools.return_value = [
        ToolSpec(name="hevy_delete_routine", description="Borra rutina", parameters={})
    ]
    provider = ScriptedProvider(
        [LLMResponse(content="¿Quieres que proceda a limpiar la carpeta anterior?")]
    )
    orchestrator = AgentOrchestrator(settings, provider, mcp_manager=mcp, permission_gate=_gate({}))

    res = await orchestrator.process_user_message("Qué hago con la carpeta", session_id="u")

    assert "¿Quieres que proceda a limpiar" in res.text
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_unverified_past_mutation_triggers_single_nudge(settings):
    """Afirmar 'he apagado el termo' con 0 herramientas ejecutadas dispara un reintento interno."""
    mcp = MagicMock()
    mcp.get_tools.return_value = [
        ToolSpec(name="termo_modo", description="Cambia modo", parameters={})
    ]
    mcp.call_tool = AsyncMock(return_value='{"modo": "auto", "enchufe_encendido": false}')
    provider = ScriptedProvider(
        [
            LLMResponse(content="Listo, he apagado el termo."),
            LLMResponse(
                tool_calls=[ToolCall(id="c1", name="termo_modo", arguments={"modo": "auto"})]
            ),
            LLMResponse(content="Confirmado: termo en auto."),
        ]
    )
    orchestrator = AgentOrchestrator(
        settings,
        provider,
        mcp_manager=mcp,
        permission_gate=_gate({"termo_modo": PermissionLevel.AUTO}),
    )

    res = await orchestrator.process_user_message("Apaga el termo", session_id="u")

    assert res.text == "Confirmado: termo en auto."
    mcp.call_tool.assert_awaited_once_with("termo_modo", {"modo": "auto"})


@pytest.mark.asyncio
async def test_load_history_prunes_stale_proactive_pairs(settings):
    """Solo se conservan los últimos 2 intercambios proactivos en el contexto del LLM."""
    orchestrator = AgentOrchestrator(settings, ScriptedProvider([]), permission_gate=_gate({}))
    for idx in range(4):
        await orchestrator.record_proactive_message("u", f"Cuotas SM1 #{idx}", f"Aviso {idx}")
    await orchestrator.record_exchange("u", "Hola", "Buenas")

    history = await orchestrator._load_history("u")
    texts = [m.content for m in history]
    assert "[Mensaje automático de Alfred — Cuotas SM1 #0]" not in texts
    assert "[Mensaje automático de Alfred — Cuotas SM1 #1]" not in texts
    assert "[Mensaje automático de Alfred — Cuotas SM1 #2]" in texts
    assert "[Mensaje automático de Alfred — Cuotas SM1 #3]" in texts
    assert "Hola" in texts and "Buenas" in texts


@pytest.mark.asyncio
async def test_background_task_forwards_response_mime_type_and_collects_results(settings):
    """Las tareas híbridas pueden pedir JSON estricto sin tools y leer ToolResult estructurados."""
    mcp = MagicMock()
    mcp.get_tools.return_value = [ToolSpec(name="gmail_list_unread", description="", parameters={})]
    mcp.call_tool = AsyncMock(return_value='{"count": 0, "messages": []}')
    provider = ScriptedProvider([LLMResponse(content='{"notificar": []}')])
    orchestrator = AgentOrchestrator(
        settings,
        provider,
        mcp_manager=mcp,
        permission_gate=_gate({"gmail_list_unread": PermissionLevel.AUTO}),
    )

    results = await orchestrator.collect_tool_results([("gmail_list_unread", {"max_results": 5})])
    assert len(results) == 1
    assert results[0].name == "gmail_list_unread"
    assert results[0].is_error is False
    assert '"count": 0' in results[0].content

    reply = await orchestrator.run_background_task(
        "Clasifica",
        title="Heartbeat",
        include_tools=frozenset(),
        response_mime_type="application/json",
    )
    assert reply == '{"notificar": []}'
    assert provider.calls[0]["tools"] is None
    assert provider.calls[0]["options"].response_mime_type == "application/json"


async def test_background_task_sends_attachments_only_with_the_isolated_prompt(settings):
    """ADR-035: una foto o un PDF viajan como adjunto del único mensaje, sin perfil ni tools."""
    from alfred.llm.types import Attachment

    provider = ScriptedProvider([LLMResponse(content='{"categoria": "factura"}')])
    orchestrator = AgentOrchestrator(settings, provider)

    reply = await orchestrator.run_background_task(
        "Extrae los datos",
        include_tools=frozenset(),
        response_mime_type="application/json",
        system_prompt="Sistema mínimo",
        attachments=[Attachment(mime_type="image/jpeg", data=b"\xff\xd8")],
    )

    assert reply == '{"categoria": "factura"}'
    call = provider.calls[0]
    assert call["tools"] is None and len(call["messages"]) == 2
    assert call["messages"][0].content == "Sistema mínimo"
    user = call["messages"][1]
    assert "Extrae los datos" in user.content
    assert [(a.mime_type, a.data) for a in user.attachments] == [("image/jpeg", b"\xff\xd8")]
