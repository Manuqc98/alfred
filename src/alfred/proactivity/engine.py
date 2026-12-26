"""Motor de Proactividad y Tareas Autónomas en segundo plano con APScheduler."""

import asyncio
import json
import logging
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)
from zoneinfo import ZoneInfo

from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import Application

from alfred.config import Settings
from alfred.finance import stocks200wma
from alfred.finance.ibkr_report import format_ibkr_report
from alfred.finance.spending import SPENDING_HISTORY_NOTE, monthly_spending_section
from alfred.finance.update import folio_json
from alfred.gateway.formatting import (
    escape_html,
    markdown_to_telegram_html,
    split_long_message,
    strip_html_tags,
)
from alfred.gym.plan import next_monday
from alfred.health.summary import night_summary, week_summary
from alfred.llm.errors import describe_llm_error, is_billing_error
from alfred.memory.db import get_json_state, get_state, get_states, set_state, set_states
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
from alfred.proactivity.due_dates import DONE, key_token
from alfred.proactivity.hevy_week import (
    exercises_sql,
    format_hevy_weekly_report,
    format_new_records,
    format_plan_vs_actual,
    format_week_workouts,
    parse_sql_rows,
    sets_sql,
    week_folders,
    week_routines,
    workouts_sql,
)
from alfred.proactivity.prompts import (
    HEVY_WEEKLY_PROMPT,
    IMPORTANT_EMAILS,
    MORNING_BRIEFING_PROMPT,
    WEEKLY_REVIEW_HEALTH,
    WEEKLY_REVIEW_PROMPT,
)
from alfred.proactivity.termo_showers import briefing_note, off_briefing_note
from alfred.proactivity.watch import (
    AlertFormat,
    ButtonRow,
    WatchAlert,
    WatchContext,
    Watcher,
    dump_json,
    tool_result_text,
)
from alfred.proactivity.watchers import (
    DUE_DATES_STATE_KEY,
    PC_WATCH_STATE_KEY,
    TERMO_SKIP_STATE,
    TERMO_STATUS_TOOL,
    WATCHERS,
)

logger = logging.getLogger("alfred.proactivity.engine")

