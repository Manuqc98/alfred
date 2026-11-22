"""Motor de Proactividad y Tareas Autónomas en segundo plano con APScheduler."""

import asyncio
import json
import logging
import re
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, FrozenSet, List, Optional, Tuple
from zoneinfo import ZoneInfo

import httpx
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
from alfred.gym.plan import next_monday
from alfred.health.summary import night_summary, week_summary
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
from alfred.proactivity.briefing_data import (
    assemble_morning_briefing,
    assemble_weekly_review,
    fetch_forecast,
    format_casa_y_dia,
    format_day_events,
    format_forecast,
    format_range_events,
    format_today_tasks,
    format_tradeando_line,
    format_weekly_tasks,
    parse_calendar_events,
    parse_llm_json,
    parse_tasks,
    parse_unread_emails,
    serialize_emails_for_llm,
    validate_email_picks,
)
from alfred.proactivity.due_dates import (
    DONE,
    describe_due,
    key_token,
    parse_due_dates,
    pending_threshold,
    prune_state,
)
from alfred.proactivity.heartbeat import (
    HEARTBEAT_SEEN_IDS_KEY,
    filter_unseen_emails,
    format_heartbeat_email_alert,
    load_seen_ids,
    parse_heartbeat_email_response,
    update_seen_ids,
)
from alfred.proactivity.hevy_week import (
    exercises_sql,
    format_hevy_weekly_report,
    format_new_records,
    format_week_workouts,
    parse_sql_rows,
    plan_summary,
    week_folders,
    week_routines,
    workouts_sql,
)
from alfred.proactivity.prompts import (
    HEARTBEAT_EMAIL_JSON_PROMPT,
    HEARTBEAT_PROMPT,
    HEVY_WEEKLY_PROMPT,
    IMPORTANT_EMAILS,
    MORNING_BRIEFING_PROMPT,
    WEEKLY_REVIEW_HEALTH,
    WEEKLY_REVIEW_PROMPT,
)
from alfred.proactivity.sm1_odds import HTTP_TIMEOUT_SECONDS as SM1_ODDS_TIMEOUT
from alfred.proactivity.sm1_odds import TICK_MINUTES as SM1_ODDS_TICK_MINUTES
from alfred.proactivity.sm1_odds import check_sm1_odds, mark_sent
from alfred.proactivity.sm1_odds import is_enabled as sm1_odds_enabled
from alfred.proactivity.sm1_odds import needs_network as sm1_odds_needs_network
from alfred.proactivity.termo_showers import (
    briefing_note,
    first_matching_event,
    handled_today,
    off_briefing_note,
    off_night_warning,
    parse_keywords,
    showers_to_skip,
)
from alfred.system.pc_watch import advance_state, collect_problems, load_pc_watch_config

logger = logging.getLogger("alfred.proactivity.engine")

# Sin LLM: sincroniza el extracto Flex y calcula el informe a partir de él
IBKR_WEEKLY_DESCRIPTION = (
    "Sincroniza Interactive Brokers (extracto Flex) y envía las que más ganan y pierden y la "
    "rentabilidad de cada activo, sin LLM."
)

HEVY_WEEKLY_DESCRIPTION = (
    "Importa los entrenos de Hevy, construye sesiones y récords en código con análisis breve de "
    "IA, borra las rutinas de las carpetas «Semana …» y planifica la semana siguiente (ADR-022)."
)

# Tareas de sistema sembradas como filas editables/cancelables la primera vez que arranca Alfred.
# Quitar una de aquí la desactiva en el siguiente arranque (ver _seed_system_jobs)
SYSTEM_JOBS: List[Tuple[str, str, str, str]] = [
    ("morning_briefing", "Morning Briefing", "0 8 * * *", MORNING_BRIEFING_PROMPT),
    ("weekly_review", "Revisión Semanal", "0 19 * * sun", WEEKLY_REVIEW_PROMPT),
    ("ibkr_weekly", "Informe semanal de IBKR", "0 15 * * fri", IBKR_WEEKLY_DESCRIPTION),
    ("hevy_weekly", "Revisión semanal de Hevy", "0 10 * * fri", HEVY_WEEKLY_DESCRIPTION),
]

DEFAULT_HEARTBEAT_CHECKLIST = (
    "- Correos sin leer importantes que requieran respuesta o acción hoy (gmail_list_unread)."
)

# Datos que el heartbeat consulta siempre sin LLM: el modelo ligero tiende a responder
# [SILENT] sin mirar nada si se le deja decidir qué herramientas usar. Sin calendario ni
# Google Tasks: Google ya avisa de sus eventos y tareas, y el briefing los resume
HEARTBEAT_SOURCES: List[Tuple[str, Dict[str, Any]]] = [
    ("gmail_list_unread", {"max_results": 10}),
]
# Solo para checklists personalizadas (no de correo): el caso de correo usa JSON estricto sin tools
HEARTBEAT_TOOLS: FrozenSet[str] = frozenset(
    {"gmail_read_thread", "vault_search", "vault_read_note"}
)

# El briefing precarga sus datos en código y solo pide al LLM JSON de correos + enfoque (ADR-024)
BRIEFING_SOURCES: List[Tuple[str, Dict[str, Any]]] = [
    ("gcal_list_events", {"days_ahead": 1, "days_behind": 0}),
    ("gtasks_list_tasks", {}),
    ("gmail_list_unread", {"max_results": 15}),
]
BRIEFING_INBOX_NOTES = 20
# Datos de Tradeando para el briefing: se añaden solo si su servidor MCP está conectado
TRADEANDO_TODAY_TOOL = "tradeando_today"

MAX_JOB_RETRIES = 3

# Vigilante del termo (wiz-termo-pvpc): reenvía sus alertas sin LLM. El demonio solo genera
# alertas por errores, así que el funcionamiento normal no envía nada
TERMO_STATUS_TOOL = "termo_estado"
# En la primera revisión (sin último id guardado) no se reenvían alertas más antiguas
TERMO_FIRST_RUN_MAX_AGE = timedelta(hours=24)
TERMO_OFF_WARNED_STATE = "termo_off_warned_date"

# Duchas tras un vóley o gimnasio del calendario (ADR-020): se revisa antes del briefing y otra
# vez antes del mediodía, cuando empieza a calentar para la ducha de la noche. Solo se omite una
# vez al día, así que si el usuario la recupera, no se vuelve a quitar
TERMO_SHOWERS_HOURS = "7,11"
TERMO_SHOWERS_MINUTE = 45
TERMO_PLAN_TOOL = "termo_plan"
TERMO_SHOWER_TOOL = "termo_ducha"
TERMO_SKIP_STATE = "termo_skipped_showers"

