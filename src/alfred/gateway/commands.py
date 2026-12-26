"""Comandos de barra (`/start`, `/status`, `/briefing`, `/pensar`, `/termo`…) del Gateway."""

import asyncio
import gc
import json
import logging
import os
import signal
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from zoneinfo import ZoneInfo

import psutil
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from alfred.agent.prompt import TONOS_DISPONIBLES
from alfred.gateway.formatting import escape_html, markdown_to_telegram_html
from alfred.gateway.termo import (
    build_termo_keyboard,
    build_termo_off_confirm_keyboard,
    format_termo_status,
    parse_termo_args,
    parse_termo_json,
)
from alfred.gateway.turn import (
    START_TIME,
    _extract_reply_context,
    _react,
    _user_tz,
    describe_health_age,
    format_uptime,
    send_safe_reply,
)
from alfred.health.store import HEALTH_STATE_KEY
from alfred.llm.errors import describe_llm_error
from alfred.llm.types import ToolCall
from alfred.mcp.client import MCPToolError
from alfred.memory.db import clear_history, get_state, set_state
from alfred.security.actions import describe_supervised_action, format_approved_result
from alfred.system.obsidian import is_obsidian_running
from alfred.system.services import restartable_units
from alfred.tools.gym import start_planning

logger = logging.getLogger("alfred.gateway.handlers.commands")

# Código de salida de /shutdown: la unidad systemd lo declara en RestartPreventExitStatus
SHUTDOWN_EXIT_CODE = 3
SHUTDOWN_REQUESTED = "shutdown_requested"
FOLIO_SERVER = "folio"
FOLIO_CALLBACK = "sys_folio"
SERVICES_MENU_CALLBACK = "svc:menu"


def shutdown_exit_code(bot_data: Dict[str, Any]) -> Optional[int]:
    """El código con el que debe salir el proceso si el usuario pidió /shutdown."""
    return SHUTDOWN_EXIT_CODE if bot_data.get(SHUTDOWN_REQUESTED) else None


