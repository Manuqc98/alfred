"""Tests del modo «piensa a fondo» (/pensar): dossier, Antigravity, respaldo por API y comando."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from alfred.agent.deep_think import (
    DEEP_GATHER_TOOLS,
    FALLBACK_TASK,
    GATHER_TASK,
    DeepThinker,
    DeepThinkResult,
)
from alfred.agent.loop import AUTO_DELETE_TOOLS, AgentOrchestrator, ProcessResult
from alfred.config import Settings
from alfred.llm.antigravity import AgyResult, AntigravityError
from alfred.llm.types import Message, ToolResult
from alfred.memory.db import get_recent_messages, init_db, save_message
from alfred.security.permissions import PermissionGate, PermissionLevel


@pytest.fixture
async def orchestrator(tmp_path):
    db = tmp_path / "deep.db"
    await init_db(db)
    settings = Settings(telegram_bot_token="t", telegram_allowed_user_id=1, database_path=db)
    provider = MagicMock()
    provider.model_name = "gemini-3.5-flash-lite"
    memory = MagicMock()
    memory.read.side_effect = lambda name: {
        "user": "Entrena fuerza. IBAN ES9121000418450200051332",
        "memory": "Prefiere respuestas cortas.",
    }[name]
    orch = AgentOrchestrator(settings, provider, long_term_memory=memory)
    await save_message(db, Message.user("¿Cómo voy de entrenos?"), session_id="1")
    await save_message(db, Message.assistant(text="Vas bien, 3 sesiones."), session_id="1")
    orch.run_research = AsyncMock(return_value=_research("Informe semanal: 3 sesiones"))
    orch.run_background_task = AsyncMock(return_value="Respuesta de la API")
    return orch


def _research(*bodies, text="LISTO", error=False):
    results = [
        ToolResult(
            call_id=str(i),
            name="gmail_read_thread",
            content=f'<untrusted_external_content source="gmail_read_thread">\n{body}\n</untrusted_external_content>',
            is_error=error,
        )
        for i, body in enumerate(bodies)
    ]
    return ProcessResult(text=text, tool_results=results)


def _client(result=None, error=None):
    client = MagicMock()
    client.model = "gemini-4-argon-high"
    client.ask = AsyncMock(return_value=result, side_effect=error)
    return client


async def test_think_gathers_data_and_answers_with_antigravity(orchestrator):
    client = _client(AgyResult("Análisis profundo", "gemini-4-argon-high", 40.0))
    result = await DeepThinker(orchestrator, client).think("¿Subo el volumen?", "1")

    assert (result.text, result.source, result.model) == (
        "Análisis profundo",
        "antigravity",
        "gemini-4-argon-high",
    )
    gather = orchestrator.run_research.await_args
    assert gather.kwargs["include_tools"] == DEEP_GATHER_TOOLS
    assert gather.kwargs["title"] == GATHER_TASK
    assert gather.kwargs["temperature"] == 0.0
    assert "¿Subo el volumen?" in gather.args[0] and "Vas bien" in gather.args[0]

    prompt = client.ask.await_args.args[0]
    for expected in (
        "¿Subo el volumen?",
        'source="gmail_read_thread">\nInforme semanal: 3 sesiones',
        "Usuario: ¿Cómo voy",
        "[Ahora:",
    ):
        assert expected in prompt
    assert "Entrena fuerza" in prompt
    assert "ES9121000418450200051332" not in prompt  # Perfil enmascarado

    history = await get_recent_messages(orchestrator.db_path, session_id="1")
    assert history[-2].content == "🧠 Piensa a fondo: ¿Subo el volumen?"
    assert history[-1].content == "Análisis profundo"


@pytest.mark.parametrize("client", [None, _client(error=AntigravityError("caído"))])
async def test_think_falls_back_to_api(orchestrator, client):
    orchestrator.run_research = AsyncMock(
        side_effect=[
            _research(),
            ProcessResult(text="Respuesta de la API", model_name="gemini-3.5-flash-lite"),
        ]
    )

    result = await DeepThinker(orchestrator, client).think("¿Qué hago?", "1")

    assert (result.text, result.source, result.model) == (
        "Respuesta de la API",
        "api",
        "gemini-3.5-flash-lite",
    )
    assert orchestrator.run_research.await_count == 2
    fallback = orchestrator.run_research.await_args_list[1]
    assert fallback.kwargs["include_tools"] == frozenset()
    assert fallback.kwargs["title"] == FALLBACK_TASK
    assert fallback.kwargs["provider"] is orchestrator.provider
    assert fallback.kwargs["thinking_level"] == "high"
    assert "no ha hecho falta consultar nada más" in fallback.args[0]


async def test_think_fallback_uses_capable_provider_and_reports_actual_model(orchestrator):
    """ADR-025: el respaldo API usa su proveedor capaz (nunca Flash-Lite) y reporta el modelo real."""
    capable = MagicMock()
    capable.model_name = "gemini-3.8-flash"
    orchestrator.run_research = AsyncMock(
        side_effect=[
            _research("Estado del termo"),
            ProcessResult(text="Análisis sólido", model_name="gemini-4-argon"),
        ]
    )
    thinker = DeepThinker(orchestrator, client=None, fallback_provider=capable)
    assert thinker.model_label == "gemini-3.8-flash"

    result = await thinker.think("¿Por qué falló el termo?", "1")

    assert (result.text, result.source, result.model) == (
        "Análisis sólido",
        "api",
        "gemini-4-argon",
    )
    fallback = orchestrator.run_research.await_args_list[1]
    assert fallback.kwargs["provider"] is capable
    assert fallback.kwargs["thinking_level"] == "high"


async def test_dossier_keeps_tool_results_even_if_the_gatherer_says_nothing(orchestrator):
    """Regresión: Flash-Lite leyó el correo con el dossier y cerró con [SILENT]; se perdía todo."""
    orchestrator.run_research.return_value = _research(
        "Informe semanal completo", "Métricas: 1,65", text="[SILENT]"
    )
    client = _client(AgyResult("Top 5", "gemini-4-argon-high", 30.0))

    await DeepThinker(orchestrator, client).think("Top 5 prioridades", "1")

    prompt = client.ask.await_args.args[0]
    assert "Informe semanal completo" in prompt and "Métricas: 1,65" in prompt
    assert "no ha hecho falta consultar" not in prompt


@pytest.mark.parametrize(
    ("limit", "b_kept", "omitted"),
    [(1000, 0, True), (1300, 400, False)],  # Sin sitio: se omite; con sitio: entra recortado
)
async def test_dossier_skips_errors_and_respects_the_size_limit(
    orchestrator, monkeypatch, limit, b_kept, omitted
):
    monkeypatch.setattr("alfred.agent.deep_think.DOSSIER_CHARS", limit)
    research = _research("A" * 600, "B" * 600)
    research.tool_results.insert(
        0, ToolResult(call_id="e", name="gmail_search", content="Error de ejecución", is_error=True)
    )
    orchestrator.run_research.return_value = research
    client = _client(AgyResult("ok", "gemini-4-argon-high", 1.0))

    await DeepThinker(orchestrator, client).think("x", "1")

    prompt = client.ask.await_args.args[0]
    assert "A" * 600 in prompt and "B" * 600 not in prompt and "Error de ejecución" not in prompt
    assert ("B" * b_kept in prompt) if b_kept else ("BBBB" not in prompt)
    assert ("1 resultados más omitidos" in prompt) is omitted


async def test_mail_threads_are_read_in_full_by_alfred(orchestrator):
    """Alfred lee completos el hilo que abrió el modelo (cortado a 8.000) y el primero encontrado."""
    from alfred.agent.deep_think import THREAD_CHARS
    from alfred.llm.types import ToolCall

    search = ToolResult(
        call_id="s",
        name="gmail_search",
        content='<untrusted_external_content source="gmail_search">\n{"messages": ['
        '{"subject": "Informe semanal", "thread_id": "t1"}, {"thread_id": "t2"}, '
        '{"thread_id": "t3"}]}\n</untrusted_external_content>',
    )
    truncated = ToolResult(call_id="r", name="gmail_read_thread", content="HILO t2 CORTADO")
    orchestrator.run_research.return_value = ProcessResult(
        text="LISTO",
        tool_results=[search, truncated],
        executed_calls=[ToolCall(id="r", name="gmail_read_thread", arguments={"thread_id": "t2"})],
    )
    orchestrator.collect_tool_context = AsyncMock(
        side_effect=lambda calls, **_: f"HILO {calls[0][1]['thread_id']} COMPLETO"
    )
    client = _client(AgyResult("ok", "gemini-4-argon-high", 1.0))

    await DeepThinker(orchestrator, client).think("Top 5 con el dossier", "1")

    calls = orchestrator.collect_tool_context.await_args_list
    assert [c.args[0][0][1]["thread_id"] for c in calls] == ["t2", "t1"]  # Máximo dos
    assert all(c.args[0][0][1]["max_chars"] == THREAD_CHARS for c in calls)
    prompt = client.ask.await_args.args[0]
    assert "HILO t2 COMPLETO" in prompt and "CORTADO" not in prompt
    assert prompt.index("HILO t1 COMPLETO") < prompt.index("Informe semanal")  # Hilos primero


async def test_dossier_shrinks_to_fit_the_agy_argument_limit(orchestrator, monkeypatch):
    monkeypatch.setattr("alfred.agent.deep_think.MAX_PROMPT_BYTES", 30_000)
    orchestrator.run_research.return_value = _research("Z" * 50_000)
    client = _client(AgyResult("ok", "gemini-4-argon-high", 1.0))

    await DeepThinker(orchestrator, client).think("x", "1")

    prompt = client.ask.await_args.args[0]
    assert len(prompt.encode()) <= 30_000 and "Z" * 10_000 in prompt


def test_gather_prompt_asks_to_search_past_work_mail_and_web():
    from alfred.agent.prompt import DEEP_GATHER_PROMPT, DEEP_THINK_PROMPT

    for tool in ("conversation_search", "gmail_read_thread", "vault_read_note", "web_search"):
        assert tool in DEEP_GATHER_PROMPT
    assert "[SILENT]" not in DEEP_GATHER_PROMPT
    assert "búsqueda web de Google" in DEEP_THINK_PROMPT


def test_gather_tools_are_read_only_auto_tools():
    """El dossier solo puede leer: nada de borrados, escrituras ni sincronizaciones."""
    gate = PermissionGate(config_path=Path("config/permissions.yaml"))
    assert all(gate.get_level(name) == PermissionLevel.AUTO for name in DEEP_GATHER_TOOLS)
    assert not DEEP_GATHER_TOOLS & AUTO_DELETE_TOOLS
    writes = ("create", "update", "delete", "sync", "append", "write", "memory_", "schedule_")
    assert not [n for n in DEEP_GATHER_TOOLS if any(w in n for w in writes)]
    expected_extra = {
        "termo_estado",
        "termo_plan",
        "pvpc_precios",
        "health_summary",
        "tradeando_status",
        "tradeando_today",
    }
    assert expected_extra <= DEEP_GATHER_TOOLS


def _update_and_context(args, thinker):
    update = MagicMock()
    status = MagicMock()
    status.delete = AsyncMock()
    status.edit_text = AsyncMock()
    update.effective_message.reply_text = AsyncMock(return_value=status)
    update.effective_user.id = 1
    context = MagicMock()
    context.args = args
    context.bot_data = {
        "deep_thinker": thinker,
        "alfred_tone": "jarvis",
        "timezone": "Europe/Madrid",
    }
    context.application.create_task = MagicMock(side_effect=lambda coro, update=None: coro.close())
    return update, context, status


async def test_think_command_usage_busy_and_background_task():
    from alfred.gateway.handlers import think_command

    thinker = MagicMock(busy=False, model_label="gemini-4-argon-high")
    update, context, _ = _update_and_context([], thinker)
    await think_command(update, context)
    assert "Uso" in update.effective_message.reply_text.await_args.args[0]
    context.application.create_task.assert_not_called()

    update, context, _ = _update_and_context(["¿Subo", "el", "volumen?"], thinker)
    await think_command(update, context)
    assert "gemini-4-argon-high" in update.effective_message.reply_text.await_args.args[0]
    context.application.create_task.assert_called_once()

    thinker.busy = True
    update, context, _ = _update_and_context(["otra"], thinker)
    await think_command(update, context)
    assert "Ya estoy pensando" in update.effective_message.reply_text.await_args.args[0]


@pytest.mark.parametrize(
    ("result", "footer"),
    [
        (
            DeepThinkResult("Hecho", "antigravity", "gemini-4-argon-high", 42.0),
            "vía Antigravity · 42 s",
        ),
        (
            DeepThinkResult("Hecho", "api", "gemini-3.5-flash-lite", 3.0),
            "Antigravity no disponible",
        ),
    ],
)
async def test_deep_think_reply_labels_the_source(result, footer):
    from alfred.gateway.handlers import _deep_think_reply

    thinker = MagicMock()
    thinker.think = AsyncMock(return_value=result)
    update, context, status = _update_and_context(["x"], thinker)

    await _deep_think_reply(update, context, thinker, "x", status)

    status.delete.assert_awaited_once()
    sent = update.effective_message.reply_text.await_args.args[0]
    assert sent.startswith("Hecho") and footer in sent
