"""Motor de Proactividad y Tareas Autónomas en segundo plano con APScheduler."""

import logging
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from telegram.constants import ParseMode
from telegram.ext import Application

from alfred.gateway.formatting import markdown_to_telegram_html, split_long_message, strip_html_tags

logger = logging.getLogger("alfred.proactivity.engine")

TIMEZONE_MADRID = ZoneInfo("Europe/Madrid")


class ProactivityEngine:
    """Gestiona el planificador autónomo de Alfred (Morning Briefing, Hevy Watcher, etc.)."""

    def __init__(self, application: Application) -> None:
        self.app = application
        self.scheduler = AsyncIOScheduler(timezone=TIMEZONE_MADRID)
        self.last_hevy_notified_date: Optional[str] = None

    def start(self) -> None:
        """Registra los jobs periódicos y arranca el planificador en el bucle asyncio activo."""
        # 1. Morning Briefing (08:00 diario)
        self.scheduler.add_job(
            self.run_morning_briefing,
            trigger=CronTrigger(hour=8, minute=0, timezone=TIMEZONE_MADRID),
            id="morning_briefing",
            name="Morning Briefing Diario (08:00)",
            misfire_grace_time=3600,
            coalesce=True,
            replace_existing=True,
        )

        # 2. Evening Review (21:30 diario)
        self.scheduler.add_job(
            self.run_evening_review,
            trigger=CronTrigger(hour=21, minute=30, timezone=TIMEZONE_MADRID),
            id="evening_review",
            name="Evening Review Diario (21:30)",
            misfire_grace_time=1800,
            coalesce=True,
            replace_existing=True,
        )

        # 3. Vigilante Post-Entreno (Hevy) cada 30 min de 18:00 a 22:00
        # shortcut: comprobación por prompt en lugar de polling directo de base de datos sqlite, suficiente para uso individual
        self.scheduler.add_job(
            self.run_hevy_watcher,
            trigger=CronTrigger(hour="18-22", minute="0,30", timezone=TIMEZONE_MADRID),
            id="hevy_watcher",
            name="Vigilante Post-Entreno Hevy (18:00-22:00)",
            misfire_grace_time=900,
            coalesce=True,
            replace_existing=True,
        )

        # 4. Resumen Financiero Semanal (Sábados 10:00)
        self.scheduler.add_job(
            self.run_weekly_finance,
            trigger=CronTrigger(day_of_week="sat", hour=10, minute=0, timezone=TIMEZONE_MADRID),
            id="weekly_finance",
            name="Resumen Financiero Semanal (Sábados 10:00)",
            misfire_grace_time=7200,
            coalesce=True,
            replace_existing=True,
        )

        self.scheduler.start()
        next_briefing = self.get_next_run("morning_briefing")
        logger.info(
            "Motor Proactivo iniciado (APScheduler). Próximo Morning Briefing: %s",
            next_briefing.strftime("%Y-%m-%d %H:%M:%S %Z") if next_briefing else "N/A",
        )

    def stop(self) -> None:
        """Detiene el planificador si está activo."""
        if self.scheduler.running:
            logger.info("Deteniendo Motor Proactivo...")
            self.scheduler.shutdown(wait=False)

    def get_next_run(self, job_id: str = "morning_briefing") -> Optional[datetime]:
        """Devuelve la fecha y hora de la próxima ejecución programada para un job."""
        job = self.scheduler.get_job(job_id)
        if job and job.next_run_time:
            return job.next_run_time
        return None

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

    async def run_morning_briefing(self, retry_count: int = 0) -> Optional[str]:
        """Genera y despacha el Morning Briefing diario matutino."""
        if self.app.bot_data.get("is_sleeping", False):
            logger.info("Morning Briefing omitido: Alfred se encuentra en modo hibernación.")
            return None

        orchestrator = self.app.bot_data.get("orchestrator")
        user_id = self.app.bot_data.get("allowed_user_id")
        if not orchestrator or not user_id:
            logger.warning(
                "Morning Briefing omitido: orquestador o usuario autorizado no disponible."
            )
            return None

        tone = self.app.bot_data.get("alfred_tone", "jarvis")
        prompt = (
            "Genera el Morning Briefing oficial de hoy. "
            "Consulta los eventos y compromisos de hoy en Google Calendar (gcal_list_events), "
            "y verifica si hay notas o tareas prioritarias para hoy en Obsidian. "
            "Presenta un resumen ejecutivo estructurado con viñetas y emojis, destacando prioridades, horarios y enfoque."
        )

        logger.info("Generando Morning Briefing proactivo (intento %d)...", retry_count + 1)
        try:
            result = await orchestrator.process_user_message(
                text=prompt,
                session_id="morning_briefing",
                tone=tone,
            )
            await self._send_proactive_message(chat_id=user_id, text=result.text)
            logger.info("Morning Briefing despachado con éxito al usuario %s.", user_id)
            return result.text
        except Exception as e:
            logger.error("Error al generar o enviar Morning Briefing: %s", e)
            if retry_count < 3:
                retry_delay = 120 * (retry_count + 1)
                logger.info(
                    "Programando reintento de Morning Briefing en %ds (intento %d/3)...",
                    retry_delay,
                    retry_count + 1,
                )
                self.scheduler.add_job(
                    self.run_morning_briefing,
                    trigger="date",
                    run_date=datetime.now(TIMEZONE_MADRID) + timedelta(seconds=retry_delay),
                    args=[retry_count + 1],
                    id=f"morning_briefing_retry_{retry_count + 1}",
                    replace_existing=True,
                )
            return None

    async def run_evening_review(self) -> Optional[str]:
        """Genera y despacha el Evening Review diario de cierre de jornada."""
        if self.app.bot_data.get("is_sleeping", False):
            logger.info("Evening Review omitido: Alfred se encuentra en modo hibernación.")
            return None

        orchestrator = self.app.bot_data.get("orchestrator")
        user_id = self.app.bot_data.get("allowed_user_id")
        if not orchestrator or not user_id:
            return None

        tone = self.app.bot_data.get("alfred_tone", "jarvis")
        prompt = (
            "Genera el Evening Review de cierre de jornada. "
            "Revisa los compromisos del día de hoy y consulta en Google Calendar el primer evento o cita de mañana por la mañana. "
            "Presenta un balance conciso y elegante para dejar la jornada cerrada y el día de mañana enfocado."
        )

        logger.info("Generando Evening Review proactivo...")
        try:
            result = await orchestrator.process_user_message(
                text=prompt,
                session_id="evening_review",
                tone=tone,
            )
            await self._send_proactive_message(chat_id=user_id, text=result.text)
            logger.info("Evening Review despachado con éxito.")
            return result.text
        except Exception as e:
            logger.error("Error en Evening Review: %s", e)
            return None

    async def run_hevy_watcher(self) -> None:
        """Comprueba silenciosamente si hay un nuevo entrenamiento completado hoy en Hevy."""
        if self.app.bot_data.get("is_sleeping", False):
            return

        orchestrator = self.app.bot_data.get("orchestrator")
        user_id = self.app.bot_data.get("allowed_user_id")
        if not orchestrator or not user_id:
            return

        today_str = datetime.now(TIMEZONE_MADRID).strftime("%Y-%m-%d")
        if self.last_hevy_notified_date == today_str:
            return

        tone = self.app.bot_data.get("alfred_tone", "jarvis")
        prompt = (
            "Comprueba con hevy_query_sql si he completado algún entrenamiento hoy (date(start_time) = date('now', 'localtime')). "
            "Si NO hay ningún entrenamiento registrado hoy, responde únicamente con la palabra exacta 'NO_WORKOUT'. "
            "Si SÍ hay un entrenamiento hoy, resume en 3-4 líneas los datos clave: título, duración, volumen total y mejores marcas (PRs), "
            "felicitándome por la sesión con energía."
        )

        try:
            result = await orchestrator.process_user_message(
                text=prompt,
                session_id="hevy_watcher",
                tone=tone,
            )
            if "NO_WORKOUT" in result.text.strip():
                logger.debug("Hevy watcher: sin nuevo entreno hoy.")
                return

            self.last_hevy_notified_date = today_str
            await self._send_proactive_message(chat_id=user_id, text=result.text)
            logger.info("Hevy watcher: notificación de entrenamiento enviada.")
        except Exception as e:
            logger.warning("Error silencioso en hevy_watcher: %s", e)

    async def run_weekly_finance(self) -> Optional[str]:
        """Genera y envía el Resumen Financiero Semanal los sábados a las 10:00."""
        if self.app.bot_data.get("is_sleeping", False):
            return None

        orchestrator = self.app.bot_data.get("orchestrator")
        user_id = self.app.bot_data.get("allowed_user_id")
        if not orchestrator or not user_id:
            return None

        tone = self.app.bot_data.get("alfred_tone", "jarvis")
        prompt = (
            "Genera el Resumen Financiero Semanal consolidado de cierre de semana. "
            "Consulta con finance_get_summary y finance_list_positions el valor neto total, "
            "las posiciones abiertas y su rentabilidad respecto al precio medio de compra (cost basis). "
            "Presenta un informe patrimonial ejecutivo, estructurado y claro."
        )

        logger.info("Generando Resumen Financiero Semanal proactivo...")
        try:
            result = await orchestrator.process_user_message(
                text=prompt,
                session_id="weekly_finance",
                tone=tone,
            )
            await self._send_proactive_message(chat_id=user_id, text=result.text)
            logger.info("Resumen Financiero Semanal despachado con éxito.")
            return result.text
        except Exception as e:
            logger.error("Error en Resumen Financiero Semanal: %s", e)
            return None