async def _graceful_exit(application: Any) -> None:
    await asyncio.sleep(1.0)
    logger.info("Apagado ordenado solicitado por el usuario desde Telegram.")
    application.stop_running()
    os.kill(os.getpid(), signal.SIGINT)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /start: Mensaje de bienvenida y comprobación de estado."""
    if not update.message:
        return

    welcome_text = (
        "🎩🤖 <b>Alfred</b> a su servicio.\n\n"
        "Asistente personal proactivo activo en su equipo local.\n\n"
        "<b>Qué puede enviarme:</b>\n"
        "• Texto o notas de voz en lenguaje natural\n"
        "• <code>+idea rápida</code> — se guarda al instante en el inbox del vault (#idea, #gasto…)\n"
        "• Un enlace — lo resumo y lo guardo para leer después\n"
        "• Fotos (tickets, carteles, pizarras) y documentos PDF/Office\n"
        "• Extractos de banco o bróker con <code>#extracto</code> en el pie — se guardan en el vault\n"
        "• «Recuérdame mañana a las 9…» o «cada lunes revisa…»\n\n"
        "<b>Comandos:</b>\n"
        "• /briefing — Morning Briefing bajo demanda\n"
        "• /pensar — Pensarlo a fondo con Gemini 4 Argon (tarda un par de minutos)\n"
        "• /rutinas — Planificar la semana de gimnasio en Hevy y Calendar\n"
        "• /termo — Estado y control directo del termo (sin IA)\n"
        "• /consumo — Gasto estimado de Gemini este mes\n"
        "• /patrimonio · /gastos — Patrimonio y gastos del mes en Folio (sin IA)\n"
        "• /vencimientos — Fechas de VENCIMIENTOS.md (sin IA)\n"
        "• /mercados — Tradeando y medias de 200 semanas (sin IA)\n"
        "• /salud — Resumen del reloj de anoche y de la semana (sin IA)\n"
        "• /reminders — Recordatorios y tareas programadas\n"
        "• /nota — Captura rápida en el vault\n"
        "• /leer — Enlaces pendientes de leer\n"
        "• /tone — Consultar o cambiar el tono (jarvis, cercano, ejecutivo, mentor)\n"
        "• /status — Diagnóstico del daemon, recursos y próximas tareas\n"
        "• /ping — Verificación de conectividad y latencia\n"
        "• /clear — Archivar la conversación (guardando antes lo importante en memoria)\n"
        "• /sleep · /wake — Hibernación y despertar\n"
        "• /shutdown — Apagar completamente el proceso en el PC"
    )
    await update.message.reply_text(welcome_text, parse_mode=ParseMode.HTML)


async def ping_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /ping: Verificación rápida de latencia."""
    if not update.message:
        return

    msg_date = update.message.date
    now = datetime.now(timezone.utc)
    latency_ms = int((now - msg_date).total_seconds() * 1000)
    latency_str = f"{latency_ms} ms" if latency_ms >= 0 else "0 ms"

    await update.message.reply_text(
        f"🏓 <b>Pong</b>\nConectividad activa (Latencia estimada: <code>{latency_str}</code>).",
        parse_mode=ParseMode.HTML,
    )


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /status: Diagnóstico de recursos, uptime, MCP, Obsidian y próximas tareas."""
    if not update.message:
        return

    uptime = format_uptime(time.time() - START_TIME)
    process = psutil.Process(os.getpid())
    mem_info = process.memory_info()
    alfred_ram_mb = mem_info.rss / (1024 * 1024)
    cpu_percent = process.cpu_percent(interval=None)

    sys_mem = psutil.virtual_memory()
    sys_ram_used_gb = sys_mem.used / (1024 * 1024 * 1024)
    sys_ram_total_gb = sys_mem.total / (1024 * 1024 * 1024)
    sys_ram_pct = sys_mem.percent

    # Obsidian status
    obsidian_online = is_obsidian_running(
        context.bot_data.get("obsidian_host", "127.0.0.1"),
        context.bot_data.get("obsidian_port", 27124),
    )
    obsidian_status = (
        "🟢 En ejecución (REST API lista)"
        if obsidian_online
        else "🟡 Cerrado / Inactivo (vault directo OK)"
    )

    # MCP + herramientas internas
    mcp_mgr = context.bot_data.get("mcp_manager")
    tool_count = len(mcp_mgr.get_tools()) if mcp_mgr else 0
    orchestrator = context.bot_data.get("orchestrator")
    local_count = len(orchestrator.local_tools.get_tools()) if orchestrator else 0

    llm_info = context.bot_data.get("llm_model", "gemini-3.5-flash-lite")
    is_sleeping = context.bot_data.get("is_sleeping", False)
    mode_str = "🌙 Hibernando (Standby)" if is_sleeping else "☀️ Activo y a la escucha"

    engine = context.bot_data.get("proactivity_engine")
    next_task_str = "Ninguna programada"
    if engine and hasattr(engine, "upcoming"):
        upcoming = engine.upcoming(limit=1)
        if upcoming:
            title, when = upcoming[0]
            next_task_str = f"{escape_html(title)} — {when.strftime('%d/%m/%Y %H:%M')}"

    # Incidencias del PC que el vigilante ya ha avisado y siguen sin resolver
    pc_line = ""
    incidents = await engine.pc_incidents() if engine and hasattr(engine, "pc_incidents") else None
    if incidents is not None:
        pc_status = "⚠️ " + escape_html("; ".join(incidents)) if incidents else "✅ Sin incidencias"
        pc_line = f"\n• <b>PC:</b> {pc_status}"

    # Folio (MCP HTTP): si la sesión está abierta ahora mismo
    folio_line = ""
    if mcp_mgr is not None:
        folio_ok = bool(mcp_mgr.is_connected(FOLIO_SERVER))
        folio_line = f"\n• <b>Folio:</b> {'🟢 conectado' if folio_ok else '🔴 sin conexión'}"

    # Datos del reloj: solo con el receptor de salud activo
    health_line = ""
    if context.bot_data.get("health_receiver") and context.bot_data.get("db_path"):
        received_at = await get_state(context.bot_data["db_path"], HEALTH_STATE_KEY)
        health_line = f"\n• <b>Salud:</b> {describe_health_age(received_at)}"

    status_text = (
        "📊 <b>Estado del Sistema — Alfred</b>\n\n"
        f"• <b>Modo operativo:</b> <code>{mode_str}</code>\n"
        f"• <b>Tiempo activo (Uptime):</b> <code>{uptime}</code>\n"
        f"• <b>Modelo LLM:</b> <code>{llm_info}</code>\n"
        f"• <b>Herramientas:</b> <code>{tool_count} MCP + {local_count} internas</code>\n"
        f"• <b>Memoria del daemon:</b> <code>{alfred_ram_mb:.1f} MB</code> (CPU: <code>{cpu_percent:.1f}%</code>)\n"
        f"• <b>RAM del sistema:</b> <code>{sys_ram_used_gb:.1f} GB / {sys_ram_total_gb:.1f} GB</code> ({sys_ram_pct}%)\n"
        f"• <b>Obsidian:</b> {obsidian_status}\n"
        f"• <b>Modo de conexión:</b> Long Polling (Seguro)\n"
        f"• <b>Próxima tarea:</b> <code>{next_task_str}</code>"
        f"{folio_line}"
        f"{pc_line}"
        f"{health_line}"
    )

    keyboard = []
    if not obsidian_online:
        keyboard.append(
            [
                InlineKeyboardButton(
                    "🚀 Iniciar Obsidian en el escritorio", callback_data="start_obsidian"
                )
            ]
        )
    if mcp_mgr is not None:
        keyboard.append([InlineKeyboardButton("🔌 Reconectar Folio", callback_data=FOLIO_CALLBACK)])
    if restartable_units():
        keyboard.append(
            [InlineKeyboardButton("🔁 Reiniciar un servicio", callback_data=SERVICES_MENU_CALLBACK)]
        )
    reply_markup = InlineKeyboardMarkup(keyboard) if keyboard else None

    await update.message.reply_text(
        status_text, parse_mode=ParseMode.HTML, reply_markup=reply_markup
    )


async def briefing_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /briefing: Genera el Morning Briefing bajo demanda de forma inmediata."""
    msg = update.effective_message
    if not msg:
        return

    engine = context.bot_data.get("proactivity_engine")
    if not context.bot_data.get("orchestrator") or not engine:
        await msg.reply_text("❌ El orquestador LLM no está activo actualmente.")
        return

    status_msg = await msg.reply_text(
        "⏳ <i>Consultando agenda, tareas y notas para su Morning Briefing...</i>",
        parse_mode=ParseMode.HTML,
    )

    session_id = str(update.effective_user.id) if update.effective_user else None
    try:
        text = await engine.generate_morning_briefing(session_id)
        with suppress(Exception):
            await status_msg.delete()
        await send_safe_reply(update, text or "No he encontrado nada relevante para hoy.")
    except Exception as exc:
        logger.error("Error al generar briefing bajo demanda (%s).", type(exc).__name__)
        await status_msg.edit_text(
            describe_llm_error(exc, _user_tz(context)) or f"❌ Error al generar el briefing: {exc}",
            parse_mode=None,
        )


