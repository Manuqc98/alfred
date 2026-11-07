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
from alfred.agent.loop import AUTO_DELETE_TOOLS, AgentOrchestrator
from alfred.config import Settings
from alfred.llm.antigravity import AgyResult, AntigravityError
from alfred.llm.types import Message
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
    orch.run_background_task = AsyncMock(return_value="• 3 entrenos esta semana")
    return orch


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
    gather = orchestrator.run_background_task.await_args_list[0]
    assert gather.kwargs["include_tools"] == DEEP_GATHER_TOOLS
    assert gather.kwargs["title"] == GATHER_TASK
    assert "¿Subo el volumen?" in gather.args[0] and "Vas bien" in gather.args[0]

    prompt = client.ask.await_args.args[0]
    for expected in (
        "¿Subo el volumen?",
        "• 3 entrenos esta semana",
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
    orchestrator.run_background_task.side_effect = [None, "Respuesta de la API"]

    result = await DeepThinker(orchestrator, client).think("¿Qué hago?", "1")

    assert (result.text, result.source, result.model) == (
        "Respuesta de la API",
        "api",
        "gemini-3.5-flash-lite",
    )
    fallback = orchestrator.run_background_task.await_args_list[1]
    assert fallback.kwargs["include_tools"] == frozenset()
    assert fallback.kwargs["title"] == FALLBACK_TASK
    assert "no ha hecho falta consultar nada más" in fallback.args[0]


def test_gather_tools_are_read_only_auto_tools():
    """El dossier solo puede leer: nada de borrados, escrituras ni sincronizaciones."""
    gate = PermissionGate(config_path=Path("config/permissions.yaml"))
    assert all(gate.get_level(name) == PermissionLevel.AUTO for name in DEEP_GATHER_TOOLS)
    assert not DEEP_GATHER_TOOLS & AUTO_DELETE_TOOLS
    writes = ("create", "update", "delete", "sync", "append", "write", "memory_", "schedule_")
    assert not [n for n in DEEP_GATHER_TOOLS if any(w in n for w in writes)]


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