# Sin LLM: solo lee de Folio las posiciones valoradas y el neto por proveedor (ADR-029)
IBKR_WEEKLY_DESCRIPTION = (
    "Lee de Folio (solo lectura) la cartera de inversión valorada y el resumen de IBKR y "
    "Trade Republic, sin LLM."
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


def _build_keyboard(rows: Tuple[ButtonRow, ...]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=data) for label, data in row] for row in rows]
    )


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
        watchers: Sequence[Watcher] = WATCHERS,
    ) -> None:
        self.app = application
        self.settings = settings
        self.long_term_memory = long_term_memory
        self.watchers: Tuple[Watcher, ...] = tuple(watchers)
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

        for watcher in self.watchers:
            trigger = watcher.trigger(self.settings, self.tz)
            if trigger is not None:
                self.scheduler.add_job(
                    self.run_watcher,
                    trigger=trigger,
                    args=[watcher],
                    id=watcher.id,
                    name=watcher.name,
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
                await self._deliver(user_id, job.title, text, fmt="markdown", raise_on_failure=True)
                await self.plan_next_gym_week(user_id)
            elif job.system_key == "ibkr_weekly":
                text = await self.run_ibkr_report()
                await self._deliver(user_id, job.title, text, fmt="html", raise_on_failure=True)
            elif job.system_key == "weekly_review":
                review = await self.build_weekly_review(title=job.title)
                if review:
                    text, history_text = review
                    await self._deliver(
                        user_id,
                        job.title,
                        text,
                        fmt="markdown",
                        raise_on_failure=True,
                        record_text=history_text,
                    )
            elif job.system_key == "morning_briefing":
                # El prompt guardado en la fila es el de la siembra: el actual vive en el código
                text = await self.generate_morning_briefing(None, title=job.title)
                if text:
                    await self._deliver(
                        user_id, job.title, text, fmt="markdown", raise_on_failure=True
                    )
            elif orchestrator:
                text = await orchestrator.run_background_task(
                    job.prompt or job.title,
                    tone=tone,
                    deliver_session_id=None,
                    title=job.title,
                )
                if text:
                    await self._deliver(
                        user_id, job.title, text, fmt="markdown", raise_on_failure=True
                    )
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
        if not user_id:
            return
        body = f"⏰ <b>{escape_html(job.title)}</b>"
        if job.message and job.message.strip() != job.title.strip():
            body += f"\n{escape_html(job.message)}"
        keyboard = _build_keyboard(
            (
                (
                    ("✅ Hecho", f"rem_done:{job.id}"),
                    ("⏰ +1h", f"rem_snooze:{job.id}:60"),
                    ("🌅 Mañana", f"rem_snooze:{job.id}:1440"),
                ),
            )
        )
        await self._deliver(
            user_id,
            job.title,
            body,
            fmt="html",
            reply_markup=keyboard,
            record_text=f"⏰ Recordatorio enviado: {job.message or job.title}",
            raise_on_failure=True,
        )

    async def _deliver(
        self,
        user_id: int,
        title: str,
        text: str,
        *,
        fmt: AlertFormat = "html",
        reply_markup: Optional[InlineKeyboardMarkup] = None,
        record_text: Optional[str] = None,
        redact_record: bool = False,
        on_delivered: Optional[Callable[[], Awaitable[None]]] = None,
        raise_on_failure: bool = False,
    ) -> bool:
        """Envía un mensaje proactivo y solo entonces guarda estado y registra en historial."""
        try:
            if fmt == "markdown":
                if not await self._send_proactive_message(
                    chat_id=user_id, text=text, reply_markup=reply_markup
                ):
                    raise RuntimeError(f"No se pudo enviar '{title}'.")
            elif reply_markup is not None:
                await self.app.bot.send_message(
                    chat_id=user_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                )
            else:
                await self._send_html(user_id, text)
        except Exception as err:
            if raise_on_failure:
                raise
            logger.warning("%s: no se pudo enviar el aviso (%s).", title, type(err).__name__)
            return False

        if on_delivered is not None:
            await on_delivered()

        orchestrator = self.app.bot_data.get("orchestrator")
        if orchestrator:
            recorded = (
                record_text
                if record_text is not None
                else (strip_html_tags(text) if fmt == "html" else text)
            )
            if redact_record:
                recorded = orchestrator.redact(recorded)
            await orchestrator.record_proactive_message(str(user_id), title, recorded)
        return True

    async def _send_proactive_message(
        self, chat_id: int, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None
    ) -> bool:
        """Envía un mensaje proactivo al usuario formateado en HTML nativo con fallback seguro.

        Los botones (`reply_markup`) van en el último trozo del mensaje partido.
        """
        raw_chunks = split_long_message(text, max_length=3500)
        ok = True
        for index, raw_chunk in enumerate(raw_chunks):
            chunk = markdown_to_telegram_html(raw_chunk)
            markup = reply_markup if index == len(raw_chunks) - 1 else None
            try:
                await self.app.bot.send_message(
                    chat_id=chat_id,
                    text=chunk,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                )
            except Exception as err:
                logger.warning("Error enviando HTML proactivo (%s). Fallback a texto limpio.", err)
                try:
                    clean_text = strip_html_tags(chunk)
                    await self.app.bot.send_message(
                        chat_id=chat_id,
                        text=clean_text,
                        parse_mode=None,
                        reply_markup=markup,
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
        """Informe semanal de la cartera leído de Folio en solo lectura (HTML, sin LLM)."""
        mcp_manager = self.app.bot_data.get("mcp_manager")
        unavailable = (
            "📈 <b>Cartera de inversión</b>\n⚠️ No he podido consultar Folio: "
            f"{escape_html('herramientas MCP no disponibles' if not mcp_manager else 'Folio no responde')}."
        )
        if not mcp_manager:
            return unavailable
        try:
            positions = await folio_json(mcp_manager, "ledger_positions")
        except Exception as err:
            logger.warning(
                "Informe de cartera: no se pudo consultar Folio (%s).", type(err).__name__
            )
            return unavailable
        try:
            net_worth: Optional[Dict[str, Any]] = await folio_json(mcp_manager, "ledger_net_worth")
        except Exception as err:
            logger.info("Informe de cartera: sin desglose por proveedor (%s).", type(err).__name__)
            net_worth = None
        report = format_ibkr_report(positions, net_worth)
        wma_section = await self._stocks200wma_section()
        return f"{report}\n\n{wma_section}" if wma_section else report

    async def _stocks200wma_section(self) -> Optional[str]:
        """Sección «📐 200 WMA de la cartera» (ADR-037); None si el bot no está o falla."""
        if not stocks200wma.is_configured(self.settings):
            return None
        try:
            status = await asyncio.to_thread(stocks200wma.load_status, self.settings)
        except Exception as err:
            logger.info("Informe de cartera: sin bloque de 200 WMA (%s).", type(err).__name__)
            return None
        return stocks200wma.format_portfolio_section(status)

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
        mcp_manager = self.app.bot_data.get("mcp_manager")
        has_tradeando = bool(mcp_manager and mcp_manager.has_tool(TRADEANDO_TODAY_TOOL))
        sources = self._briefing_sources(now, has_tradeando)
        results = await orchestrator.collect_tool_results(sources)

        events = parse_calendar_events(tool_result_text(results, "gcal_list_events"))
        tasks = parse_tasks(tool_result_text(results, "gtasks_list_tasks"))
        emails = parse_unread_emails(tool_result_text(results, "gmail_list_unread"))
        gmail_error = emails is None

        asked_tradeando = any(name == TRADEANDO_TODAY_TOOL for name, _ in sources)
        tradeando_raw: Optional[str] = None
        if asked_tradeando:
            tradeando_raw = tool_result_text(results, TRADEANDO_TODAY_TOOL) or ""

        events_section = format_day_events(events, today, self.tz)
        tomorrow_section = format_day_events(
            events, today + timedelta(days=1), self.tz, empty_text="Sin eventos mañana."
        )
        task_lines = format_today_tasks(tasks, today)
        forecast = await self._forecast_text(now)
        termo_off = await self._termo_off_note(mcp_manager)
        termo_line = termo_off or briefing_note(
            await get_state(self.db_path, TERMO_SKIP_STATE), today
        )
        has_tradeando_today = has_tradeando and now.weekday() < 5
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

    @staticmethod
    def _briefing_sources(now: datetime, has_tradeando: bool) -> List[Tuple[str, Dict[str, Any]]]:
        """Fuentes fijas más la sesión de ayer de Tradeando, si está conectado y fue laborable."""
        yesterday = now.date() - timedelta(days=1)
        if yesterday.weekday() < 5 and has_tradeando:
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
        """Revisión del domingo híbrida (ADR-024): hechos precargados en código + 3 focos de IA.

        Devuelve el texto completo; en el historial se guarda sin los gastos del mes.
        """
        review = await self.build_weekly_review(title=title, now=now)
        if review is None:
            return None
        text, history_text = review
        orchestrator = self.app.bot_data.get("orchestrator")
        if deliver_session_id and orchestrator:
            await orchestrator.record_proactive_message(deliver_session_id, title, history_text)
        return text

    async def build_weekly_review(
        self, title: str = "Revisión Semanal", now: Optional[datetime] = None
    ) -> Optional[Tuple[str, str]]:
        """(texto para Telegram, texto para el historial).

        El del historial no lleva el bloque de gastos: así sus cifras no llegan a Gemini en los
        turnos siguientes. Si el usuario pregunta por ellos, Alfred usa `ledger_spending`.
        """
        orchestrator, _, tone = self._context()
        if not orchestrator:
            return None
        now = now or datetime.now(self.tz)
        today = now.date()
        week_start = today - timedelta(days=6)
        mcp_manager = self.app.bot_data.get("mcp_manager")
        if mcp_manager and mcp_manager.has_tool("hevy_sync_incremental"):
            try:
                await mcp_manager.call_tool("hevy_sync_incremental", {})
            except Exception as err:
                logger.warning(
                    "Revisión Semanal: no se pudieron importar entrenos nuevos (%s).",
                    type(err).__name__,
                )
        results = await orchestrator.collect_tool_results(
            self._weekly_review_sources(week_start), max_output_chars=60000
        )

        workouts_rows = parse_sql_rows(tool_result_text(results, "hevy_query_sql"))
        workouts_section = format_week_workouts(
            workouts_rows, empty_text="Sin entrenamientos registrados en los últimos 7 días."
        )
        events = parse_calendar_events(tool_result_text(results, "gcal_list_events"))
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
            parse_tasks(tool_result_text(results, "gtasks_list_tasks")),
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

        # Gastos del mes de Folio: en código y fuera del prompt de los focos
        spending = await monthly_spending_section(mcp_manager, today)

        def _assemble(spending_section: Optional[str]) -> str:
            return assemble_weekly_review(
                week_start,
                today,
                workouts_section=workouts_section,
                past_events_section=past_events,
                next_events_section=next_events,
                tasks_section=tasks_section,
                inbox_section=inbox_section,
                focuses_text=focuses,
                spending_section=spending_section,
            )

        text = _assemble(spending)
        history_text = _assemble(None)
        if spending:
            history_text += f"\n\n{SPENDING_HISTORY_NOTE}"
        return text, history_text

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
        """Horario en el que se permiten avisos no solicitados (heartbeat, vigilantes)."""
        return not is_quiet_time(
            now, self.settings.quiet_hours_start, self.settings.quiet_hours_end
        )

    async def _termo_off_note(self, mcp_manager: Any) -> Optional[str]:
        if not mcp_manager or not mcp_manager.has_tool(TERMO_STATUS_TOOL):
            return None
        try:
            status = await mcp_manager.call_json(TERMO_STATUS_TOOL)
        except Exception:
            return None
        return off_briefing_note(status, self.tz)

    # ------------------------------------------------------------------
    # Ejecutor único de vigilantes (ADR-027)
    # ------------------------------------------------------------------

    async def _apply_state_updates(
        self, current: Dict[str, str], updates: Mapping[str, str]
    ) -> None:
        changed = {key: value for key, value in updates.items() if current.get(key) != value}
        if not changed:
            return
        await set_states(self.db_path, changed)
        current.update(changed)

    async def run_watcher(self, watcher: Watcher, *, now: Optional[datetime] = None) -> List[str]:
        """Ejecutor único de vigilantes: prólogo, estado, entrega segura y registro en historial."""
        orchestrator, user_id, tone = self._context()
        mcp_manager = self.app.bot_data.get("mcp_manager")
        if watcher.requires_user and not user_id:
            return []
        if not watcher.run_while_sleeping and self._is_sleeping():
            return []
        if watcher.trigger(self.settings, self.tz) is None:
            return []
        if watcher.required_mcp_tools and (
            not mcp_manager
            or not all(mcp_manager.has_tool(tool) for tool in watcher.required_mcp_tools)
        ):
            return []
        now = now or datetime.now(self.tz)
        if watcher.respects_quiet_hours and not self._in_unsolicited_window(now):
            return []

        state: Dict[str, str] = await get_states(self.db_path, watcher.state_keys)
        ctx = WatchContext(
            settings=self.settings,
            tz=self.tz,
            orchestrator=orchestrator,
            mcp_manager=mcp_manager,
            long_term_memory=self.long_term_memory,
            tone=tone,
            notify_billing_error=self._notify_billing_error,
        )
        outcome = await watcher.check(ctx, dict(state), now)
        await self._apply_state_updates(state, outcome.state_updates)

        sent: List[str] = []
        if user_id:
            for alert in outcome.alerts:
                markup = _build_keyboard(alert.buttons) if alert.buttons else None

                async def _commit(current_alert: WatchAlert = alert) -> None:
                    # Releer antes de `on_sent` evita pisar cambios concurrentes (p. ej. botón «Hecho»)
                    if current_alert.on_sent is not None:
                        state.update(await get_states(self.db_path, watcher.state_keys))
                    await self._apply_state_updates(state, current_alert.commit_updates(state))

                delivered = await self._deliver(
                    user_id,
                    watcher.history_title,
                    alert.text,
                    fmt=alert.fmt,
                    reply_markup=markup,
                    record_text=alert.record_text,
                    redact_record=alert.redact_record,
                    on_delivered=_commit,
                )
                if delivered:
                    sent.append(alert.text)

        return sent

    async def mark_due_done(self, token: str) -> bool:
        """Botón «Hecho» de un vencimiento: no se vuelve a avisar de esa fecha."""
        notified: Dict[str, Any] = await get_json_state(self.db_path, DUE_DATES_STATE_KEY, {})
        key = next((k for k in notified if key_token(k) == token), None)
        if key is None:
            return False
        notified[key] = DONE
        await set_state(self.db_path, DUE_DATES_STATE_KEY, dump_json(notified))
        return True

    async def pc_incidents(self) -> Optional[List[str]]:
        """Incidencias del PC ya avisadas y sin resolver (None si el vigilante está apagado)."""
        if self.settings.pc_watch_interval_minutes <= 0:
            return None
        state: Dict[str, Any] = await get_json_state(self.db_path, PC_WATCH_STATE_KEY, {})
        active = state.get("active")
        return sorted(active.values()) if isinstance(active, dict) else []

    async def run_hevy_weekly(self, *, now: Optional[datetime] = None) -> str:
        """Repaso semanal de Hevy con IA y borrado de rutinas y carpetas «Semana …».

        El borrado lo hace este código, no el LLM, por decisión del usuario (ADR-017): deja
        sitio para planificar la semana siguiente. Se hace aunque falle el repaso.
        """
        orchestrator, _, tone = self._context()
        mcp_manager = self.app.bot_data.get("mcp_manager")
        if not mcp_manager or not orchestrator:
            return "🏋️ No he podido hacer la revisión de Hevy: herramientas no disponibles."
        today = (now or datetime.now(self.tz)).date()
        monday = today - timedelta(days=today.weekday())

        try:
            await mcp_manager.call_tool("hevy_sync_incremental", {})
        except Exception as err:
            logger.warning(
                "Revisión de Hevy: no se pudieron importar entrenos nuevos (%s).",
                type(err).__name__,
            )
        vault_notes = await self._regenerate_gym_notes(mcp_manager)

        async def _load_plan() -> Tuple[
            Optional[List[Dict[str, Any]]], Optional[List[Dict[str, Any]]]
        ]:
            try:
                raw_folders_s, raw_routines_s = await asyncio.gather(
                    mcp_manager.call_tool("hevy_get_folders", {}),
                    mcp_manager.call_tool("hevy_list_routines", {}),
                )
                raw_folders = json.loads(raw_folders_s)
                raw_routines = json.loads(raw_routines_s)
                return week_folders(raw_folders), week_routines(raw_folders, raw_routines)
            except Exception as err:
                logger.warning("Revisión de Hevy: rutinas no disponibles (%s).", type(err).__name__)
                return None, None

        async def _load_sql() -> Tuple[
            Optional[List[Dict[str, Any]]],
            Optional[List[Dict[str, Any]]],
            Optional[List[Dict[str, Any]]],
        ]:
            w_rows: Optional[List[Dict[str, Any]]] = None
            e_rows: Optional[List[Dict[str, Any]]] = None
            s_rows: Optional[List[Dict[str, Any]]] = None
            try:
                sql_results = await orchestrator.collect_tool_results(
                    [
                        ("hevy_query_sql", {"sql_query": workouts_sql(monday)}),
                        ("hevy_query_sql", {"sql_query": exercises_sql(monday)}),
                        ("hevy_query_sql", {"sql_query": sets_sql(monday)}),
                    ]
                )
                if len(sql_results) > 0 and not getattr(sql_results[0], "is_error", False):
                    w_rows = parse_sql_rows(str(sql_results[0].content))
                if len(sql_results) > 1 and not getattr(sql_results[1], "is_error", False):
                    e_rows = parse_sql_rows(str(sql_results[1].content))
                if len(sql_results) > 2 and not getattr(sql_results[2], "is_error", False):
                    s_rows = parse_sql_rows(str(sql_results[2].content))
            except Exception as err:
                logger.warning("Revisión de Hevy: consultas SQL fallidas (%s).", type(err).__name__)
            return w_rows, e_rows, s_rows

        (folders, planned), (workouts_rows, exercises_rows, sets_rows) = await asyncio.gather(
            _load_plan(), _load_sql()
        )

        workouts_md = format_week_workouts(workouts_rows)
        records_md = format_new_records(exercises_rows)
        plan_vs_actual = format_plan_vs_actual(
            planned, workouts_rows, sets_rows, monday, today=today
        )
        plan_prompt_text = (
            "(no disponibles)"
            if plan_vs_actual is None
            else (plan_vs_actual or "(sin rutinas planificadas en carpetas «Semana …»)")
        )
        analysis: Optional[str] = None
        try:
            analysis = await orchestrator.run_background_task(
                HEVY_WEEKLY_PROMPT.format(
                    monday=f"{monday:%d/%m/%Y}",
                    workouts=orchestrator.external_block("hevy_entrenos", workouts_md),
                    records=orchestrator.external_block("hevy_records", records_md),
                    plan_comparison=orchestrator.external_block("hevy_plan", plan_prompt_text),
                    health=await self._health_block(week_summary, today) or "(sin datos del reloj)",
                ),
                tone=tone,
                title="Revisión semanal de Hevy",
                include_tools=frozenset(),
            )
        except Exception as err:
            logger.warning("Revisión de Hevy: repaso con IA fallido (%s).", type(err).__name__)
            await self._notify_billing_error(err)
            analysis = (
                f"⚠️ No he podido preparar el repaso: {describe_llm_error(err, self.tz) or err}"
            )

        cleanup = await self._delete_week_routines(mcp_manager, planned, folders)
        return format_hevy_weekly_report(
            workouts_rows,
            exercises_rows,
            analysis,
            cleanup,
            vault_notes,
            plan_vs_actual=plan_vs_actual,
        )

    async def _regenerate_gym_notes(self, mcp_manager: Any) -> str:
        """Regenera las notas de entrenos del vault (historial, marcas y Gym.md).

        `hevy_sync_incremental` solo lo hace cada 10 entrenos importados: así el vault tiene
        cada viernes los entrenos de la semana.
        """
        try:
            data = await mcp_manager.call_json("hevy_regenerate_dashboards")
            ok = str(data.get("status", "")).lower() == "success"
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
            await planner.run_and_deliver(self.app.bot, user_id, next_monday(today), skip_sync=True)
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

        async def _delete_one_routine(routine: Dict[str, Any]) -> bool:
            try:
                data = await mcp_manager.call_json(
                    "hevy_delete_routine", {"routine_id": str(routine["id"])}
                )
                return str(data.get("status", "")).lower() in ("success", "ok")
            except Exception:
                return False

        deleted: List[str] = []
        failed: List[str] = []
        failed_folder_ids: set[Any] = set()
        if planned:
            routine_outcomes = await asyncio.gather(*(_delete_one_routine(r) for r in planned))
            for routine, ok in zip(planned, routine_outcomes):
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
                data = await mcp_manager.call_json("hevy_delete_folder", {"folder_id": int(fid)})
                ok = str(data.get("status", "")).lower() in ("success", "ok")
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
