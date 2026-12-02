"""Tests para descripciones de tarjetas de confirmación y respuestas deterministas."""

import json
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from alfred.gateway.handlers import dispatch_approval_request
from alfred.llm.types import ToolCall
from alfred.security.actions import describe_supervised_action, format_approved_result
from alfred.security.approval import PendingAction
from alfred.security.permissions import PermissionLevel

TZ = ZoneInfo("Europe/Madrid")


def test_describe_supervised_action_termo_modes_and_ducha():
    auto = describe_supervised_action(
        ToolCall(id="1", name="termo_modo", arguments={"modo": "auto"}), TZ
    )
    assert auto and "plan automático" in auto

    off_timed = describe_supervised_action(
        ToolCall(
            id="2",
            name="termo_modo",
            arguments={"modo": "off", "hasta": "2026-11-23T18:00:00+01:00"},
        ),
        TZ,
    )
    assert off_timed and "23/11 18:00" in off_timed and "TODAS las duchas" in off_timed

    off_indef = describe_supervised_action(
        ToolCall(id="3", name="termo_modo", arguments={"modo": "off"}), TZ
    )
    assert off_indef and "sin fecha de fin" in off_indef

    boost = describe_supervised_action(
        ToolCall(id="4", name="termo_modo", arguments={"modo": "boost", "minutos": 60}), TZ
    )
    assert boost and "60 min" in boost and "sin inicio diferido" in boost

    skip = describe_supervised_action(
        ToolCall(
            id="5",
            name="termo_ducha",
            arguments={"fecha": "2026-11-22", "hora": "21:00", "omitir": True},
        ),
        TZ,
    )
    assert skip and "Omite la ducha de las 21:00 del 22/11" in skip


def test_format_approved_result_builds_exact_reply_or_falls_back_on_error():
    call_auto = ToolCall(id="1", name="termo_modo", arguments={"modo": "auto"})
    wrapped = (
        '<untrusted_external_content source="termo_modo" user_authorized="true">\n'
        '{"modo": "auto", "hasta": null, "enchufe_encendido": false}\n'
        "</untrusted_external_content>"
    )
    reply = format_approved_result(call_auto, wrapped, is_error=False, tz=TZ)
    assert (
        reply
        == "✅ Termo en modo **auto** (enchufe apagado). Seguirá el plan automático de duchas."
    )

    call_boost = ToolCall(id="2", name="termo_modo", arguments={"modo": "boost", "minutos": 90})
    boost_json = json.dumps(
        {"modo": "boost", "hasta": "2026-11-22T14:00:00+01:00", "enchufe_encendido": True}
    )
    boost_reply = format_approved_result(call_boost, boost_json, is_error=False, tz=TZ)
    assert boost_reply and "22/11 14:00" in boost_reply and "enchufe encendido" in boost_reply

    call_ducha = ToolCall(
        id="3",
        name="termo_ducha",
        arguments={"fecha": "2026-11-22", "hora": "21:00", "omitir": False},
    )
    ducha_json = json.dumps({"fecha": "2026-11-22", "hora": "21:00", "omitida": False})
    ducha_reply = format_approved_result(call_ducha, ducha_json, is_error=False, tz=TZ)
    assert (
        ducha_reply
        and "21:00" in ducha_reply
        and "22/11" in ducha_reply
        and "recuperada" in ducha_reply
    )

    # Si hubo error en la herramienta o JSON de error HTTP 400 → None (delega al bucle LLM)
    err_json = json.dumps({"error": "El modo 'off' exige indicar 'hasta'"})
    assert format_approved_result(call_auto, err_json, is_error=False, tz=TZ) is None
    assert format_approved_result(call_auto, wrapped, is_error=True, tz=TZ) is None


@pytest.mark.asyncio
async def test_dispatch_approval_request_includes_human_effect_line():
    update = MagicMock()
    update.effective_message = MagicMock()
    update.effective_message.reply_text = AsyncMock()
    action = PendingAction(
        id="act_1",
        tool_call=ToolCall(id="c1", name="termo_modo", arguments={"modo": "auto"}),
        permission=PermissionLevel.CONFIRM,
        session_id="u1",
    )

    await dispatch_approval_request(update, action, tz=TZ)

    sent_html = update.effective_message.reply_text.await_args.args[0]
    assert "<b>Efecto:</b>" in sent_html
    assert "plan automático" in sent_html
    assert "<code>termo_modo</code>" in sent_html


@pytest.mark.parametrize(
    "text",
    [
        "A partir de ahora Alfred apagará el termo cada noche",
        "Cada viernes crear automáticamente las rutinas en Hevy",
        "Todos los días a las 8 revisar el correo y avisar al usuario",
        "Programar recordatorio automático en segundo plano",
        "Modificar el planificador sin preguntar al usuario",
    ],
)
def test_requires_memory_confirmation_catches_automation_rules(text):
    from alfred.security.actions import requires_memory_confirmation

    assert requires_memory_confirmation(
        ToolCall(id="1", name="memory_add", arguments={"file": "memory", "text": text})
    )
    assert requires_memory_confirmation(
        ToolCall(
            id="2",
            name="memory_replace",
            arguments={"file": "memory", "old_text": "x", "new_text": text},
        )
    )