async def think_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /pensar <pregunta>: respuesta a fondo con Gemini 4 Argon (Antigravity) o la API."""
    msg = update.effective_message
    if not msg:
        return
    thinker = context.bot_data.get("deep_thinker")
    question = " ".join(context.args or []).strip()
    if not thinker:
        await msg.reply_text("❌ El modo /pensar no está activo.")
        return
    reply_prefix, _ = await _extract_reply_context(
        msg,
        _user_tz(context),
        orchestrator=context.bot_data.get("orchestrator"),
        download_media=False,
    )
    if reply_prefix:
        question = (
            f"{reply_prefix}\n\n{question}"
            if question
            else f"{reply_prefix}\n\nAnaliza en detalle este mensaje."
        )
    if not question:
        await msg.reply_text(
            "🧠 Uso: <code>/pensar pregunta</code>\n"
            "Reúno los datos que hagan falta y Gemini 4 Argon lo piensa a fondo con tu contexto. "
            "Tarda uno o dos minutos.",
            parse_mode=ParseMode.HTML,
        )
        return
    if thinker.busy:
        await msg.reply_text("⏳ Ya estoy pensando otra pregunta; te aviso al terminar.")
        return

    status = await msg.reply_text(
        f"🧠 <i>Pensando a fondo con {escape_html(thinker.model_label)}… "
        "Puedes seguir escribiéndome mientras tanto.</i>",
        parse_mode=ParseMode.HTML,
    )
    # En segundo plano: las actualizaciones de Telegram son secuenciales y esto tarda minutos
    context.application.create_task(
        _deep_think_reply(update, context, thinker, question, status), update=update
    )


async def _deep_think_reply(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    thinker: Any,
    question: str,
    status: Message,
) -> None:
    session_id = str(update.effective_user.id) if update.effective_user else "default"
    try:
        result = await thinker.think(question, session_id, tone=context.bot_data.get("alfred_tone"))
    except Exception as exc:
        logger.error("Error en /pensar (%s).", type(exc).__name__)
        with suppress(Exception):
            await status.edit_text(
                describe_llm_error(exc, _user_tz(context)) or f"❌ No he podido pensarlo: {exc}"
            )
        return
    with suppress(Exception):
        await status.delete()
    footer = (
        f"🧠 {result.model} vía Antigravity · {result.seconds:.0f} s"
        if result.source == "antigravity"
        else f"⚠️ Antigravity no disponible: respondido con la API ({result.model})"
    )
    await send_safe_reply(update, f"{result.text}\n\n_{footer}_")


async def routines_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /rutinas [actual] [indicaciones]: planifica la semana de gimnasio (ADR-022)."""
    msg = update.effective_message
    if not msg:
        return
    args = list(context.args or [])
    semana = args.pop(0) if args and args[0].lower() in ("actual", "esta") else ""
    started = start_planning(context.application, semana, " ".join(args))
    await msg.reply_text(f"🏋️ {escape_html(started)}", parse_mode=ParseMode.HTML)


