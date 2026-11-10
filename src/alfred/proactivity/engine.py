"""Motor de Proactividad y Tareas Autónomas en segundo plano con APScheduler."""

import json
import logging
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Tuple
from zoneinfo import ZoneInfo

from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import Application

from alfred.config import Settings
from alfred.finance.ibkr_report import (
    FLEX_STATEMENT_FILE,
    format_ibkr_report,
    parse_flex_positions,
)
from alfred.finance.update import sync_ibkr
from alfred.gateway.formatting import (
    escape_html,
    markdown_to_telegram_html,
    split_long_message,
    strip_html_tags,
)
from alfred.llm.errors import describe_llm_error, is_billing_error
from alfred.memory.db import get_state, set_state
from alfred.memory.longterm import LongTermMemory
from alfred.memory.schedules import (
    ScheduledJob,
    add_job,
    get_job,
    list_jobs,
    set_job_enabled,
    system_job_exists,
)
from alfred.proactivity.prompts import (
    HEARTBEAT_PROMPT,
    HEVY_WORKOUT_PROMPT,
    MORNING_BRIEFING_PROMPT,
    WEEKLY_REVIEW_PROMPT,
)

logger = logging.getLogger("alfred.proactivity.engine")

# Sin LLM: sincroniza el extracto Flex y calcula el informe a partir de él
IBKR_WEEKLY_DESCRIPTION = (
    "Sincroniza Interactive Brokers (extracto Flex) y envía las que más ganan y pierden y la "
    "rentabilidad de cada activo, sin LLM."
)

# Tareas de sistema sembradas como filas editables/cancelables la primera vez que arranca Alfred.
# Quitar una de aquí la desactiva en el siguiente arranque (ver _seed_system_jobs)
SYSTEM_JOBS: List[Tuple[str, str, str, str]] = [
    ("morning_briefing", "Morning Briefing", "0 8 * * *", MORNING_BRIEFING_PROMPT),
    ("weekly_review", "Revisión Semanal", "0 19 * * sun", WEEKLY_REVIEW_PROMPT),
    ("ibkr_weekly", "Informe semanal de IBKR", "0 15 * * fri", IBKR_WEEKLY_DESCRIPTION),
]

DEFAULT_HEARTBEAT_CHECKLIST = (
    "- Eventos de Google Calendar en las próximas 2 horas que requieran preparación o desplazamiento.\n"
    "- Correos sin leer importantes que requieran respuesta o acción hoy (gmail_list_unread).\n"
    "- Tareas de Google Tasks vencidas o que vencen hoy."
)

# Datos que el heartbeat consulta siempre sin LLM: el modelo ligero tiende a responder
# [SILENT] sin mirar nada si se le deja decidir qué herramientas usar
HEARTBEAT_SOURCES: List[Tuple[str, Dict[str, Any]]] = [
    ("gcal_list_events", {"days_ahead": 1, "days_behind": 0}),
    ("gtasks_list_tasks", {}),
    ("gmail_list_unread", {"max_results": 10}),
]
# Con los datos precargados basta un puñado de lecturas: el catálogo completo (~70
# herramientas) multiplicaría los tokens de cada latido
HEARTBEAT_TOOLS: FrozenSet[str] = frozenset(
    {
        "gcal_list_events",
        "gtasks_list_tasks",
        "gmail_read_thread",
        "vault_search",
        "vault_read_note",
    }
)

# El briefing recibe sus datos en el prompt: una sola petición en vez de una por fuente
BRIEFING_SOURCES: List[Tuple[str, Dict[str, Any]]] = [
    ("gcal_list_events", {"days_ahead": 1, "days_behind": 0}),
    ("gtasks_list_tasks", {}),
    ("gmail_list_unread", {"max_results": 15}),
]
BRIEFING_TOOLS = HEARTBEAT_TOOLS
BRIEFING_INBOX_NOTES = 20

MAX_JOB_RETRIES = 3


def is_quiet_time(now: datetime, start: str, end: str) -> bool:
    """Indica si `now` cae en el horario de silencio [start, end) (admite cruzar medianoche)."""
    t, s, e = now.time(), time.fromisoformat(start), time.fromisoformat(end)
    if s <= e:
        return s <= t < e
    return t >= s or t < e


def parse_when(when: str, tz: ZoneInfo) -> Tuple[str, str]:
    """Interpreta `when` como fecha ISO 8601 (tarea única) o expresión crontab (recurrente)."""
    value = when.strip()
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        moment = None
    if moment is not None:
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=tz)
        return "once", moment.isoformat()
    try:
        CronTrigger.from_crontab(value, timezone=tz)
    except ValueError as err:
        raise ValueError(
            f"Formato de 'when' no válido ('{when}'). Usa fecha ISO 8601 "
            "(2026-11-04T09:00:00+01:00) o crontab de 5 campos (0 9 * * 1)."
        ) from err
    return "cron", value


