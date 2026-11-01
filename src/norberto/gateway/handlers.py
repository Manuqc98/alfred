"""Handlers de comandos básicos para el Gateway de Telegram."""

import os
import time
import socket
import logging
from datetime import datetime, timezone
import psutil
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

logger = logging.getLogger("norberto.gateway.handlers")
START_TIME = time.time()


def check_port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    """Comprueba rápidamente si un puerto TCP está abierto (para Obsidian REST API)."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, ConnectionRefusedError, TimeoutError):
        return False


def format_uptime(seconds: float) -> str:
    """Convierte segundos en formato legible de tiempo activo."""
    days, rem = divmod(int(seconds), 86400)
    hours, rem = divmod(rem, 3600)
    minutes, sec = divmod(rem, 60)
    parts = []
    if days > 0:
        parts.append(f"{days}d")
    if hours > 0:
        parts.append(f"{hours}h")
    if minutes > 0:
        parts.append(f"{minutes}m")
    if sec > 0 or not parts:
        parts.append(f"{sec}s")
    return " ".join(parts)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /start: Mensaje de bienvenida y comprobación de estado."""
    if not update.message:
        return

    welcome_text = (
        "🎩🤖 <b>Norberto</b> a su servicio.\n\n"
        "Asistente personal proactivo y autónomo activo en su equipo local.\n\n"
        "<b>Comandos disponibles:</b>\n"
        "• /ping — Verificación de conectividad y latencia\n"
        "• /status — Diagnóstico del daemon, memoria y Obsidian\n"
        "• /briefing — Solicitar resumen matutino (Fase 4)\n"
        "• /hevy — Consulta de entrenamientos y marcas (Fase 3)\n"
        "• /finance — Estado patrimonial y cartera (Fase 3)\n"
        "• /clear — Reiniciar sesión conversacional (Fase 2)\n\n"
        "<i>Puede escribirme en lenguaje natural o enviarme notas de voz.</i>"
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
    """Comando /status: Diagnóstico de recursos, uptime y servicios vinculados."""
    if not update.message:
        return

    # 1. Uptime y memoria del proceso Norberto
    uptime = format_uptime(time.time() - START_TIME)
    process = psutil.Process(os.getpid())
    mem_info = process.memory_info()
    norberto_ram_mb = mem_info.rss / (1024 * 1024)
    cpu_percent = process.cpu_percent(interval=None)

    # 2. Memoria del sistema
    sys_mem = psutil.virtual_memory()
    sys_ram_used_gb = sys_mem.used / (1024 * 1024 * 1024)
    sys_ram_total_gb = sys_mem.total / (1024 * 1024 * 1024)
    sys_ram_pct = sys_mem.percent

    # 3. Comprobación de estado de Obsidian Local REST API
    obsidian_host = context.bot_data.get("obsidian_host", "127.0.0.1")
    obsidian_port = context.bot_data.get("obsidian_port", 27124)
    obsidian_online = check_port_open(obsidian_host, obsidian_port)
    obsidian_status = "🟢 En ejecución (REST API lista)" if obsidian_online else "🟡 Inactivo / Cerrado (vault directo OK)"

    status_text = (
        "📊 <b>Estado del Sistema — Norberto</b>\n\n"
        f"• <b>Tiempo activo (Uptime):</b> <code>{uptime}</code>\n"
        f"• <b>Memoria del daemon:</b> <code>{norberto_ram_mb:.1f} MB</code> (CPU: <code>{cpu_percent:.1f}%</code>)\n"
        f"• <b>RAM del sistema:</b> <code>{sys_ram_used_gb:.1f} GB / {sys_ram_total_gb:.1f} GB</code> ({sys_ram_pct}%)\n"
        f"• <b>Obsidian:</b> {obsidian_status}\n"
        f"• <b>Modo de conexión:</b> Long Polling (Seguro, sin puertos expuestos)\n"
        f"• <b>Fase actual:</b> <code>Fase 1 (Gateway & Auth Guard)</code>"
    )

    await update.message.reply_text(status_text, parse_mode=ParseMode.HTML)