async def _fetch_termo_card(
    mcp_manager: Any, tz: ZoneInfo, now: Optional[datetime] = None
) -> Tuple[str, Optional[InlineKeyboardMarkup]]:
    """Consulta `termo_estado` + `termo_plan` por MCP y devuelve tarjeta HTML + teclado rápido."""
    try:
        status = await mcp_manager.call_json("termo_estado")
    except MCPToolError as exc:
        return (
            f"❌ No pude leer el estado del termo: <code>{escape_html(str(exc)[:200])}</code>",
            None,
        )
    except Exception as exc:
        logger.warning("Error leyendo termo_estado en /termo (%s).", type(exc).__name__)
        return f"❌ No pude consultar el termo: <code>{escape_html(str(exc)[:200])}</code>", None

    plan: Optional[Dict[str, Any]] = None
    try:
        plan = await mcp_manager.call_json("termo_plan", {"dias": 1})
    except Exception as exc:
        logger.debug("No se pudo leer termo_plan en /termo (%s).", type(exc).__name__)

    local_now = (now or datetime.now(tz)).astimezone(tz)
    return (
        format_termo_status(status, plan, tz, now=local_now),
        build_termo_keyboard(local_now, tz),
    )


async def _apply_termo_mode(
    mcp_manager: Any,
    orchestrator: Any,
    session_id: Optional[str],
    tool_args: Dict[str, Any],
    args_summary: str,
    tz: ZoneInfo,
) -> Tuple[bool, str]:
    """Ejecuta `termo_modo` directamente sin pasar por el LLM y devuelve `(ok, html)`."""
    try:
        data = await mcp_manager.call_json("termo_modo", tool_args)
    except MCPToolError as exc:
        err_data = parse_termo_json(exc.content)
        detail = (
            str(err_data["error"])
            if isinstance(err_data, dict) and err_data.get("error")
            else str(exc)
        )
        if not (isinstance(err_data, dict) and err_data.get("error")):
            logger.warning("Error devuelto por termo_modo en /termo (%s).", type(exc).__name__)
        return False, f"❌ El termo rechazó el cambio: <code>{escape_html(detail[:240])}</code>"
    except Exception as exc:
        logger.warning("Error ejecutando termo_modo en /termo (%s).", type(exc).__name__)
        return (
            False,
            f"❌ No pude cambiar el modo del termo: <code>{escape_html(str(exc)[:200])}</code>",
        )

    raw = json.dumps(data, ensure_ascii=False)
    call = ToolCall(id="termo_cmd", name="termo_modo", arguments=dict(tool_args))
    direct = format_approved_result(call, raw, False, tz)
    if direct is None:
        return (
            False,
            f"⚠️ Respuesta inesperada del termo: <code>{escape_html((raw or '')[:200])}</code>",
        )

    if orchestrator and session_id:
        with suppress(Exception):
            await orchestrator.record_exchange(session_id, f"/termo {args_summary}".strip(), direct)
    return True, markdown_to_telegram_html(direct)


