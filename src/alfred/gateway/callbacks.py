"""Callbacks de botones inline (Permission Gate, termo, recordatorios, memoria, sistema) y error_handler."""

import asyncio
import logging
from contextlib import suppress
from datetime import date, datetime, timedelta
from typing import Any, Dict, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Conflict, NetworkError
from telegram.ext import ContextTypes

from alfred.finance.update import format_sync_summary, update_wealth
from alfred.gateway.archive import (
    GMAIL_ATTACHMENT_PREFIX,
    handle_archive_callback,
    handle_gmail_attachment_callback,
)
from alfred.gateway.commands import (
    FOLIO_CALLBACK,
    FOLIO_SERVER,
    SERVICES_MENU_CALLBACK,
    SHUTDOWN_REQUESTED,
    _apply_termo_mode,
    _fetch_termo_card,
    _graceful_exit,
)
from alfred.gateway.formatting import escape_html
from alfred.gateway.media import (
    FIN_REAUTH_PREFIX,
    FIN_SYNC_CALLBACK,
    FIN_UPDATE_CALLBACK,
    _folio_token_path,
)
from alfred.gateway.termo import (
    TERMO_ASK_PREFIX,
    TERMO_CMD_PREFIX,
    TERMO_OFF_OK_PREFIX,
    build_termo_off_confirm_keyboard,
    end_of_today,
)
from alfred.gateway.turn import (
    MEM_UNDO_PREFIX,
    ProgressReporter,
    _safe_edit_html,
    _user_tz,
    dispatch_approval_request,
    keep_typing,
    send_safe_reply,
)
from alfred.gym.planner import REDO_PREFIX
from alfred.llm.types import ToolCall
from alfred.mcp.client import OBSIDIAN_SERVER
from alfred.memory.longterm import MEMORY_FILES
from alfred.security.actions import describe_supervised_action
from alfred.system import services
from alfred.system.obsidian import start_obsidian
from alfred.vault.archive import ARCHIVE_CALLBACK_PREFIX

logger = logging.getLogger("alfred.gateway.handlers.callbacks")