# Vigilante del bot de alertas de Tradeando (tradeando-bot): sin LLM. Su servidor MCP decide si
# el bot debería estar en marcha (días laborables, en sesión) y marca `health.alert` si no arrancó,
# se cayó o se quedó sin datos
TRADEANDO_STATUS_TOOL = "tradeando_status"

# Vencimientos (VENCIMIENTOS.md): avisos con antelación sin LLM. Estado: umbral ya avisado de
# cada vencimiento
DUE_DATES_STATE_KEY = "due_dates_notified"

# Vigilante del PC (config/pc_watch.yaml): sin LLM. Estado: incidencias vistas una vez
# (`pending`) y ya avisadas (`active`), cada una con su título
PC_WATCH_STATE_KEY = "pc_watch_state"

# Cuotas de la SM1 (ADR-021): sin LLM. Estado: calendario de la RFEVB, jornada vigilada, casas
# ya avisadas, última revisión, nombres de los partidos y último problema avisado
SM1_ODDS_STATE_KEY = "sm1_odds_watch"
# Tope de una revisión completa, además del timeout de cada petición
SM1_ODDS_DEADLINE_SECONDS = 120


_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)


def checklist_only_email(checklist: str) -> bool:
    """Si todos los puntos de la checklist del heartbeat son de correo (citan gmail_list_unread)."""
    items = [
        line
        for line in _HTML_COMMENT.sub("", checklist).splitlines()
        if line.lstrip().startswith(("-", "*"))
    ]
    return bool(items) and all("gmail_list_unread" in item for item in items)