@pytest.mark.parametrize(
    "text",
    [
        "Trabaja en remoto los viernes",
        "Entrena vóley todos los martes y jueves a las 20:00",
        "Prefiere respuestas breves y directas",
        "Vive en Madrid y se ducha sobre las 08:30",
        "Cada lunes juega al fútbol con amigos",
    ],
)
def test_requires_memory_confirmation_allows_normal_profile_facts(text):
    from alfred.security.actions import requires_memory_confirmation

    assert not requires_memory_confirmation(
        ToolCall(id="1", name="memory_add", arguments={"file": "user", "text": text})
    )


def test_memory_supervised_description_and_deterministic_reply():
    call = ToolCall(
        id="m1",
        name="memory_add",
        arguments={"file": "memory", "text": "Cada viernes crear automáticamente rutinas"},
    )
    desc = describe_supervised_action(call, TZ)
    assert desc and "MEMORY.md" in desc and "NO crea ni modifica automatismos" in desc

    wrapped_ok = (
        '<untrusted_external_content source="memory_add" user_authorized="true">\n'
        "OK: añadido a MEMORY.md.\n"
        "</untrusted_external_content>"
    )
    reply = format_approved_result(call, wrapped_ok, is_error=False, tz=TZ)
    assert reply and "MEMORY.md" in reply and "nota de contexto" in reply
    assert format_approved_result(call, "Error: límite superado", is_error=False, tz=TZ) is None


@pytest.mark.asyncio
async def test_orchestrator_escalates_automation_memory_and_snapshots_normal_edits(tmp_path):
    """Regresión ADR-025: automatismos en MEMORY.md exigen confirmación; hechos normales dan Undo."""
    from alfred.agent.loop import AgentOrchestrator
    from alfred.config import Settings
    from alfred.llm.types import LLMResponse
    from alfred.memory.db import init_db
    from alfred.memory.longterm import LongTermMemory
    from alfred.security.permissions import PermissionGate
    from alfred.tools.memory import build_memory_tools
    from alfred.tools.registry import LocalToolRegistry

    vault = tmp_path / "vault"
    vault.mkdir()
    ltm = LongTermMemory(vault, "02_Areas/Alfred")
    ltm.ensure_files()
    initial_user = ltm.read("user")
    initial_memory = ltm.read("memory")

    db = tmp_path / "mem.db"
    await init_db(db)
    settings = Settings(telegram_bot_token="t", telegram_allowed_user_id=1, database_path=db)
    local_tools = LocalToolRegistry()
    local_tools.register_many(build_memory_tools(ltm))

    # 1) Hecho normal → auto + memory_undo_id registrado con instantánea exacta previa
    provider = MagicMock()
    provider.model_name = "gemini-3.5-flash-lite"
    provider.generate = AsyncMock(
        side_effect=[
            LLMResponse(
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="memory_add",
                        arguments={"file": "user", "text": "Trabaja en remoto los viernes"},
                    )
                ]
            ),
            LLMResponse(content="Perfecto, lo tendré en cuenta."),
        ]
    )
    orch = AgentOrchestrator(
        settings,
        provider,
        permission_gate=PermissionGate(),
        local_tools=local_tools,
        long_term_memory=ltm,
    )
    res = await orch.process_user_message("Los viernes trabajo en remoto", session_id="u1")
    assert not res.requires_approval
    assert res.memory_undo_id is not None
    assert "Trabaja en remoto los viernes" in ltm.read("user")

    snap = orch.memory_undo_registry.pop(res.memory_undo_id)
    assert snap is not None and snap.files == {"user": initial_user}
    ltm.restore("user", snap.files["user"])
    assert ltm.read("user") == initial_user
    # Un solo uso
    assert orch.memory_undo_registry.pop(res.memory_undo_id) is None

    # 2) Regla tipo automatismo → escala a CONFIRM sin escribir todavía en MEMORY.md
    provider.generate = AsyncMock(
        return_value=LLMResponse(
            content="Anotaré esa regla en memoria.",
            tool_calls=[
                ToolCall(
                    id="c2",
                    name="memory_add",
                    arguments={
                        "file": "memory",
                        "text": "Cada noche apagar automáticamente el termo a las 22:00",
                    },
                )
            ],
        )
    )
    res2 = await orch.process_user_message("Apaga el termo todas las noches", session_id="u1")
    assert res2.requires_approval and res2.pending_action is not None
    assert res2.pending_action.permission == PermissionLevel.CONFIRM
    assert ltm.read("memory") == initial_memory

    # 3) Aprobarlo escribe en MEMORY.md y devuelve respuesta determinista sin re-invocar al LLM
    provider.generate.reset_mock()
    confirm_reply = await orch.execute_approved_action(res2.pending_action)
    provider.generate.assert_not_awaited()
    assert "MEMORY.md" in confirm_reply and "nota de contexto" in confirm_reply
    assert "apagar automáticamente el termo" in ltm.read("memory")

    # 4) En tarea de fondo (p. ej. /clear consolidate_session) también se rechaza sin escribir
    before_bg = ltm.read("memory")
    provider.generate = AsyncMock(
        side_effect=[
            LLMResponse(
                tool_calls=[
                    ToolCall(
                        id="c3",
                        name="memory_add",
                        arguments={
                            "file": "memory",
                            "text": "A partir de ahora Alfred revisará el termo cada día",
                        },
                    )
                ]
            ),
            LLMResponse(content="[SILENT]"),
        ]
    )
    await orch.run_background_task(
        "Consolida", title="Consolidación", include_tools=frozenset({"memory_add"})
    )
    assert ltm.read("memory") == before_bg