async def _handle_gym_redo(query, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
    """Botón «Rehacer» del plan de gimnasio: vuelve a planificar esa misma semana."""
    planner = context.bot_data.get("gym_planner")
    chat_id = context.bot_data.get("allowed_user_id")
    try:
        monday = date.fromisoformat(data.split(":", 1)[1])
    except ValueError:
        return
    original = query.message.text_html if query.message and query.message.text else ""
    # La consulta ya está respondida (callback_query_handler): el aviso va en el propio mensaje
    if not planner or not chat_id or planner.busy:
        note = (
            "⏳ <i>Ya estoy planificando una semana: llegará en un mensaje aparte.</i>"
            if planner and planner.busy
            else "⚠️ <i>El planificador de gimnasio no está activo.</i>"
        )
        with suppress(Exception):
            await query.edit_message_text(f"{original}\n\n{note}", parse_mode=ParseMode.HTML)
        return
    with suppress(Exception):
        await query.edit_message_text(
            f"{original}\n\n🔁 <i>Rehaciendo la semana…</i>", parse_mode=ParseMode.HTML
        )
    context.application.create_task(planner.run_and_deliver(context.bot, int(chat_id), monday))


async def _handle_termo_callback(query: Any, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
    """Botones inline de `/termo`: auto, boost, off con confirmación explícita y actualizar."""
    mcp_manager = context.bot_data.get("mcp_manager")
    if not mcp_manager:
        await _safe_edit_html(
            query, "❌ Las herramientas del termo (wiz-termo-pvpc) no están disponibles."
        )
        return

    tz = _user_tz(context)
    now = datetime.now(tz)
    orchestrator = context.bot_data.get("orchestrator")
    session_id = str(query.from_user.id) if getattr(query, "from_user", None) else None

    if data == f"{TERMO_CMD_PREFIX}refresh":
        card_html, kb = await _fetch_termo_card(mcp_manager, tz, now)
        await _safe_edit_html(query, card_html, reply_markup=kb)
        return

    if data.startswith(TERMO_ASK_PREFIX):
        choice = data[len(TERMO_ASK_PREFIX) :]
        if choice == "off_today":
            hasta = end_of_today(now, tz)
        elif choice == "off_24h":
            hasta = now + timedelta(hours=24)
        else:
            return
        hasta_iso = hasta.isoformat(timespec="minutes")
        effect = (
            describe_supervised_action(
                ToolCall(
                    id="termo_cb",
                    name="termo_modo",
                    arguments={"modo": "off", "hasta": hasta_iso},
                ),
                tz,
            )
            or f"⛔ Desactiva el termo hasta el {hasta:%d/%m %H:%M}."
        )
        await _safe_edit_html(
            query,
            "⚠️ <b>Confirmación de apagado del termo</b>\n\n"
            f"{escape_html(effect)}\n\n"
            "¿Confirmas desactivar el termo hasta entonces?",
            reply_markup=build_termo_off_confirm_keyboard(hasta_iso),
        )
        return

    tool_args: Optional[Dict[str, Any]] = None
    summary = ""
    if data == f"{TERMO_CMD_PREFIX}auto":
        tool_args = {"modo": "auto"}
        summary = "auto"
    elif data.startswith(f"{TERMO_CMD_PREFIX}boost:"):
        try:
            minutes = int(data.split(":", 2)[2])
        except ValueError:
            return
        if not 15 <= minutes <= 360:
            return
        tool_args = {"modo": "boost", "minutos": minutes}
        summary = f"boost {minutes}m"
    elif data.startswith(TERMO_OFF_OK_PREFIX):
        hasta_iso = data[len(TERMO_OFF_OK_PREFIX) :].strip()
        try:
            datetime.fromisoformat(hasta_iso)
        except ValueError:
            return
        tool_args = {"modo": "off", "hasta": hasta_iso}
        summary = f"off {hasta_iso}"

    if tool_args is None:
        return

    _, confirm_html = await _apply_termo_mode(
        mcp_manager, orchestrator, session_id, tool_args, summary, tz
    )
    card_html, kb = await _fetch_termo_card(mcp_manager, tz, datetime.now(tz))
    body = f"{confirm_html}\n\n{card_html}" if kb is not None else confirm_html
    await _safe_edit_html(query, body, reply_markup=kb)


async def _handle_memory_undo(query: Any, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
    """Botón «↩️ Deshacer cambio en memoria»: restaura el estado previo de USER/MEMORY.md."""
    snap_id = data[len(MEM_UNDO_PREFIX) :]
    orchestrator = context.bot_data.get("orchestrator")
    original = query.message.text_html if query.message and query.message.text else ""
    ltm = getattr(orchestrator, "long_term_memory", None)
    undo_registry = getattr(orchestrator, "memory_undo_registry", None)
    snap = undo_registry.pop(snap_id) if undo_registry else None

    if not snap or not ltm:
        note = "⚠️ <i>Este cambio en memoria ya expiró o ya fue deshecho.</i>"
        body = f"{original}\n\n{note}" if original else note
        await _safe_edit_html(query, body, reply_markup=None)
        return

    for file_key, prev_content in snap.files.items():
        ltm.restore(file_key, prev_content)

    names = ", ".join(MEMORY_FILES.get(k, f"{k}.md") for k in snap.files)
    logger.info("Cambio en memoria deshecho por el usuario (%s).", names)
    note = f"↩️ <i>Cambio en memoria deshecho ({escape_html(names)} restaurado).</i>"
    body = f"{original}\n\n{note}" if original else note
    await _safe_edit_html(query, body, reply_markup=None)


async def _handle_finance_update(query, context: ContextTypes.DEFAULT_TYPE) -> None:
    mcp_manager = context.bot_data.get("mcp_manager")
    if not mcp_manager:
        await query.edit_message_text("❌ Las herramientas de finanzas no están disponibles.")
        return
    await query.edit_message_text(
        "⏳ <i>Consultando el patrimonio y KPIs en Folio…</i>", parse_mode=ParseMode.HTML
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔄 Sincronizar todo", callback_data=FIN_SYNC_CALLBACK),
                InlineKeyboardButton("📊 Actualizar", callback_data=FIN_UPDATE_CALLBACK),
            ]
        ]
    )
    if query.message:
        await query.message.reply_text(
            await update_wealth(mcp_manager),
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )


async def _handle_finance_sync(query, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Botón «🔄 Sincronizar todo»: dispara POST /api/v1/sync/all en Folio y muestra el resumen."""
    from alfred.finance.folio_api import sync_all

    await query.edit_message_text(
        "⏳ <i>Sincronizando proveedores y regenerando el Canvas en Folio…</i>",
        parse_mode=ParseMode.HTML,
    )
    try:
        result = await sync_all(token_path=_folio_token_path(context))
        http_status = int(result.get("http_status") or 0)
        if not (200 <= http_status < 300):
            summary_html = (
                "🔄 <b>Sincronización Folio</b>\n"
                f"⚠️ Folio devolvió un error (<code>HTTP {http_status}</code>). "
                "Revisa el servicio o el token local."
            )
        else:
            summary_html = format_sync_summary(result)
    except Exception as err:
        logger.warning("Folio sync_all falló (%s).", type(err).__name__)
        summary_html = (
            "🔄 <b>Sincronización Folio</b>\n"
            "⚠️ No pude lanzar la sincronización. Comprueba que <code>folio.service</code> esté activo."
        )
    mcp_manager = context.bot_data.get("mcp_manager")
    if mcp_manager:
        wealth_html = await update_wealth(mcp_manager)
        summary_html = f"{summary_html}\n\n{wealth_html}"
    if query.message:
        await query.message.reply_text(summary_html, parse_mode=ParseMode.HTML)


def _is_valid_auth_url(url: str) -> bool:
    from urllib.parse import urlparse

    if not url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        return False
    parsed = urlparse(url)
    return (
        parsed.scheme == "https"
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
    )


async def _handle_finance_reauth(query, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
    """Botón «🔐 Renovar <Banco>»: pide a Folio la URL OAuth PSD2 y ofrece un botón directo."""
    from alfred.finance.folio_api import PSD2_PROVIDERS, start_bank_auth

    provider = data[len(FIN_REAUTH_PREFIX) :].strip().lower()
    if provider not in PSD2_PROVIDERS:
        await query.edit_message_text("⚠️ Proveedor bancario no compatible con renovación PSD2.")
        return
    original = query.message.text_html if query.message and query.message.text else ""
    try:
        res = await start_bank_auth(provider, token_path=_folio_token_path(context))
        http_status = int(res.get("http_status") or 0)
        auth_url = str(res.get("authorizationUrl") or "").strip()
        bank_name = str(res.get("bankName") or provider.upper())
        if not (200 <= http_status < 300) or not _is_valid_auth_url(auth_url):
            raise ValueError("URL de autorización inválida")
    except Exception as err:
        logger.warning("Folio start_bank_auth falló para %s (%s).", provider, type(err).__name__)
        note = "⚠️ <i>No pude generar el enlace de autorización en Folio.</i>"
        body = f"{original}\n\n{note}" if original else note
        await _safe_edit_html(query, body, reply_markup=None)
        return

    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"🔗 Autorizar {bank_name}", url=auth_url)]]
    )
    note = (
        f"🔐 <b>Enlace listo para {escape_html(bank_name)}</b> (caduca en 30 min).\n"
        "Pulsa el botón para aprobar en el banco; Folio sincronizará y actualizará el Canvas automáticamente."
    )
    if query.message:
        await query.message.reply_text(note, parse_mode=ParseMode.HTML, reply_markup=keyboard)


SERVICE_ASK_PREFIX = "svc:ask:"
SERVICE_GO_PREFIX = "svc:go:"
SERVICE_CANCEL = "svc:no"


async def _handle_folio_reconnect(query: Any, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Botón «🔌 Reconectar Folio» de /status: reconecta sin esperar y prueba una lectura."""
    mcp_mgr = context.bot_data.get("mcp_manager")
    if not mcp_mgr:
        await _safe_edit_html(query, "❌ Las herramientas MCP no están disponibles.")
        return
    await _safe_edit_html(query, "⏳ <i>Reconectando con Folio…</i>")
    ok = False
    try:
        if await mcp_mgr.reconnect_server(FOLIO_SERVER, force=True):
            await mcp_mgr.call_json("ledger_import_status", {"limit": 1})
            ok = True
    except Exception as err:
        logger.warning("Reconexión de Folio fallida (%s).", type(err).__name__)
    text = (
        "🟢 <b>Folio conectado</b>: responde a las consultas."
        if ok
        else "🔴 <b>Folio sigue sin conexión.</b> Comprueba que <code>folio.service</code> esté "
        "activo y que el token local sea válido."
    )
    await _safe_edit_html(query, text)


def _service_callback(prefix: str, unit: str) -> Optional[str]:
    # shortcut: una unidad cuyo callback_data supere los 64 bytes de Telegram no sale en el menú
    # (complejidad sencilla: un índice corto en memoria lo resolvería)
    data = f"{prefix}{unit}"
    return data if len(data.encode()) <= services.CALLBACK_MAX_BYTES else None


async def _handle_service_callback(
    query: Any, context: ContextTypes.DEFAULT_TYPE, data: str
) -> None:
    """Reinicio en dos toques de una unidad de `restartable_units` (`--user`, ADR-039)."""
    if data == SERVICE_CANCEL:
        await _safe_edit_html(query, "✅ <i>No he reiniciado nada.</i>")
        return
    units = services.restartable_units()
    if data == SERVICES_MENU_CALLBACK:
        rows = [
            [InlineKeyboardButton(f"🔁 {unit}", callback_data=callback)]
            for unit in units
            if (callback := _service_callback(SERVICE_ASK_PREFIX, unit))
        ]
        if not rows:
            await _safe_edit_html(query, "ℹ️ No hay servicios reiniciables en pc_watch.yaml.")
            return
        rows.append([InlineKeyboardButton("❌ Cancelar", callback_data=SERVICE_CANCEL)])
        await _safe_edit_html(
            query,
            "🔁 <b>¿Qué servicio quieres reiniciar?</b>",
            reply_markup=InlineKeyboardMarkup(rows),
        )
        return
    if data.startswith(SERVICE_ASK_PREFIX):
        unit = data[len(SERVICE_ASK_PREFIX) :]
        go = _service_callback(SERVICE_GO_PREFIX, unit)
        if unit not in units or not services.is_valid_unit(unit) or go is None:
            await _safe_edit_html(query, "⚠️ Ese servicio ya no está en la lista de reiniciables.")
            return
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔁 Sí, reiniciar", callback_data=go),
                    InlineKeyboardButton("❌ Cancelar", callback_data=SERVICE_CANCEL),
                ]
            ]
        )
        await _safe_edit_html(
            query,
            f"⚠️ ¿Reinicio <code>{escape_html(unit)}</code> (systemd de usuario)?",
            reply_markup=keyboard,
        )
        return
    if data.startswith(SERVICE_GO_PREFIX):
        unit = data[len(SERVICE_GO_PREFIX) :]
        if not services.is_valid_unit(unit):
            await _safe_edit_html(query, "⚠️ Ese servicio ya no está en la lista de reiniciables.")
            return
        name = f"<code>{escape_html(unit)}</code>"
        await _safe_edit_html(query, f"⏳ <i>Reiniciando {name}…</i>")
        try:
            state = await services.restart_user_unit(unit)
        except ValueError:
            await _safe_edit_html(query, "⚠️ Ese servicio ya no está en la lista de reiniciables.")
            return
        logger.info("Reinicio de un servicio de usuario pedido desde /status (%s).", state)
        icon = "🟢" if state == "active" else "⚠️"
        await _safe_edit_html(
            query, f"{icon} {name} tras el reinicio: <b>{escape_html(state)}</b>."
        )


