"""Herramienta interna gym_plan_week: lanza el planificador semanal de gimnasio (ADR-022).

El modelo de la conversación no diseña la semana: solo pide el plan, que se prepara en
segundo plano y llega en un mensaje aparte.
"""

from datetime import datetime
from typing import Any, Dict, List
from zoneinfo import ZoneInfo

from alfred.gym.plan import week_label, week_monday
from alfred.llm.types import ToolSpec
from alfred.tools.registry import LocalTool


def start_planning(application: Any, semana: str = "", indicaciones: str = "") -> str:
    """Lanza el planificador como tarea de la Application y devuelve qué se ha hecho."""
    planner = application.bot_data.get("gym_planner")
    chat_id = application.bot_data.get("allowed_user_id")
    if not planner or not chat_id:
        return "El planificador de gimnasio no está activo."
    if planner.busy:
        return "Ya hay una semana de gimnasio planificándose: el plan llegará en un mensaje aparte."
    tz = ZoneInfo(str(application.bot_data.get("timezone") or "Europe/Madrid"))
    monday = week_monday(semana, datetime.now(tz).date())
    application.create_task(
        planner.run_and_deliver(application.bot, int(chat_id), monday, indicaciones)
    )
    return (
        f"Planificación de la semana {week_label(monday)} en marcha con {planner.model_label}. "
        "El plan llegará en un mensaje aparte en uno o dos minutos."
    )


def build_gym_tools(application: Any) -> List[LocalTool]:
    async def gym_plan_week(args: Dict[str, Any]) -> str:
        started = start_planning(
            application, str(args.get("semana") or ""), str(args.get("indicaciones") or "")
        )
        return started + " No crees rutinas ni eventos de gimnasio por tu cuenta."

    return [
        LocalTool(
            spec=ToolSpec(
                name="gym_plan_week",
                description=(
                    "Diseña y crea la semana de gimnasio completa: rutinas de Hevy en su carpeta "
                    "«Semana …», eventos de Calendar y nota en el vault. La prepara un modelo "
                    "capaz con el historial, las notas y el calendario, y el código la valida. "
                    "Úsala siempre que el usuario pida las rutinas o el plan de la semana, o "
                    "rehacerlos; no los montes tú con hevy_create_routine. Rehacer una semana "
                    "sustituye la anterior."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "semana": {
                            "type": "string",
                            "description": "«siguiente» (por defecto) o «actual»",
                        },
                        "indicaciones": {
                            "type": "string",
                            "description": "Lo que pida el usuario para esa semana, con sus palabras",
                        },
                    },
                },
            ),
            handler=gym_plan_week,
        )
    ]
