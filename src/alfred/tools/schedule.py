"""Herramientas internas de recordatorios y tareas programadas (schedule_*)."""

from typing import TYPE_CHECKING, Any, Dict, List

from alfred.llm.types import ToolSpec
from alfred.tools.registry import LocalTool

if TYPE_CHECKING:
    from alfred.proactivity.engine import ProactivityEngine


def build_schedule_tools(engine: "ProactivityEngine") -> List[LocalTool]:
    async def schedule_create(args: Dict[str, Any]) -> str:
        job = await engine.create_job(
            title=str(args.get("title", "Recordatorio")).strip() or "Recordatorio",
            when=str(args.get("when", "")),
            prompt=(str(args["prompt"]).strip() or None) if args.get("prompt") else None,
            message=(str(args["message"]).strip() or None) if args.get("message") else None,
        )
        return f"Tarea programada creada: {engine.describe(job)}"

    async def schedule_list(args: Dict[str, Any]) -> str:
        jobs = await engine.list_jobs()
        if not jobs:
            return "No hay tareas programadas activas."
        return "\n".join(engine.describe(j) for j in jobs)

    async def schedule_cancel(args: Dict[str, Any]) -> str:
        job_id = int(args.get("id", 0))
        if await engine.cancel_job(job_id):
            return f"Tarea #{job_id} cancelada."
        return f"Error: no existe la tarea #{job_id}."

    return [
        LocalTool(
            spec=ToolSpec(
                name="schedule_create",
                description=(
                    "Programa un recordatorio o una tarea para que Alfred escriba al usuario por "
                    "Telegram en el futuro. `when`: fecha ISO 8601 con zona horaria para una sola vez "
                    "o crontab de 5 campos para algo recurrente. Usa `message` para un aviso literal o "
                    "`prompt` si al dispararse hay que consultar herramientas y redactar la respuesta."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "Título corto"},
                        "when": {
                            "type": "string",
                            "description": "2026-11-04T09:00:00+01:00 o '0 9 * * 1'",
                        },
                        "message": {"type": "string", "description": "Texto literal del aviso"},
                        "prompt": {
                            "type": "string",
                            "description": "Instrucción autocontenida a ejecutar al dispararse",
                        },
                    },
                    "required": ["title", "when"],
                },
            ),
            handler=schedule_create,
        ),
        LocalTool(
            spec=ToolSpec(
                name="schedule_list",
                description="Lista los recordatorios y tareas programadas activas con su próxima ejecución.",
                parameters={},
            ),
            handler=schedule_list,
        ),
        LocalTool(
            spec=ToolSpec(
                name="schedule_cancel",
                description="Cancela una tarea programada por su id (ver schedule_list).",
                parameters={
                    "type": "object",
                    "properties": {"id": {"type": "integer", "description": "Id de la tarea"}},
                    "required": ["id"],
                },
            ),
            handler=schedule_cancel,
        ),
    ]