class ProactivityEngine:
    """Planificador autónomo de Alfred: tareas programadas, recordatorios, heartbeat y Hevy."""

    def __init__(
        self,
        application: Application,
        settings: Settings,
        long_term_memory: Optional[LongTermMemory] = None,
    ) -> None:
        self.app = application
        self.settings = settings
        self.long_term_memory = long_term_memory
        self.db_path = settings.database_path
        self.tz = ZoneInfo(settings.timezone)
        self.scheduler = AsyncIOScheduler(timezone=self.tz)

    # ------------------------------------------------------------------
    # Ciclo de vida
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Siembra las tareas de sistema, registra las persistidas y arranca el planificador."""
        await self._seed_system_jobs()
        for job in await list_jobs(self.db_path):
            self._register(job)

        if self.settings.heartbeat_enabled:
            self.scheduler.add_job(
                self.run_heartbeat,
                trigger=IntervalTrigger(
                    minutes=self.settings.heartbeat_interval_minutes, timezone=self.tz
                ),
                id="heartbeat",
                name="Heartbeat",
                coalesce=True,
                replace_existing=True,
            )

        # Vigilante post-entreno: comprobación directa contra la API de Hevy (sin LLM)
        self.scheduler.add_job(
            self.run_hevy_watcher,
            trigger=CronTrigger(hour="18-22", minute="0,30", timezone=self.tz),
            id="hevy_watcher",
            name="Vigilante Post-Entreno Hevy",
            misfire_grace_time=900,
            coalesce=True,
            replace_existing=True,
        )

        self.scheduler.start()
        upcoming = self.upcoming(limit=1)
        logger.info(
            "Motor Proactivo iniciado (APScheduler). Próxima tarea: %s",
            f"{upcoming[0][0]} @ {upcoming[0][1]:%Y-%m-%d %H:%M %Z}" if upcoming else "N/A",
        )

    def stop(self) -> None:
        """Detiene el planificador si está activo."""
        if self.scheduler.running:
            logger.info("Deteniendo Motor Proactivo...")
            self.scheduler.shutdown(wait=False)

    async def _seed_system_jobs(self) -> None:
        for key, title, cron, prompt in SYSTEM_JOBS:
            if not await system_job_exists(self.db_path, key):
                await add_job(self.db_path, title, "cron", cron, prompt=prompt, system_key=key)
                logger.info("Tarea de sistema sembrada: %s (%s).", title, cron)

        # Las tareas de sistema retiradas del código no deben seguir ejecutándose desde su fila
        active_keys = {key for key, *_ in SYSTEM_JOBS}
        for job in await list_jobs(self.db_path):
            if job.system_key and job.system_key not in active_keys:
                await set_job_enabled(self.db_path, job.id, False)
                logger.info("Tarea de sistema retirada: %s.", job.title)

    def _register(self, job: ScheduledJob) -> None:
        trigger: Any
        if job.kind == "once":
            trigger = DateTrigger(run_date=datetime.fromisoformat(job.spec), timezone=self.tz)
            grace: Optional[int] = None  # Se entrega aunque llegue tarde (PC suspendido)
        else:
            trigger = CronTrigger.from_crontab(job.spec, timezone=self.tz)
            grace = 3600
        self.scheduler.add_job(
            self._run_job,
            trigger=trigger,
            args=[job.id],
            id=f"job:{job.id}",
            name=job.title,
            misfire_grace_time=grace,
            coalesce=True,
            replace_existing=True,
        )

    # ------------------------------------------------------------------
    # API de tareas (usada por las herramientas schedule_* y los botones)
    # ------------------------------------------------------------------

    def get_next_run(self, job_id: str) -> Optional[datetime]:
        """Devuelve la fecha y hora de la próxima ejecución programada para un job."""
        job = self.scheduler.get_job(job_id)
        if job and job.next_run_time:
            return job.next_run_time
        return None

    def upcoming(self, limit: int = 3) -> List[Tuple[str, datetime]]:
        """Próximas tareas programadas (título, fecha), excluidas las internas."""
        runs = [
            (j.name, j.next_run_time)
            for j in self.scheduler.get_jobs()
            if j.id.startswith("job:") and ":retry" not in j.id and j.next_run_time
        ]
        return sorted(runs, key=lambda r: r[1])[:limit]

    def describe(self, job: ScheduledJob) -> str:
        next_run = self.get_next_run(f"job:{job.id}")
        when = next_run.strftime("%d/%m %H:%M") if next_run else "sin próxima ejecución"
        recurrence = f" (cron {job.spec})" if job.kind == "cron" else ""
        return f"#{job.id} {job.title} — {when}{recurrence}"

    async def create_job(
        self,
        title: str,
        when: str,
        prompt: Optional[str] = None,
        message: Optional[str] = None,
    ) -> ScheduledJob:
        kind, spec = parse_when(when, self.tz)
        if kind == "once" and datetime.fromisoformat(spec) <= datetime.now(self.tz):
            raise ValueError("La fecha indicada ya ha pasado.")
        if not (prompt or message):
            message = title
        job = await add_job(self.db_path, title, kind, spec, prompt=prompt, message=message)
        self._register(job)
        logger.info("Tarea programada creada: #%d %s (%s %s).", job.id, title, kind, spec)
        return job

    async def list_jobs(self) -> List[ScheduledJob]:
        return await list_jobs(self.db_path)

    async def cancel_job(self, job_id: int) -> bool:
        found = await set_job_enabled(self.db_path, job_id, False)
        try:
            self.scheduler.remove_job(f"job:{job_id}")
        except JobLookupError:
            pass
        return found

    async def snooze(self, job_id: int, minutes: int) -> Optional[ScheduledJob]:
        """Reprograma un recordatorio como nueva tarea única dentro de `minutes` minutos."""
        job = await get_job(self.db_path, job_id)
        if not job:
            return None
        when = (datetime.now(self.tz) + timedelta(minutes=minutes)).isoformat(timespec="minutes")
        return await self.create_job(job.title, when, prompt=job.prompt, message=job.message)

    # ------------------------------------------------------------------
    # Ejecución
    # ------------------------------------------------------------------

    def _is_sleeping(self) -> bool:
        return bool(self.app.bot_data.get("is_sleeping", False))

    def _context(self) -> Tuple[Any, Optional[int], str]:
        orchestrator = self.app.bot_data.get("orchestrator")
        user_id = self.app.bot_data.get("allowed_user_id")
        tone = str(self.app.bot_data.get("alfred_tone", self.settings.alfred_tone))
        return orchestrator, user_id, tone

    async def _run_job(self, job_id: int, attempt: int = 0) -> Optional[str]:
        job = await get_job(self.db_path, job_id)
        if not job or not job.enabled:
            return None
        # La hibernación silencia las rutinas automáticas, no los avisos que pidió el usuario
        if job.system_key and self._is_sleeping():
            logger.info("Tarea '%s' omitida: Alfred se encuentra en modo hibernación.", job.title)
            return None

        orchestrator, user_id, tone = self._context()
        if not user_id:
            return None

        text: Optional[str] = None
        try:
            if job.message:
                await self.send_reminder(job)
                text = job.message
            elif job.system_key == "ibkr_weekly":
                text = await self.run_ibkr_report()
                await self._send_html(user_id, text)
                if orchestrator:
                    await orchestrator.record_proactive_message(
                        str(user_id), job.title, strip_html_tags(text)
                    )
            elif job.system_key == "morning_briefing":
                # El prompt guardado en la fila es el de la siembra: el actual vive en el código
                text = await self.generate_morning_briefing(str(user_id), title=job.title)
                if text:
                    await self._send_proactive_message(chat_id=user_id, text=text)
            elif orchestrator:
                text = await orchestrator.run_background_task(
                    job.prompt or job.title,
                    tone=tone,
                    deliver_session_id=str(user_id),
                    title=job.title,
                )
                if text:
                    await self._send_proactive_message(chat_id=user_id, text=text)
        except Exception as e:
            logger.error("Error en la tarea '%s' (intento %d): %s", job.title, attempt + 1, e)
            await self._notify_billing_error(e)
            if attempt < MAX_JOB_RETRIES:
                delay = 120 * (attempt + 1)
                self.scheduler.add_job(
                    self._run_job,
                    trigger=DateTrigger(
                        run_date=datetime.now(self.tz) + timedelta(seconds=delay), timezone=self.tz
                    ),
                    args=[job.id, attempt + 1],
                    id=f"job:{job.id}:retry",
                    misfire_grace_time=None,
                    replace_existing=True,
                )
            return None

        if job.kind == "once":
            await set_job_enabled(self.db_path, job.id, False)
        return text

    async def send_reminder(self, job: ScheduledJob) -> None:
        """Envía un recordatorio literal con botones de Hecho / Posponer."""
        _, user_id, _ = self._context()
        orchestrator = self.app.bot_data.get("orchestrator")
        body = f"⏰ <b>{escape_html(job.title)}</b>"
        if job.message and job.message.strip() != job.title.strip():
            body += f"\n{escape_html(job.message)}"
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ Hecho", callback_data=f"rem_done:{job.id}"),
                    InlineKeyboardButton("⏰ +1h", callback_data=f"rem_snooze:{job.id}:60"),
                    InlineKeyboardButton("🌅 Mañana", callback_data=f"rem_snooze:{job.id}:1440"),
                ]
            ]
        )
        await self.app.bot.send_message(
            chat_id=user_id, text=body, parse_mode=ParseMode.HTML, reply_markup=keyboard
        )
        if orchestrator and user_id:
            await orchestrator.record_proactive_message(
                str(user_id), job.title, f"⏰ Recordatorio enviado: {job.message or job.title}"
            )

    async def _send_proactive_message(self, chat_id: int, text: str) -> None:
        """Envía un mensaje proactivo al usuario formateado en HTML nativo con fallback seguro."""
        raw_chunks = split_long_message(text, max_length=3500)
        for raw_chunk in raw_chunks:
            chunk = markdown_to_telegram_html(raw_chunk)
            try:
                await self.app.bot.send_message(
                    chat_id=chat_id,
                    text=chunk,
                    parse_mode=ParseMode.HTML,
                )
            except Exception as err:
                logger.warning("Error enviando HTML proactivo (%s). Fallback a texto limpio.", err)
                try:
                    clean_text = strip_html_tags(chunk)
                    await self.app.bot.send_message(
                        chat_id=chat_id,
                        text=clean_text,
                        parse_mode=None,
                    )
                except Exception as critical_err:
                    logger.error("Error crítico enviando mensaje proactivo: %s", critical_err)

    async def _notify_billing_error(self, error: Exception) -> None:
        """Avisa, como mucho una vez al día, de que la API se ha quedado sin saldo.

        Sin este aviso, las tareas de fondo fallarían en silencio hasta que el usuario
        escribiese algo.
        """
        if not is_billing_error(str(error)):
            return
        _, user_id, _ = self._context()
        today = f"{datetime.now(self.tz):%Y-%m-%d}"
        if not user_id or await get_state(self.db_path, "billing_alert_day") == today:
            return
        message = describe_llm_error(error, self.tz)
        try:
            await self.app.bot.send_message(chat_id=user_id, text=message)
        except Exception as err:
            logger.warning("No se pudo avisar del saldo agotado: %s", err)
            return
        await set_state(self.db_path, "billing_alert_day", today)

    async def run_ibkr_report(self) -> str:
        """Descarga el extracto Flex de IBKR y devuelve el informe de rentabilidad (HTML)."""
        mcp_manager = self.app.bot_data.get("mcp_manager")
        error = await sync_ibkr(mcp_manager) if mcp_manager else "herramientas MCP no disponibles"
        path = self.settings.vault_path / self.settings.finance_extracts_dir / FLEX_STATEMENT_FILE
        try:
            report = parse_flex_positions(path)
        except (OSError, ValueError) as err:
            reason = escape_html(error or str(err))
            return f"📈 <b>Interactive Brokers</b>\n⚠️ No he podido preparar el informe: {reason}"
        return format_ibkr_report(report, sync_error=error)

    async def _send_html(self, chat_id: int, text: str) -> None:
        """Envía HTML ya formateado (sin pasar por Markdown), en trozos por líneas si es largo."""
        chunk = ""
        for line in text.splitlines():
            if chunk and len(chunk) + len(line) + 1 > 3500:
                await self.app.bot.send_message(
                    chat_id=chat_id, text=chunk, parse_mode=ParseMode.HTML
                )
                chunk = ""
            chunk = f"{chunk}\n{line}" if chunk else line
        if chunk:
            await self.app.bot.send_message(chat_id=chat_id, text=chunk, parse_mode=ParseMode.HTML)

    def _inbox_listing(self) -> str:
        """Notas más recientes del inbox del vault (nombre y fecha), leídas del disco."""
        inbox = self.settings.vault_path / Path(self.settings.capture_note_template).parent
        if not inbox.is_dir():
            return "(no se encuentra la carpeta de inbox)"
        notes = sorted(inbox.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
        lines = [
            f"- {note.stem} (modificada {datetime.fromtimestamp(note.stat().st_mtime, self.tz):%d/%m %H:%M})"
            for note in notes[:BRIEFING_INBOX_NOTES]
        ]
        return "\n".join(lines) or "(inbox vacío)"

    async def generate_morning_briefing(
        self, deliver_session_id: Optional[str], title: str = "Morning Briefing"
    ) -> Optional[str]:
        """Briefing con los datos precargados: una sola petición al LLM en el caso normal."""
        orchestrator, _, tone = self._context()
        if not orchestrator:
            return None
        data = await orchestrator.collect_tool_context(BRIEFING_SOURCES)
        inbox = orchestrator.external_block("vault_inbox", self._inbox_listing())
        return await orchestrator.run_background_task(
            MORNING_BRIEFING_PROMPT.format(data="\n\n".join(b for b in (data, inbox) if b)),
            tone=tone,
            deliver_session_id=deliver_session_id,
            title=title,
            include_tools=BRIEFING_TOOLS,
        )

    def _in_unsolicited_window(self, now: datetime) -> bool:
        """Horario en el que se permiten avisos no solicitados (heartbeat, Hevy)."""
        return not is_quiet_time(
            now, self.settings.quiet_hours_start, self.settings.quiet_hours_end
        )

    async def run_heartbeat(self) -> Optional[str]:
        """Revisa la checklist del usuario y solo escribe si hay algo accionable."""
        orchestrator, user_id, tone = self._context()
        if self._is_sleeping() or not orchestrator or not user_id:
            return None
        now = datetime.now(self.tz)
        in_hours = self.settings.heartbeat_start_hour <= now.hour < self.settings.heartbeat_end_hour
        if not in_hours or not self._in_unsolicited_window(now):
            return None

        checklist = self.long_term_memory.read_heartbeat() if self.long_term_memory else ""
        recent: List[str] = json.loads(await get_state(self.db_path, "heartbeat_recent") or "[]")
        try:
            data = await orchestrator.collect_tool_context(HEARTBEAT_SOURCES)
            prompt = HEARTBEAT_PROMPT.format(
                now=f"{now:%d/%m/%Y %H:%M}",
                data=data or "(sin datos)",
                checklist=checklist.strip() or DEFAULT_HEARTBEAT_CHECKLIST,
                recent="\n".join(f"- {r}" for r in recent) or "(ninguno)",
            )
            text = await orchestrator.run_background_task(
                prompt,
                tone=tone,
                deliver_session_id=str(user_id),
                title="Heartbeat",
                light=True,
                include_tools=HEARTBEAT_TOOLS,
            )
        except Exception as e:
            logger.warning("Error silencioso en heartbeat: %s", e)
            await self._notify_billing_error(e)
            return None
        if not text:
            return None

        await self._send_proactive_message(chat_id=user_id, text=text)
        recent = (recent + [f"{now:%d/%m %H:%M} {text[:200]}"])[-3:]
        await set_state(self.db_path, "heartbeat_recent", json.dumps(recent, ensure_ascii=False))
        return text

    async def run_hevy_watcher(self) -> Optional[str]:
        """Detecta entrenos nuevos de hoy en Hevy sin LLM; solo los resume si hay novedad."""
        orchestrator, user_id, tone = self._context()
        mcp_manager = self.app.bot_data.get("mcp_manager")
        if self._is_sleeping() or not orchestrator or not user_id or not mcp_manager:
            return None
        now = datetime.now(self.tz)
        if not self._in_unsolicited_window(now):
            return None

        try:
            raw = await mcp_manager.call_tool("hevy_check_new_workouts", {"limit": 5})
            data = json.loads(raw)
        except Exception as e:
            logger.debug("Hevy watcher: comprobación no disponible (%s).", e)
            return None
        if not data.get("has_new_workouts"):
            return None

        today = now.strftime("%Y-%m-%d")
        notified: List[str] = json.loads(await get_state(self.db_path, "hevy_notified") or "[]")
        fresh = [
            w
            for w in data.get("new_workouts", [])
            if w.get("date") == today and f"{w.get('start_time')}|{w.get('title')}" not in notified
        ]
        if not fresh:
            return None

        workouts = ", ".join(f"{w.get('title')} ({w.get('start_time')})" for w in fresh)
        try:
            text = await orchestrator.run_background_task(
                HEVY_WORKOUT_PROMPT.format(workouts=workouts),
                tone=tone,
                deliver_session_id=str(user_id),
                title="Entreno en Hevy",
            )
        except Exception as e:
            logger.warning("Error silencioso en hevy_watcher: %s", e)
            return None

        notified = (notified + [f"{w.get('start_time')}|{w.get('title')}" for w in fresh])[-50:]
        await set_state(self.db_path, "hevy_notified", json.dumps(notified, ensure_ascii=False))
        if text:
            await self._send_proactive_message(chat_id=user_id, text=text)
            logger.info("Hevy watcher: notificación de entrenamiento enviada.")
        return text