async def termo_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /termo [estado|auto|boost [min|Xh]|off <hoy|Xh|Xd|ISO>] sin pasar por el LLM."""
    msg = update.effective_message
    if not msg:
        return
    mcp_manager = context.bot_data.get("mcp_manager")
    if not mcp_manager:
        await msg.reply_text("❌ Las herramientas del termo (wiz-termo-pvpc) no están disponibles.")
        return

    tz = _user_tz(context)
    now = datetime.now(tz)
    args = list(context.args or [])
    tool_args, err_html, needs_confirm = parse_termo_args(args, now, tz)

    if err_html is not None:
        await msg.reply_text(err_html, parse_mode=ParseMode.HTML)
        return

    if tool_args is None:
        card_html, kb = await _fetch_termo_card(mcp_manager, tz, now)
        await msg.reply_text(card_html, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    if needs_confirm:
        hasta_iso = str(tool_args["hasta"])
        effect = (
            describe_supervised_action(
                ToolCall(id="termo_cmd", name="termo_modo", arguments=tool_args), tz
            )
            or f"⛔ Desactiva el termo hasta <code>{escape_html(hasta_iso)}</code>."
        )
        await msg.reply_text(
            "⚠️ <b>Confirmación de apagado del termo</b>\n\n"
            f"{escape_html(effect)}\n\n"
            "¿Confirmas desactivar el termo hasta entonces?",
            parse_mode=ParseMode.HTML,
            reply_markup=build_termo_off_confirm_keyboard(hasta_iso),
        )
        return

    orchestrator = context.bot_data.get("orchestrator")
    session_id = str(update.effective_user.id) if update.effective_user else None
    ok, confirm_html = await _apply_termo_mode(
        mcp_manager, orchestrator, session_id, tool_args, " ".join(args), tz
    )
    if not ok:
        await msg.reply_text(confirm_html, parse_mode=ParseMode.HTML)
        return
    card_html, kb = await _fetch_termo_card(mcp_manager, tz, datetime.now(tz))
    body = f"{confirm_html}\n\n{card_html}" if kb is not None else confirm_html
    await msg.reply_text(body, parse_mode=ParseMode.HTML, reply_markup=kb)


async def usage_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /consumo: gasto estimado de la API del LLM en el mes en curso."""
    msg = update.effective_message
    if not msg:
        return
    budget = getattr(context.bot_data.get("orchestrator"), "budget", None)
    if not budget:
        await msg.reply_text("❌ El contador de consumo no está activo.")
        return
    await msg.reply_text(await budget.usage_report(), parse_mode=ParseMode.HTML)