def no_unread_email(data: str) -> bool:
    """Si gmail_list_unread, la única fuente del heartbeat, respondió sin correos.

    Ante cualquier duda (un error, otro formato u otra fuente en los datos) devuelve False y el
    heartbeat consulta al LLM como siempre.
    """
    start, end = data.find("{"), data.rfind("}")
    if start < 0:
        return False
    try:
        result = json.loads(data[start : end + 1])
    except ValueError:
        return False
    return isinstance(result, dict) and result.get("count") == 0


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

        if self.settings.termo_watch_interval_minutes > 0:
            self.scheduler.add_job(
                self.run_termo_watch,
                trigger=IntervalTrigger(
                    minutes=self.settings.termo_watch_interval_minutes, timezone=self.tz
                ),
                id="termo_watch",
                name="Vigilante del termo",
                coalesce=True,
                replace_existing=True,
            )

        if parse_keywords(self.settings.termo_skip_shower_keywords):
            self.scheduler.add_job(
                self.run_termo_showers,
                trigger=CronTrigger(
                    hour=TERMO_SHOWERS_HOURS, minute=TERMO_SHOWERS_MINUTE, timezone=self.tz
                ),
                id="termo_showers",
                name="Duchas del termo",
                coalesce=True,
                replace_existing=True,
            )

        if self.settings.tradeando_watch_interval_minutes > 0:
            self.scheduler.add_job(
                self.run_tradeando_watch,
                trigger=IntervalTrigger(
                    minutes=self.settings.tradeando_watch_interval_minutes, timezone=self.tz
                ),
                id="tradeando_watch",
                name="Vigilante del bot de Tradeando",
                coalesce=True,
                replace_existing=True,
            )

        if self.settings.due_dates_interval_minutes > 0:
            self.scheduler.add_job(
                self.run_due_dates_check,
                trigger=IntervalTrigger(
                    minutes=self.settings.due_dates_interval_minutes, timezone=self.tz
                ),
                id="due_dates",
                name="Vencimientos",
                coalesce=True,
                replace_existing=True,
            )

        if self.settings.pc_watch_interval_minutes > 0:
            self.scheduler.add_job(
                self.run_pc_watch,
                trigger=IntervalTrigger(
                    minutes=self.settings.pc_watch_interval_minutes, timezone=self.tz
                ),
                id="pc_watch",
                name="Vigilante del PC",
                coalesce=True,
                replace_existing=True,
            )

        if sm1_odds_enabled(self.settings):
            self.scheduler.add_job(
                self.run_sm1_odds_watch,
                trigger=IntervalTrigger(minutes=SM1_ODDS_TICK_MINUTES, timezone=self.tz),
                id="sm1_odds_watch",
                name="Cuotas de la SM1",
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
            elif job.system_key == "hevy_weekly":
                text = await self.run_hevy_weekly()
                await self._send_proactive_message(chat_id=user_id, text=text)
                if orchestrator:
                    await orchestrator.record_proactive_message(str(user_id), job.title, text)
                await self.plan_next_gym_week(user_id)
            elif job.system_key == "ibkr_weekly":
                text = await self.run_ibkr_report()
                await self._send_html(user_id, text)
                if orchestrator:
                    await orchestrator.record_proactive_message(
                        str(user_id), job.title, strip_html_tags(text)
                    )
            elif job.system_key == "weekly_review":
                text = await self.generate_weekly_review(str(user_id), title=job.title)
                if text:
                    await self._send_proactive_message(chat_id=user_id, text=text)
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

    async def _send_proactive_message(self, chat_id: int, text: str) -> bool:
        """Envía un mensaje proactivo al usuario formateado en HTML nativo con fallback seguro."""
        raw_chunks = split_long_message(text, max_length=3500)
        ok = True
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
                    ok = False
        return ok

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

    def _inbox_listing(
        self, *, since_days: Optional[int] = None, now: Optional[datetime] = None
    ) -> str:
        """Notas más recientes del inbox del vault (nombre y fecha), leídas del disco."""
        inbox = self.settings.vault_path / Path(self.settings.capture_note_template).parent
        if not inbox.is_dir():
            return "(no se encuentra la carpeta de inbox)"
        notes = sorted(inbox.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
        if since_days is not None:
            ref = now or datetime.now(self.tz)
            cutoff = (ref - timedelta(days=since_days)).timestamp()
            notes = [note for note in notes if note.stat().st_mtime >= cutoff]
        lines = [
            f"- {note.stem} (modificada {datetime.fromtimestamp(note.stat().st_mtime, self.tz):%d/%m %H:%M})"
            for note in notes[:BRIEFING_INBOX_NOTES]
        ]
        if since_days is not None:
            return "\n".join(lines) or "- Sin notas nuevas esta semana."
        return "\n".join(lines) or "(inbox vacío)"

    @staticmethod
    def _result_text(results: List[Any], name: str) -> Optional[str]:
        """Devuelve el contenido del primer ToolResult no erróneo con ese nombre, o None."""
        for item in results:
            if getattr(item, "name", None) == name:
                return (
                    None if getattr(item, "is_error", False) else str(getattr(item, "content", ""))
                )
        return None

    async def generate_morning_briefing(
        self,
        deliver_session_id: Optional[str],
        title: str = "Morning Briefing",
        now: Optional[datetime] = None,
    ) -> Optional[str]:
        """Briefing híbrido (ADR-024): bloques factuales en código + JSON estricto para correos y enfoque."""
        orchestrator, _, tone = self._context()
        if not orchestrator:
            return None
        now = now or datetime.now(self.tz)
        today = now.date()
        available = self._mcp_tool_names()
        sources = self._briefing_sources(now, available)
        results = await orchestrator.collect_tool_results(sources)

        events = parse_calendar_events(self._result_text(results, "gcal_list_events"))
        tasks = parse_tasks(self._result_text(results, "gtasks_list_tasks"))
        emails = parse_unread_emails(self._result_text(results, "gmail_list_unread"))
        gmail_error = emails is None

        asked_tradeando = any(name == TRADEANDO_TODAY_TOOL for name, _ in sources)
        tradeando_raw: Optional[str] = None
        if asked_tradeando:
            tradeando_raw = self._result_text(results, TRADEANDO_TODAY_TOOL) or ""

        events_section = format_day_events(events, today, self.tz)
        tomorrow_section = format_day_events(
            events, today + timedelta(days=1), self.tz, empty_text="Sin eventos mañana."
        )
        task_lines = format_today_tasks(tasks, today)
        forecast = await self._forecast_text(now)
        termo_off = await self._termo_off_note(available)
        termo_line = termo_off or briefing_note(
            await get_state(self.db_path, TERMO_SKIP_STATE), today
        )
        has_tradeando_today = TRADEANDO_TODAY_TOOL in available and now.weekday() < 5
        tradeando_line = format_tradeando_line(tradeando_raw, has_session_today=has_tradeando_today)
        casa_section = format_casa_y_dia(forecast, termo_line, tradeando_line)

        agenda_context = f"Hoy:\n{events_section}"
        if task_lines:
            agenda_context += "\nTareas hoy/vencidas:\n" + "\n".join(task_lines)
        agenda_context += f"\nMañana:\n{tomorrow_section}"

        llm_blocks = [
            orchestrator.external_block("agenda_y_tareas", agenda_context),
            orchestrator.external_block(
                "gmail_list_unread",
                serialize_emails_for_llm(emails) if emails else "(sin correos sin leer)",
            ),
            orchestrator.external_block("vault_inbox", self._inbox_listing()),
        ]
        if forecast:
            llm_blocks.append(orchestrator.external_block("open_meteo", forecast))
        health = await self._health_block(night_summary, today)
        if health:
            llm_blocks.append(health)

        email_picks = []
        focus_text: Optional[str] = None
        try:
            raw_json = await orchestrator.run_background_task(
                MORNING_BRIEFING_PROMPT.format(
                    data="\n\n".join(b for b in llm_blocks if b),
                    important_emails=IMPORTANT_EMAILS,
                ),
                tone=tone,
                deliver_session_id=None,
                title=title,
                include_tools=frozenset(),
                response_mime_type="application/json",
            )
            parsed = parse_llm_json(raw_json)
            if parsed is not None:
                if emails:
                    email_picks = validate_email_picks(parsed.get("correos_importantes"), emails)
                raw_focus = parsed.get("enfoque")
                if isinstance(raw_focus, str) and raw_focus.strip():
                    focus_text = raw_focus.strip()
            else:
                logger.warning(
                    "Morning Briefing: respuesta JSON no válida; se entregan los bloques factuales."
                )
        except Exception as err:
            logger.warning("Morning Briefing: enfoque con IA fallido (%s).", type(err).__name__)
            await self._notify_billing_error(err)
            focus_text = (
                f"⚠️ No he podido generar el enfoque con IA "
                f"({describe_llm_error(err, self.tz) or type(err).__name__})."
            )

        text = assemble_morning_briefing(
            today,
            events_section=events_section,
            task_lines=task_lines,
            email_picks=email_picks,
            gmail_error=gmail_error,
            focus_text=focus_text,
            casa_section=casa_section,
        )
        if deliver_session_id:
            await orchestrator.record_proactive_message(deliver_session_id, title, text)
        return text

    def _mcp_tool_names(self) -> FrozenSet[str]:
        mcp_manager = self.app.bot_data.get("mcp_manager")
        return (
            frozenset(tool.name for tool in mcp_manager.get_tools()) if mcp_manager else frozenset()
        )

    @staticmethod
    def _briefing_sources(
        now: datetime, available: FrozenSet[str]
    ) -> List[Tuple[str, Dict[str, Any]]]:
        """Fuentes fijas más la sesión de ayer de Tradeando, si está conectado y fue laborable."""
        yesterday = now.date() - timedelta(days=1)
        if yesterday.weekday() < 5 and TRADEANDO_TODAY_TOOL in available:
            return BRIEFING_SOURCES + [(TRADEANDO_TODAY_TOOL, {"fecha": yesterday.isoformat()})]
        return list(BRIEFING_SOURCES)

    @staticmethod
    def _weekly_review_sources(week_start: date) -> List[Tuple[str, Dict[str, Any]]]:
        """Fuentes precargadas de la Revisión Semanal del domingo (sin dejarlo al LLM)."""
        return [
            ("hevy_query_sql", {"sql_query": workouts_sql(week_start)}),
            ("gcal_list_events", {"days_behind": 7, "days_ahead": 7}),
            ("gtasks_list_tasks", {"show_completed": True, "max_results": 50}),
        ]

    async def generate_weekly_review(
        self,
        deliver_session_id: Optional[str],
        title: str = "Revisión Semanal",
        now: Optional[datetime] = None,
    ) -> Optional[str]:
        """Revisión del domingo híbrida (ADR-024): hechos precargados en código + 3 focos de IA."""
        orchestrator, _, tone = self._context()
        if not orchestrator:
            return None
        now = now or datetime.now(self.tz)
        today = now.date()
        week_start = today - timedelta(days=6)
        results = await orchestrator.collect_tool_results(self._weekly_review_sources(week_start))

        workouts_rows = parse_sql_rows(self._result_text(results, "hevy_query_sql"))
        workouts_section = format_week_workouts(
            workouts_rows, empty_text="Sin entrenamientos registrados en los últimos 7 días."
        )
        events = parse_calendar_events(self._result_text(results, "gcal_list_events"))
        past_events = format_range_events(
            events, week_start, today, self.tz, empty_text="Sin eventos registrados esta semana."
        )
        next_events = format_range_events(
            events,
            today + timedelta(days=1),
            today + timedelta(days=7),
            self.tz,
            empty_text="Sin eventos programados la próxima semana.",
        )
        tasks_section = format_weekly_tasks(
            parse_tasks(self._result_text(results, "gtasks_list_tasks")),
            week_start,
            today,
            self.tz,
        )
        inbox_section = self._inbox_listing(since_days=7, now=now)

        summary_for_llm = (
            f"Entrenos (últimos 7 días):\n{workouts_section}\n\n"
            f"Agenda esta semana:\n{past_events}\n\n"
            f"Agenda próxima semana:\n{next_events}\n\n"
            f"Tareas:\n{tasks_section}\n\n"
            f"Inbox de la semana:\n{inbox_section}"
        )
        prompt = WEEKLY_REVIEW_PROMPT.format(
            data=orchestrator.external_block("resumen_semanal", summary_for_llm)
        )
        health = await self._health_block(week_summary, today)
        if health:
            prompt += WEEKLY_REVIEW_HEALTH.format(data=health)

        focuses: Optional[str] = None
        try:
            focuses = await orchestrator.run_background_task(
                prompt,
                tone=tone,
                deliver_session_id=None,
                title=title,
                include_tools=frozenset(),
            )
        except Exception as err:
            logger.warning("Revisión Semanal: focos con IA fallidos (%s).", type(err).__name__)
            await self._notify_billing_error(err)
            focuses = (
                f"⚠️ No he podido generar los focos con IA "
                f"({describe_llm_error(err, self.tz) or type(err).__name__})."
            )

        text = assemble_weekly_review(
            week_start,
            today,
            workouts_section=workouts_section,
            past_events_section=past_events,
            next_events_section=next_events,
            tasks_section=tasks_section,
            inbox_section=inbox_section,
            focuses_text=focuses,
        )
        if deliver_session_id:
            await orchestrator.record_proactive_message(deliver_session_id, title, text)
        return text

    async def _health_block(
        self, summary: Callable[[Path, date, ZoneInfo], Awaitable[Optional[str]]], day: date
    ) -> Optional[str]:
        """Resumen del reloj enmascarado y encapsulado, o None si no hay datos."""
        orchestrator = self.app.bot_data.get("orchestrator")
        try:
            text = await summary(self.db_path, day, self.tz)
        except Exception as err:
            logger.warning("Salud: resumen no disponible (%s).", type(err).__name__)
            return None
        return orchestrator.external_block("salud", text) if text and orchestrator else None

    async def _forecast_text(self, now: datetime) -> Optional[str]:
        """Previsión de hoy y mañana (Open-Meteo), o None si no hay coordenadas o falla."""
        latitude, longitude = self.settings.weather_latitude, self.settings.weather_longitude
        if latitude is None or longitude is None:
            return None
        try:
            data = await fetch_forecast(latitude, longitude, self.settings.timezone)
            return format_forecast(data, now.date())
        except Exception as err:
            # Solo el tipo: el mensaje de httpx lleva la URL, con las coordenadas
            logger.warning("Briefing: previsión del tiempo no disponible (%s).", type(err).__name__)
            return None

    def _in_unsolicited_window(self, now: datetime) -> bool:
        """Horario en el que se permiten avisos no solicitados (heartbeat, Hevy)."""
        return not is_quiet_time(
            now, self.settings.quiet_hours_start, self.settings.quiet_hours_end
        )

    async def run_heartbeat(self, now: Optional[datetime] = None) -> Optional[str]:
        """Revisa la checklist del usuario con deduplicación determinista por ID de correo (ADR-024)."""
        orchestrator, user_id, tone = self._context()
        if self._is_sleeping() or not orchestrator or not user_id:
            return None
        now = now or datetime.now(self.tz)
        in_hours = self.settings.heartbeat_start_hour <= now.hour < self.settings.heartbeat_end_hour
        if not in_hours or not self._in_unsolicited_window(now):
            return None

        checklist = (
            self.long_term_memory.read_heartbeat() if self.long_term_memory else ""
        ).strip() or DEFAULT_HEARTBEAT_CHECKLIST
        recent: List[str] = json.loads(await get_state(self.db_path, "heartbeat_recent") or "[]")
        seen_ids = load_seen_ids(await get_state(self.db_path, HEARTBEAT_SEEN_IDS_KEY))

        try:
            results = await orchestrator.collect_tool_results(HEARTBEAT_SOURCES)
            gmail_raw = self._result_text(results, "gmail_list_unread")
            emails = parse_unread_emails(gmail_raw)
            unseen = filter_unseen_emails(emails, seen_ids) if emails is not None else None

            if checklist_only_email(checklist):
                if emails is None:
                    logger.warning(
                        "Heartbeat: Gmail no devolvió una lista válida de correos; se omite el latido."
                    )
                    return None
                if not emails:
                    logger.info("Heartbeat: no hay correos sin leer, no se consulta al LLM.")
                    return None
                if not unseen:
                    logger.info(
                        "Heartbeat: %d correo(s) sin leer ya evaluado(s), no se consulta al LLM.",
                        len(emails),
                    )
                    refreshed = update_seen_ids(seen_ids, [e.uid for e in emails])
                    if refreshed != seen_ids:
                        await set_state(
                            self.db_path,
                            HEARTBEAT_SEEN_IDS_KEY,
                            json.dumps(refreshed, ensure_ascii=False),
                        )
                    return None

                prompt = HEARTBEAT_EMAIL_JSON_PROMPT.format(
                    now=f"{now:%d/%m/%Y %H:%M}",
                    data=orchestrator.external_block(
                        "gmail_list_unread", serialize_emails_for_llm(unseen)
                    ),
                    important_emails=IMPORTANT_EMAILS,
                )
                raw_json = await orchestrator.run_background_task(
                    prompt,
                    tone=tone,
                    deliver_session_id=None,
                    title="Heartbeat",
                    light=True,
                    include_tools=frozenset(),
                    response_mime_type="application/json",
                )
                picked = parse_heartbeat_email_response(raw_json, unseen)
                if picked is None:
                    logger.warning(
                        "Heartbeat: respuesta JSON no válida; se reevaluarán los correos en el siguiente latido."
                    )
                    return None
                updated_seen = update_seen_ids(seen_ids, [e.uid for e in emails])
                alert_text = format_heartbeat_email_alert(picked)
                if not alert_text:
                    await set_state(
                        self.db_path,
                        HEARTBEAT_SEEN_IDS_KEY,
                        json.dumps(updated_seen, ensure_ascii=False),
                    )
                    return None
                if not await self._send_proactive_message(chat_id=user_id, text=alert_text):
                    return None
                await orchestrator.record_proactive_message(str(user_id), "Heartbeat", alert_text)
                await set_state(
                    self.db_path,
                    HEARTBEAT_SEEN_IDS_KEY,
                    json.dumps(updated_seen, ensure_ascii=False),
                )
                recent = (recent + [f"{now:%d/%m %H:%M} {alert_text[:200]}"])[-3:]
                await set_state(
                    self.db_path, "heartbeat_recent", json.dumps(recent, ensure_ascii=False)
                )
                return alert_text

            # Checklist personalizada con puntos distintos al correo: se filtra lo ya visto
            if unseen is not None:
                email_block = orchestrator.external_block(
                    "gmail_list_unread",
                    serialize_emails_for_llm(unseen) if unseen else "(sin correos sin leer nuevos)",
                )
            else:
                email_block = gmail_raw or "(sin datos)"
            prompt = HEARTBEAT_PROMPT.format(
                now=f"{now:%d/%m/%Y %H:%M}",
                data=email_block,
                checklist=checklist,
                recent="\n".join(f"- {r}" for r in recent) or "(ninguno)",
                important_emails=IMPORTANT_EMAILS,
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

        if emails:
            updated_seen = update_seen_ids(seen_ids, [e.uid for e in emails])
            await set_state(
                self.db_path, HEARTBEAT_SEEN_IDS_KEY, json.dumps(updated_seen, ensure_ascii=False)
            )
        if not text:
            return None

        await self._send_proactive_message(chat_id=user_id, text=text)
        recent = (recent + [f"{now:%d/%m %H:%M} {text[:200]}"])[-3:]
        await set_state(self.db_path, "heartbeat_recent", json.dumps(recent, ensure_ascii=False))
        return text

    async def run_termo_showers(self, now: Optional[datetime] = None) -> List[str]:
        """Con un vóley o gimnasio hoy, omite en el termo todas las duchas menos la de la mañana.

        Sin LLM (ADR-020).

        Devuelve las horas omitidas. Ante cualquier fallo no omite nada: el termo calienta como
        siempre, que es lo seguro.
        """
        mcp_manager = self.app.bot_data.get("mcp_manager")
        keywords = parse_keywords(self.settings.termo_skip_shower_keywords)
        needed = {"gcal_list_events", TERMO_PLAN_TOOL, TERMO_SHOWER_TOOL}
        if not keywords or self._is_sleeping() or not needed <= self._mcp_tool_names():
            return []
        now = now or datetime.now(self.tz)
        today = now.date()
        if handled_today(await get_state(self.db_path, TERMO_SKIP_STATE), today):
            return []
        skipped: List[str] = []
        event = keyword = ""
        try:
            events = await mcp_manager.call_tool(
                "gcal_list_events", {"days_ahead": 0, "days_behind": 0}
            )
            found = first_matching_event(events, today, self.tz, keywords)
            if not found:
                return []
            event, keyword = f"{found[0]:%H:%M}", found[1]
            plan = await mcp_manager.call_tool(TERMO_PLAN_TOOL, {"fecha": today.isoformat()})
            hours = [h for h in showers_to_skip(plan, today) if h > f"{now:%H:%M}"]
            for hour in hours:
                raw = await mcp_manager.call_tool(
                    TERMO_SHOWER_TOOL, {"fecha": today.isoformat(), "hora": hour, "omitir": True}
                )
                result = json.loads(raw)
                if not isinstance(result, dict) or not result.get("omitida"):
                    raise ValueError("el termo no confirmó la ducha omitida")
                skipped.append(hour)
        except Exception as err:
            # Solo el tipo: los mensajes pueden llevar títulos del calendario u horas de la casa
            logger.warning("Duchas del termo: no se ha podido revisar (%s).", type(err).__name__)
        # También tras un fallo a medias: las ya omitidas salen en el briefing y no se repiten
        if skipped:
            await set_state(
                self.db_path,
                TERMO_SKIP_STATE,
                json.dumps(
                    {
                        "date": today.isoformat(),
                        "showers": skipped,
                        "event": event,
                        "keyword": keyword,
                    }
                ),
            )
            logger.info(
                "Duchas del termo: %d omitida(s) por un evento del calendario.", len(skipped)
            )
        return skipped

    async def _termo_off_note(self, available: FrozenSet[str]) -> Optional[str]:
        if TERMO_STATUS_TOOL not in available:
            return None
        mcp_manager = self.app.bot_data.get("mcp_manager")
        if not mcp_manager:
            return None
        try:
            raw = await mcp_manager.call_tool(TERMO_STATUS_TOOL, {})
            status = json.loads(raw)
        except Exception:
            return None
        return off_briefing_note(status, self.tz) if isinstance(status, dict) else None

    async def _check_termo_off_warning(
        self, status: Dict[str, Any], now: datetime, user_id: int, orchestrator: Any
    ) -> Optional[str]:
        if status.get("modo") != "off":
            if await get_state(self.db_path, TERMO_OFF_WARNED_STATE):
                await set_state(self.db_path, TERMO_OFF_WARNED_STATE, "")
            return None
        warning = off_night_warning(status, now, self.tz)
        today = now.astimezone(self.tz).date().isoformat()
        if not warning or await get_state(self.db_path, TERMO_OFF_WARNED_STATE) == today:
            return None
        text = f"🚿 <b>Termo</b>\n{escape_html(warning)}"
        return await self._send_watch_alert(
            user_id, orchestrator, text, "Vigilante del termo", TERMO_OFF_WARNED_STATE, today
        )

    async def run_termo_watch(self, now: Optional[datetime] = None) -> Optional[str]:
        """Reenvía sin LLM las alertas nuevas del termo y avisa si su demonio no responde.

        También avisa una vez si el termo sigue en modo OFF bloqueando la próxima ducha.
        Se entrega también en hibernación (son errores que el usuario quiere saber), pero no en
        horario de silencio: entonces ni se consulta, y como el último id no avanza, las alertas
        llegan al terminar.
        """
        orchestrator, user_id, _ = self._context()
        mcp_manager = self.app.bot_data.get("mcp_manager")
        if not user_id or not mcp_manager:
            return None
        if TERMO_STATUS_TOOL not in {tool.name for tool in mcp_manager.get_tools()}:
            return None
        now = now or datetime.now(self.tz)
        if not self._in_unsolicited_window(now):
            return None

        last_id = int(await get_state(self.db_path, "termo_last_alert_id") or 0)
        try:
            raw = await mcp_manager.call_tool(TERMO_STATUS_TOOL, {"desde_alerta": last_id})
            status = json.loads(raw)
            if not isinstance(status, dict) or "error" in status:
                raise ValueError(status.get("error") if isinstance(status, dict) else raw[:200])
        except Exception as err:
            logger.warning("Vigilante del termo: el demonio no responde (%s).", err)
            if await get_state(self.db_path, "termo_down_since"):
                return None
            text = (
                "🚿 <b>Termo</b>\n⚠️ El servicio que controla el termo no responde. El enchufe "
                "se queda como estaba hasta que vuelva."
            )
            return await self._send_watch_alert(
                user_id,
                orchestrator,
                text,
                "Vigilante del termo",
                "termo_down_since",
                now.isoformat(),
            )
        if await get_state(self.db_path, "termo_down_since"):
            await set_state(self.db_path, "termo_down_since", "")
            logger.info("Vigilante del termo: el demonio vuelve a responder.")

        sent_off = await self._check_termo_off_warning(status, now, user_id, orchestrator)

        latest = int(status.get("ultima_alerta_id") or 0)
        alerts = [a for a in status.get("alertas", []) if int(a.get("id", 0)) > last_id]
        if not last_id:
            oldest = now - TERMO_FIRST_RUN_MAX_AGE
            alerts = [a for a in alerts if datetime.fromisoformat(a["ts"]) >= oldest]
        if not alerts:
            # Si el demonio estrenó base de datos, sus ids vuelven a empezar
            if latest != last_id:
                await set_state(self.db_path, "termo_last_alert_id", str(latest))
            return sent_off
        # El demonio marca con `resuelta` las alertas de una incidencia que ya se cerró (por
        # ejemplo, las de la noche que llegan al acabar el horario de silencio). Las puntuales
        # llevan None y las de un demonio antiguo no lo traen: no se marcan
        lines = []
        for a in alerts:
            line = (
                f"• {datetime.fromisoformat(a['ts']).astimezone(self.tz):%d/%m %H:%M} — "
                f"{escape_html(str(a.get('mensaje', '')))}"
            )
            if a.get("resuelta") is True:
                line += " ✅ Ya resuelto."
            lines.append(line)
        text = "🚿 <b>Termo</b>\n" + "\n".join(lines)
        return await self._send_watch_alert(
            user_id, orchestrator, text, "Vigilante del termo", "termo_last_alert_id", str(latest)
        )

    async def run_tradeando_watch(self) -> Optional[str]:
        """Avisa sin LLM si el bot de Tradeando no arrancó, se cayó o se quedó sin datos en sesión.

        El problema tiene que verse en dos revisiones seguidas (al despertar el portátil el latido
        puede llegar tarde) y se avisa una vez por día e incidencia. Si se recupera, se avisa
        también: mientras está caído no llegan sus alertas de entrada.
        """
        orchestrator, user_id, _ = self._context()
        mcp_manager = self.app.bot_data.get("mcp_manager")
        if not user_id or not mcp_manager:
            return None
        if TRADEANDO_STATUS_TOOL not in {tool.name for tool in mcp_manager.get_tools()}:
            return None
        now = datetime.now(self.tz)
        if not self._in_unsolicited_window(now):
            return None
        try:
            report = json.loads(await mcp_manager.call_tool(TRADEANDO_STATUS_TOOL, {}))
            health = report["health"]
        except Exception as err:
            logger.warning("Vigilante de Tradeando: no se pudo consultar el bot (%s).", err)
            return None

        down_since = await get_state(self.db_path, "tradeando_down_since") or ""
        if down_since and datetime.fromisoformat(down_since).date() != now.date():
            down_since = ""
            await set_state(self.db_path, "tradeando_down_since", "")

        if not health.get("alert"):
            await set_state(self.db_path, "tradeando_pending", "")
            if down_since and health.get("ok"):
                logger.info("Vigilante de Tradeando: el bot vuelve a funcionar.")
                text = "📈 <b>Bot de Tradeando</b>\n✅ Vuelve a funcionar."
                return await self._send_watch_alert(
                    user_id,
                    orchestrator,
                    text,
                    "Vigilante de Tradeando",
                    "tradeando_down_since",
                    "",
                )
            return None
        if down_since:
            return None
        if not await get_state(self.db_path, "tradeando_pending"):
            await set_state(self.db_path, "tradeando_pending", now.isoformat())
            return None

        problem = str(health.get("problem") or "No responde")
        logger.warning("Vigilante de Tradeando: %s", problem)
        text = (
            f"📈 <b>Bot de Tradeando</b>\n⚠️ {escape_html(problem)}.\n"
            "<i>Mientras siga así no te llegarán sus alertas.</i>"
        )
        sent = await self._send_watch_alert(
            user_id,
            orchestrator,
            text,
            "Vigilante de Tradeando",
            "tradeando_down_since",
            now.isoformat(),
        )
        if sent:
            await set_state(self.db_path, "tradeando_pending", "")
        return sent

    async def run_due_dates_check(self, now: Optional[datetime] = None) -> List[str]:
        """Avisa sin LLM de los vencimientos de VENCIMIENTOS.md que cruzan un umbral de antelación.

        Se entrega también en hibernación (son avisos que el usuario pidió al apuntar la fecha),
        pero no en horario de silencio: llegan en la primera revisión posterior.
        """
        orchestrator, user_id, _ = self._context()
        if not user_id or not self.long_term_memory:
            return []
        now = now or datetime.now(self.tz)
        if not self._in_unsolicited_window(now):
            return []
        today = now.date()
        items, invalid = parse_due_dates(self.long_term_memory.read_due_dates(), today)
        if invalid:
            logger.warning("Vencimientos: %d líneas de la nota no se entienden.", invalid)

        stored = await get_state(self.db_path, DUE_DATES_STATE_KEY)
        notified: Dict[str, int] = prune_state(json.loads(stored or "{}"), today)
        sent: List[str] = []
        for item in items:
            threshold = pending_threshold(item, today, notified)
            if threshold is None:
                continue
            text = f"📅 <b>{escape_html(item.title)}</b>\n{describe_due(item, today)}"
            keyboard = InlineKeyboardMarkup(
                [[InlineKeyboardButton("✅ Hecho", callback_data=f"due_done:{item.token}")]]
            )
            try:
                await self.app.bot.send_message(
                    chat_id=user_id, text=text, parse_mode=ParseMode.HTML, reply_markup=keyboard
                )
            except Exception as err:
                logger.warning("Vencimientos: no se pudo enviar un aviso (%s).", err)
                continue
            # Se guarda tras cada envío: si Telegram falla a medias, lo ya avisado no se repite
            notified[item.key] = threshold
            await set_state(
                self.db_path, DUE_DATES_STATE_KEY, json.dumps(notified, ensure_ascii=False)
            )
            if orchestrator:
                await orchestrator.record_proactive_message(
                    str(user_id), "Vencimientos", orchestrator.redact(strip_html_tags(text))
                )
            sent.append(text)
        if sent:
            logger.info("Vencimientos: %d avisos enviados.", len(sent))
        elif json.dumps(notified, ensure_ascii=False) != (stored or "{}"):
            await set_state(
                self.db_path, DUE_DATES_STATE_KEY, json.dumps(notified, ensure_ascii=False)
            )
        return sent

    async def mark_due_done(self, token: str) -> bool:
        """Botón «Hecho» de un vencimiento: no se vuelve a avisar de esa fecha."""
        notified: Dict[str, int] = json.loads(
            await get_state(self.db_path, DUE_DATES_STATE_KEY) or "{}"
        )
        key = next((k for k in notified if key_token(k) == token), None)
        if key is None:
            return False
        notified[key] = DONE
        await set_state(self.db_path, DUE_DATES_STATE_KEY, json.dumps(notified, ensure_ascii=False))
        return True

    async def run_pc_watch(self, now: Optional[datetime] = None) -> Optional[str]:
        """Avisa sin LLM de las incidencias del PC declaradas en config/pc_watch.yaml.

        Servicios de systemd fallidos, ficheros que han dejado de renovarse (un cron o una copia
        que no se ejecuta), discos llenos o sin montar y el portátil sin cargador. Cada incidencia
        tiene que verse en dos revisiones seguidas, se avisa una sola vez y se avisa también
        cuando se resuelve.
        """
        orchestrator, user_id, _ = self._context()
        if not user_id:
            return None
        now = now or datetime.now(self.tz)
        if not self._in_unsolicited_window(now):
            return None
        config = load_pc_watch_config()
        if not config:
            return None
        try:
            current, unknown = await collect_problems(config, now)
        except Exception as err:
            logger.warning("Vigilante del PC: no se pudo revisar (%s).", type(err).__name__)
            return None

        stored = await get_state(self.db_path, PC_WATCH_STATE_KEY) or ""
        try:
            previous = json.loads(stored or "{}")
        except ValueError:
            previous = {}
        state, alerts, resolved = advance_state(previous, current, unknown)
        new_value = json.dumps(state, ensure_ascii=False, sort_keys=True)
        if not alerts and not resolved:
            if new_value != stored:
                await set_state(self.db_path, PC_WATCH_STATE_KEY, new_value)
            return None

        logger.info(
            "Vigilante del PC: %d incidencias nuevas y %d resueltas.", len(alerts), len(resolved)
        )
        lines = ["🖥️ <b>PC</b>"]
        lines += [f"⚠️ {escape_html(problem.text)}" for problem in alerts]
        lines += [f"✅ Resuelto: {escape_html(title)}" for title in resolved]
        return await self._send_watch_alert(
            user_id,
            orchestrator,
            "\n".join(lines),
            "Vigilante del PC",
            PC_WATCH_STATE_KEY,
            new_value,
        )

    async def pc_incidents(self) -> Optional[List[str]]:
        """Incidencias del PC ya avisadas y sin resolver (None si el vigilante está apagado)."""
        if self.settings.pc_watch_interval_minutes <= 0:
            return None
        try:
            state = json.loads(await get_state(self.db_path, PC_WATCH_STATE_KEY) or "{}")
        except ValueError:
            return []
        return sorted((state.get("active") or {}).values())

    async def run_sm1_odds_watch(
        self,
        now: Optional[datetime] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> List[str]:
        """Avisa sin LLM cuando las casas publican las cuotas de la SM1 (ADR-021).

        Revisa solo en la ventana previa al primer partido de la jornada y fuera del horario de
        silencio. Avisa una vez por casa y jornada, y esa casa no se vuelve a consultar hasta la
        jornada siguiente. Se entrega también en hibernación: es un aviso que el usuario pidió.
        """
        orchestrator, user_id, _ = self._context()
        if not user_id or not sm1_odds_enabled(self.settings):
            return []
        now = now or datetime.now(self.tz)
        if not self._in_unsolicited_window(now):
            return []
        stored = await get_state(self.db_path, SM1_ODDS_STATE_KEY) or ""
        try:
            state = json.loads(stored or "{}")
        except ValueError:
            state = {}
        if not isinstance(state, dict):
            state = {}
        # Casi siempre no toca nada (fuera de la ventana o con el calendario reciente)
        if not sm1_odds_needs_network(state, now, self.settings):
            return []
        try:
            async with httpx.AsyncClient(timeout=SM1_ODDS_TIMEOUT, transport=transport) as client:
                # Un servidor que responde gota a gota no debe dejar el job colgado
                alerts = await asyncio.wait_for(
                    check_sm1_odds(state, now, self.settings, client), SM1_ODDS_DEADLINE_SECONDS
                )
        except Exception as err:
            # Solo el tipo: un error de httpx lleva la URL, con la clave de OddsPapi
            logger.warning("Cuotas de la SM1: no se pudo revisar (%s).", type(err).__name__)
            alerts = []

        sent: List[str] = []
        for alert in alerts:
            try:
                await self._send_html(user_id, alert.text)
            except Exception as err:
                logger.warning(
                    "Cuotas de la SM1: no se pudo enviar el aviso (%s).", type(err).__name__
                )
                continue
            # Solo tras enviarlo: si Telegram falla, la casa se vuelve a consultar
            mark_sent(state, alert, now)
            if orchestrator:
                await orchestrator.record_proactive_message(
                    str(user_id), "Cuotas de la SM1", strip_html_tags(alert.text)
                )
            sent.append(alert.text)
        new_value = json.dumps(state, ensure_ascii=False, sort_keys=True)
        if new_value != stored:
            await set_state(self.db_path, SM1_ODDS_STATE_KEY, new_value)
        return sent

    async def _send_watch_alert(
        self,
        user_id: int,
        orchestrator: Any,
        text: str,
        title: str,
        state_key: str,
        state_value: str,
    ) -> Optional[str]:
        """Envía el aviso y solo entonces guarda el estado, para no perderlo si Telegram falla."""
        try:
            await self._send_html(user_id, text)
        except Exception as err:
            logger.warning("%s: no se pudo enviar el aviso (%s).", title, err)
            return None
        await set_state(self.db_path, state_key, state_value)
        if orchestrator:
            await orchestrator.record_proactive_message(str(user_id), title, strip_html_tags(text))
        return text

    async def run_hevy_weekly(self) -> str:
        """Repaso semanal de Hevy con IA y borrado de rutinas y carpetas «Semana …».

        El borrado lo hace este código, no el LLM, por decisión del usuario (ADR-017): deja
        sitio para planificar la semana siguiente. Se hace aunque falle el repaso.
        """
        orchestrator, _, tone = self._context()
        mcp_manager = self.app.bot_data.get("mcp_manager")
        if not mcp_manager or not orchestrator:
            return "🏋️ No he podido hacer la revisión de Hevy: herramientas no disponibles."
        today = datetime.now(self.tz).date()
        monday = today - timedelta(days=today.weekday())

        try:
            await mcp_manager.call_tool("hevy_sync_incremental", {})
        except Exception as err:
            logger.warning("Revisión de Hevy: no se pudieron importar entrenos nuevos (%s).", err)
        vault_notes = await self._regenerate_gym_notes(mcp_manager)
        folders: Optional[List[Dict[str, Any]]] = None
        planned: Optional[List[Dict[str, Any]]] = None
        try:
            raw_folders = json.loads(await mcp_manager.call_tool("hevy_get_folders", {}))
            raw_routines = json.loads(await mcp_manager.call_tool("hevy_list_routines", {}))
            folders = week_folders(raw_folders)
            planned = week_routines(raw_folders, raw_routines)
        except Exception as err:
            logger.warning("Revisión de Hevy: rutinas no disponibles (%s).", err)

        workouts_rows: Optional[List[Dict[str, Any]]] = None
        exercises_rows: Optional[List[Dict[str, Any]]] = None
        try:
            sql_results = await orchestrator.collect_tool_results(
                [
                    ("hevy_query_sql", {"sql_query": workouts_sql(monday)}),
                    ("hevy_query_sql", {"sql_query": exercises_sql(monday)}),
                ]
            )
            if len(sql_results) > 0 and not getattr(sql_results[0], "is_error", False):
                workouts_rows = parse_sql_rows(str(sql_results[0].content))
            if len(sql_results) > 1 and not getattr(sql_results[1], "is_error", False):
                exercises_rows = parse_sql_rows(str(sql_results[1].content))
        except Exception as err:
            logger.warning("Revisión de Hevy: consultas SQL fallidas (%s).", type(err).__name__)

        workouts_md = format_week_workouts(workouts_rows)
        records_md = format_new_records(exercises_rows)
        analysis: Optional[str] = None
        try:
            analysis = await orchestrator.run_background_task(
                HEVY_WEEKLY_PROMPT.format(
                    monday=f"{monday:%d/%m/%Y}",
                    workouts=orchestrator.external_block("hevy_entrenos", workouts_md),
                    records=orchestrator.external_block("hevy_records", records_md),
                    health=await self._health_block(week_summary, today) or "(sin datos del reloj)",
                    plan=orchestrator.external_block(
                        "hevy_rutinas",
                        plan_summary(planned) if planned is not None else "(no disponibles)",
                    ),
                ),
                tone=tone,
                title="Revisión semanal de Hevy",
                include_tools=frozenset(),
            )
        except Exception as err:
            logger.warning("Revisión de Hevy: repaso con IA fallido (%s).", err)
            await self._notify_billing_error(err)
            analysis = (
                f"⚠️ No he podido preparar el repaso: {describe_llm_error(err, self.tz) or err}"
            )

        cleanup = await self._delete_week_routines(mcp_manager, planned, folders)
        return format_hevy_weekly_report(
            workouts_rows, exercises_rows, analysis, cleanup, vault_notes
        )

    async def _regenerate_gym_notes(self, mcp_manager: Any) -> str:
        """Regenera las notas de entrenos del vault (historial, marcas y Gym.md).

        `hevy_sync_incremental` solo lo hace cada 10 entrenos importados: así el vault tiene
        cada viernes los entrenos de la semana.
        """
        try:
            raw = await mcp_manager.call_tool("hevy_regenerate_dashboards", {})
            ok = str(json.loads(raw).get("status", "")).lower() == "success"
        except Exception:
            ok = False
        if not ok:
            logger.warning("Revisión de Hevy: no se pudieron regenerar las notas del vault.")
            return "⚠️ No he podido actualizar las notas de entrenos del vault."
        return "📒 Notas de entrenos del vault actualizadas (historial, marcas y Gym)."

    async def plan_next_gym_week(self, user_id: int) -> None:
        """Tras la revisión del viernes, el planificador prepara la semana siguiente (ADR-022).

        Nunca lanza: un fallo no debe repetir la revisión ni el borrado.
        """
        planner = self.app.bot_data.get("gym_planner")
        if not planner:
            return
        try:
            today = datetime.now(self.tz).date()
            await planner.run_and_deliver(self.app.bot, user_id, next_monday(today))
        except Exception as err:
            logger.warning(
                "Planificador de gimnasio fallido tras la revisión (%s).", type(err).__name__
            )

    async def _delete_week_routines(
        self,
        mcp_manager: Any,
        planned: Optional[List[Dict[str, Any]]],
        folders: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        if planned is None:
            return "⚠️ No he podido leer las rutinas de Hevy, así que no he borrado ninguna."
        target_folders = folders or []
        if not planned and not target_folders:
            return "🗂️ No había rutinas ni carpetas «Semana …» que borrar."

        deleted: List[str] = []
        failed: List[str] = []
        failed_folder_ids: set[Any] = set()
        for routine in planned:
            try:
                raw = await mcp_manager.call_tool(
                    "hevy_delete_routine", {"routine_id": str(routine["id"])}
                )
                ok = str(json.loads(raw).get("status", "")).lower() in ("success", "ok")
            except Exception:
                ok = False
            if ok:
                deleted.append(str(routine.get("title")))
            else:
                failed.append(str(routine.get("title")))
                if routine.get("folder_id") is not None:
                    failed_folder_ids.add(routine.get("folder_id"))

        deleted_folders: List[str] = []
        failed_folders: List[str] = []
        for folder in target_folders:
            fid = folder.get("id")
            title = str(folder.get("title"))
            if fid is None or fid in failed_folder_ids:
                failed_folders.append(title)
                continue
            try:
                raw = await mcp_manager.call_tool("hevy_delete_folder", {"folder_id": int(fid)})
                ok = str(json.loads(raw).get("status", "")).lower() in ("success", "ok")
            except Exception:
                ok = False
            (deleted_folders if ok else failed_folders).append(title)

        logger.info(
            "Revisión de Hevy: %d rutinas borradas (%d fallidas), %d carpetas borradas (%d fallidas).",
            len(deleted),
            len(failed),
            len(deleted_folders),
            len(failed_folders),
        )
        lines = []
        if deleted:
            lines.append("🗑️ **Rutinas borradas para planificar la semana que viene:**")
            lines += [f"• {title}" for title in deleted]
        if deleted_folders:
            lines.append("🗂️ **Carpetas «Semana …» borradas:**")
            lines += [f"• {title}" for title in deleted_folders]
        if failed:
            lines.append("⚠️ **No he podido borrar rutinas:** " + ", ".join(failed))
        if failed_folders:
            lines.append("⚠️ **No he podido borrar carpetas:** " + ", ".join(failed_folders))
        return "\n".join(lines)