async def _execute_approved(update: Update, context: ContextTypes.DEFAULT_TYPE, action) -> None:
    """Ejecuta una acción aprobada mostrando progreso y encadena nuevas confirmaciones."""
    orchestrator = context.bot_data["orchestrator"]
    progress = ProgressReporter(update.effective_message)
    chat_id = update.effective_chat.id if update.effective_chat else None
    try:
        if chat_id is not None:
            async with keep_typing(context.bot, chat_id):
                final_response = await orchestrator.execute_approved_action(
                    action, progress=progress
                )
        else:
            final_response = await orchestrator.execute_approved_action(action, progress=progress)
    finally:
        await progress.clear()
    await send_safe_reply(update, final_response)
    new_pending = orchestrator.action_registry.get_by_session(action.session_id)
    if new_pending:
        await dispatch_approval_request(update, new_pending, tz=_user_tz(context))


async def _handle_reminder_callback(query, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
    engine = context.bot_data.get("proactivity_engine")
    original = query.message.text_html if query.message and query.message.text else ""
    if not engine:
        await query.edit_message_text("⚠️ El motor proactivo no está disponible.")
        return

    if data.startswith("rem_done:"):
        await query.edit_message_text(f"{original}\n\n✅ <i>Hecho</i>", parse_mode=ParseMode.HTML)
        return

    if data.startswith("due_done:"):
        found = await engine.mark_due_done(data.split(":", 1)[1])
        note = (
            "✅ <i>Hecho: no avisaré más de esta fecha</i>"
            if found
            else "⚠️ <i>Vencimiento no encontrado</i>"
        )
        await query.edit_message_text(f"{original}\n\n{note}", parse_mode=ParseMode.HTML)
        return

    if data.startswith("rem_snooze:"):
        _, snooze_id, minutes = data.split(":")
        new_job = await engine.snooze(int(snooze_id), int(minutes))
        if not new_job:
            await query.edit_message_text(
                f"{original}\n\n⚠️ <i>Recordatorio no encontrado</i>", parse_mode=ParseMode.HTML
            )
            return
        next_run = engine.get_next_run(f"job:{new_job.id}")
        when = next_run.strftime("%d/%m %H:%M") if next_run else "más tarde"
        await query.edit_message_text(
            f"{original}\n\n⏰ <i>Pospuesto hasta {when}</i>", parse_mode=ParseMode.HTML
        )
        return

    if data.startswith("job_cancel:"):
        job_id = int(data.split(":", 1)[1])
        cancelled = await engine.cancel_job(job_id)
        jobs = await engine.list_jobs()
        lines = "\n".join(f"• {escape_html(engine.describe(j))}" for j in jobs) or "(ninguna)"
        keyboard = [
            [InlineKeyboardButton(f"🗑 #{j.id} {j.title[:28]}", callback_data=f"job_cancel:{j.id}")]
            for j in jobs[:20]
        ]
        status = (
            f"🗑 Tarea #{job_id} cancelada." if cancelled else f"⚠️ No existe la tarea #{job_id}."
        )
        await query.edit_message_text(
            f"{status}\n\n⏰ <b>Tareas programadas</b>\n\n{lines}",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(keyboard) if keyboard else None,
        )


async def callback_query_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Handler para gestionar interacciones con botones inline (Permission Gate y acciones)."""
    query = update.callback_query
    if not query:
        return

    await query.answer()
    data = query.data or ""
    orchestrator = context.bot_data.get("orchestrator")
    registry = orchestrator.action_registry if orchestrator else None

    # 1. Acción de control de Obsidian
    if data == "start_obsidian":
        await query.edit_message_text(
            "⏳ <b>Iniciando Obsidian en la sesión gráfica...</b>",
            parse_mode=ParseMode.HTML,
        )
        started = await start_obsidian()
        if not started:
            await query.edit_message_text(
                "❌ <b>No se pudo iniciar Obsidian automáticamente.</b>\nPuede abrirlo manualmente en su escritorio.",
                parse_mode=ParseMode.HTML,
            )
            return
        mcp_mgr = context.bot_data.get("mcp_manager")
        connected = await mcp_mgr.connect_server(OBSIDIAN_SERVER) if mcp_mgr else False
        detail = (
            "La API REST y las herramientas de Obsidian están operativas."
            if connected
            else "Obsidian está abierto, pero no se pudo conectar su servidor MCP (las herramientas vault_* siguen disponibles)."
        )
        await query.edit_message_text(
            f"🟢 <b>Obsidian iniciado correctamente.</b>\n{detail}",
            parse_mode=ParseMode.HTML,
        )
        return

    # 1b. Reconectar Folio y reiniciar servicios de usuario (/status)
    if data == FOLIO_CALLBACK:
        await _handle_folio_reconnect(query, context)
        return
    if data.startswith("svc:"):
        await _handle_service_callback(query, context, data)
        return

    # 2. Acciones de Apagado de Sistema
    if data == "sys_shutdown:cancel":
        await query.edit_message_text(
            "✅ <b>Apagado cancelado</b>\nAlfred continúa en servicio activo.",
            parse_mode=ParseMode.HTML,
        )
        return

    if data == "sys_shutdown:confirm":
        await query.edit_message_text(
            "🔌 <b>Apagando Alfred...</b>\n\n"
            "• Desconectando herramientas MCP.\n"
            "• Cerrando base de datos y memoria.\n"
            "• Proceso de sistema finalizado.\n\n"
            "<i>¡Hasta la próxima! Para reiniciarme en su PC ejecute <code>uv run alfred</code> o use el servicio systemd.</i>",
            parse_mode=ParseMode.HTML,
        )

        # Con su propio código de salida: systemd relanza a Alfred tras cualquier otro cierre
        # (earlyoom, un fallo), pero no tras este (ADR-026)
        context.application.bot_data[SHUTDOWN_REQUESTED] = True
        asyncio.create_task(_graceful_exit(context.application))
        return

    # 3. Patrimonio y flujos cruzados con Folio
    if data == FIN_UPDATE_CALLBACK:
        await _handle_finance_update(query, context)
        return
    if data == FIN_SYNC_CALLBACK:
        await _handle_finance_sync(query, context)
        return
    if data.startswith(FIN_REAUTH_PREFIX):
        await _handle_finance_reauth(query, context, data)
        return

    if data.startswith(ARCHIVE_CALLBACK_PREFIX):
        await handle_archive_callback(query, context, data)
        return
    if data.startswith(GMAIL_ATTACHMENT_PREFIX):
        await handle_gmail_attachment_callback(query, context, data)
        return

    # 3a. Rehacer la semana de gimnasio
    if data.startswith(REDO_PREFIX):
        await _handle_gym_redo(query, context, data)
        return

    # 3b. Recordatorios y tareas programadas
    if data.startswith(("rem_done:", "rem_snooze:", "job_cancel:", "due_done:")):
        await _handle_reminder_callback(query, context, data)
        return

    # 3c. Control directo del termo (/termo)
    if data.startswith((TERMO_CMD_PREFIX, TERMO_ASK_PREFIX, TERMO_OFF_OK_PREFIX)):
        await _handle_termo_callback(query, context, data)
        return

    # 3d. Deshacer cambio en memoria a largo plazo (USER.md / MEMORY.md)
    if data.startswith(MEM_UNDO_PREFIX):
        await _handle_memory_undo(query, context, data)
        return

    # 4. Acciones del Permission Gate
    if ":" not in data or not registry or not orchestrator:
        return

    action_type, action_id = data.split(":", 1)
    action = registry.get(action_id)

    if not action:
        await query.edit_message_text(
            "⚠️ <i>Esta acción ha expirado o ya fue procesada anteriormente.</i>",
            parse_mode=ParseMode.HTML,
        )
        return

    if action_type == "reject":
        registry.pop(action_id)
        await orchestrator.reject_action(action)
        await query.edit_message_text(
            f"❌ <b>Operación cancelada</b>\n<code>{action.tool_call.name}</code> no se ha ejecutado.",
            parse_mode=ParseMode.HTML,
        )

    elif action_type == "approve":
        registry.pop(action_id)
        await query.edit_message_text(
            f"⏳ <b>Ejecutando '{action.tool_call.name}'...</b>",
            parse_mode=ParseMode.HTML,
        )
        await _execute_approved(update, context, action)

    elif action_type == "destr_step1":
        # Segundo paso de confirmación destructiva
        call = action.tool_call
        confirm_text = (
            f"⚠️ <b>CONFIRMACIÓN DEFINITIVA</b>\n\n"
            f"¿Está absolutamente seguro de ejecutar el borrado permanente con <code>{call.name}</code>?\n"
            "<i>No será posible recuperar los datos destruidos.</i>"
        )
        keyboard = [
            [
                InlineKeyboardButton(
                    "⚠️ Confirmar borrado definitivo", callback_data=f"destr_step2:{action.id}"
                ),
                InlineKeyboardButton("❌ Cancelar", callback_data=f"reject:{action.id}"),
            ]
        ]
        await query.edit_message_text(
            confirm_text,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

    elif action_type == "destr_step2":
        registry.pop(action_id)
        await query.edit_message_text(
            f"🗑️ <b>Ejecutando borrado permanente con '{action.tool_call.name}'...</b>",
            parse_mode=ParseMode.HTML,
        )
        await _execute_approved(update, context, action)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Último recurso para los errores que ningún handler capturó y para los del long polling.

    Los cortes de red se resuelven solos (el polling reintenta): una línea, sin traza. El resto
    se registra con traza y, si venía de un mensaje del usuario, se le avisa. El contenido del
    update nunca se registra.
    """
    error = context.error
    # BadRequest hereda de NetworkError, pero es un fallo de la petición, no de la red
    if isinstance(error, NetworkError) and not isinstance(error, BadRequest):
        logger.warning("Fallo de red con Telegram (%s): %s", type(error).__name__, error)
        return
    if isinstance(error, Conflict):
        logger.warning("Otro proceso está usando el token del bot (409 Conflict).")
        return

    logger.error("Error no capturado (%s).", type(error).__name__, exc_info=error)
    if not isinstance(update, Update) or not update.effective_chat or not update.effective_user:
        return
    if update.effective_user.id != context.bot_data.get("allowed_user_id"):
        return
    try:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="⚠️ Ha ocurrido un error interno al procesar su mensaje. Ha quedado registrado.",
        )
    except Exception as err:
        logger.warning("No se pudo avisar del error interno (%s).", type(err).__name__)