async def sleep_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /sleep: Pone a Alfred en modo hibernación / reposo profundo."""
    if not update.message:
        return

    if context.bot_data.get("is_sleeping", False):
        await update.message.reply_text(
            "🌙 <i>Alfred ya se encuentra en modo hibernación.</i>\n\n"
            "Puede despertarme en cualquier momento enviándome cualquier mensaje o con /wake.",
            parse_mode=ParseMode.HTML,
        )
        return

    context.bot_data["is_sleeping"] = True
    transcriber = context.bot_data.get("transcriber")
    if transcriber and hasattr(transcriber, "unload_model"):
        transcriber.unload_model()

    gc.collect()

    sleep_text = (
        "🌙 <b>Modo Hibernación activado</b>\n\n"
        "Alfred ha entrado en reposo profundo:\n"
        "• Consumo al mínimo absoluto (~0.0% CPU en reposo, RAM reducida).\n"
        "• Modelos de voz Whisper descargados de memoria.\n"
        "• Rutinas automáticas (briefings, heartbeat) en pausa; sus recordatorios siguen activos.\n"
        "• En espera ligera de mensajes (wake-on-message activo).\n\n"
        "<i>Para reactivarme, simplemente envíeme cualquier mensaje de texto o nota de voz, o use /wake.</i>"
    )
    await update.message.reply_text(sleep_text, parse_mode=ParseMode.HTML)


async def wake_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /wake: Despierta a Alfred del modo hibernación."""
    if not update.message:
        return

    if not context.bot_data.get("is_sleeping", False):
        await update.message.reply_text(
            "☀️ <i>Alfred ya se encuentra plenamente despierto y activo a su servicio.</i>",
            parse_mode=ParseMode.HTML,
        )
        return

    context.bot_data["is_sleeping"] = False
    wake_text = (
        "☀️ <b>¡A sus órdenes!</b>\n\n"
        "Alfred se ha reactivado y vuelve a estar a su entera disposición."
    )
    await update.message.reply_text(wake_text, parse_mode=ParseMode.HTML)


async def shutdown_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /shutdown: Solicita confirmación para detener por completo el proceso de Alfred en el PC."""
    if not update.message:
        return

    confirm_text = (
        "🛑 <b>Confirmación de Apagado Total</b>\n\n"
        "¿Desea cerrar y detener completamente el proceso de Alfred en este ordenador?\n\n"
        "⚠️ <i>Nota: Una vez apagado, Alfred dejará de responder en Telegram hasta que vuelva a iniciarlo manualmente desde la terminal de su PC o mediante systemd.</i>"
    )
    keyboard = [
        [
            InlineKeyboardButton("🛑 Sí, apagar Alfred", callback_data="sys_shutdown:confirm"),
            InlineKeyboardButton("❌ Cancelar", callback_data="sys_shutdown:cancel"),
        ]
    ]
    await update.message.reply_text(
        confirm_text,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def clear_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /clear: Consolida lo importante en memoria y archiva el contexto de la sesión."""
    if not update.message or not update.effective_user:
        return

    db_path: Path = context.bot_data.get("db_path", Path("alfred.db"))
    session_id = str(update.effective_user.id)

    memory_note = ""
    orchestrator = context.bot_data.get("orchestrator")
    if orchestrator:
        try:
            summary = await orchestrator.consolidate_session(session_id)
            if summary:
                memory_note = f"\n🧠 <i>Memoria: {escape_html(summary)}</i>"
        except Exception as e:
            logger.warning(
                "No se pudo consolidar la memoria antes de /clear (%s).", type(e).__name__
            )

    lock = (
        orchestrator.session_lock(session_id)
        if orchestrator and hasattr(orchestrator, "session_lock")
        else None
    )
    if isinstance(lock, asyncio.Lock):
        async with lock:
            archived_count = await clear_history(db_path, session_id=session_id)
    else:
        archived_count = await clear_history(db_path, session_id=session_id)
    await update.message.reply_text(
        f"🧹 <b>Contexto reiniciado con éxito.</b>\n"
        f"Se han archivado <code>{archived_count}</code> mensajes anteriores. Comenzamos una sesión limpia."
        f"{memory_note}",
        parse_mode=ParseMode.HTML,
    )


async def tone_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /tone: Consulta o cambia (de forma persistente) el tono conversacional de Alfred."""
    if not update.message:
        return

    current_tone = context.bot_data.get("alfred_tone", "jarvis")
    args = context.args or []

    if not args:
        tonos_list = "\n".join(
            f"• <b>{nombre}</b>: {desc.split('.')[0]}."
            for nombre, desc in TONOS_DISPONIBLES.items()
        )
        msg_text = (
            f"🎭 <b>Tono actual:</b> <code>{current_tone}</code>\n\n"
            "<b>Tonos disponibles:</b>\n"
            f"{tonos_list}\n\n"
            "<i>Para cambiarlo, usa:</i> <code>/tone &lt;nombre&gt;</code>\n"
            "<i>Ejemplo:</i> <code>/tone cercano</code> o <code>/tone ejecutivo</code>"
        )
        await update.message.reply_text(msg_text, parse_mode=ParseMode.HTML)
        return

    nuevo_tono = args[0].lower()
    if nuevo_tono not in TONOS_DISPONIBLES:
        opciones = ", ".join(f"<code>{t}</code>" for t in TONOS_DISPONIBLES)
        await update.message.reply_text(
            f"⚠️ Tono no reconocido: <code>{nuevo_tono}</code>.\nOpciones válidas: {opciones}",
            parse_mode=ParseMode.HTML,
        )
        return

    context.bot_data["alfred_tone"] = nuevo_tono
    db_path = context.bot_data.get("db_path")
    if db_path:
        await set_state(db_path, "tone", nuevo_tono)
    await update.message.reply_text(
        f"🎭 <b>Tono actualizado:</b> <code>{nuevo_tono}</code>\n"
        f"<i>{TONOS_DISPONIBLES[nuevo_tono]}</i>",
        parse_mode=ParseMode.HTML,
    )


async def reminders_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /reminders: Lista las tareas programadas con botón para cancelarlas."""
    if not update.message:
        return

    engine = context.bot_data.get("proactivity_engine")
    if not engine:
        await update.message.reply_text("⚠️ El motor proactivo no está disponible.")
        return
    jobs = await engine.list_jobs()
    if not jobs:
        await update.message.reply_text(
            "⏰ No hay recordatorios ni tareas programadas.\n"
            "<i>Pídamelo en lenguaje natural: «recuérdame mañana a las 9 llamar al banco».</i>",
            parse_mode=ParseMode.HTML,
        )
        return

    lines = "\n".join(f"• {escape_html(engine.describe(j))}" for j in jobs)
    keyboard = [
        [InlineKeyboardButton(f"🗑 #{j.id} {j.title[:28]}", callback_data=f"job_cancel:{j.id}")]
        for j in jobs[:20]
    ]
    await update.message.reply_text(
        f"⏰ <b>Tareas programadas</b>\n\n{lines}",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def _quick_capture(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    """Guarda `text` en el vault sin pasar por el LLM (append-only)."""
    msg = update.effective_message
    writer = context.bot_data.get("vault_writer")
    if not msg:
        return
    if not writer:
        await msg.reply_text("⚠️ La captura en el vault no está disponible.")
        return
    try:
        written = writer.append(text)
    except ValueError as e:
        await msg.reply_text(f"⚠️ No se pudo guardar: {e}")
        return

    routed = written != writer.inbox_path()
    if not await _react(msg, "✍") or routed:
        await msg.reply_text(
            f"✍️ Guardado en <code>{escape_html(written)}</code>", parse_mode=ParseMode.HTML
        )


async def nota_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /nota <texto>: Captura rápida en el vault."""
    if not update.message:
        return
    text = " ".join(context.args or []).strip()
    if not text:
        await update.message.reply_text(
            "✍️ Uso: <code>/nota texto a guardar</code> (o escriba un mensaje que empiece por <code>+</code>).",
            parse_mode=ParseMode.HTML,
        )
        return
    await _quick_capture(update, context, text)


async def leer_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /leer: Lista los enlaces pendientes de la nota de lectura."""
    if not update.message:
        return
    writer = context.bot_data.get("vault_writer")
    note = context.bot_data.get("read_later_note", "03_Resources/Leer_despues.md")
    items = writer.pending_items(note) if writer else []
    if not items:
        await update.message.reply_text("📚 No hay enlaces pendientes de leer.")
        return
    listing = "\n".join(f"• {item}" for item in items)
    await send_safe_reply(update, f"📚 **Pendientes de leer** ({len(items)})\n\n{listing}")
