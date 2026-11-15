"""Herramienta interna health_summary: datos del reloj ya resumidos en código (ADR-019)."""

from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List
from zoneinfo import ZoneInfo

from alfred.health.summary import night_summary, week_summary
from alfred.llm.types import ToolSpec
from alfred.tools.registry import LocalTool


def build_health_tools(db_path: Path, timezone: str) -> List[LocalTool]:
    tz = ZoneInfo(timezone)

    async def health_summary(args: Dict[str, Any]) -> str:
        raw = str(args.get("fecha") or "").strip()
        try:
            day = date.fromisoformat(raw) if raw else datetime.now(tz).date()
        except ValueError:
            return f"Fecha no válida: {raw!r} (AAAA-MM-DD)."
        # Solo resúmenes calculados en código: ninguna cifra ni texto llega tal cual del móvil
        night = await night_summary(db_path, day, tz)
        week = await week_summary(db_path, day, tz)
        if not night and not week:
            return f"No hay datos del reloj hasta el {day:%d/%m/%Y}."
        parts = []
        if night:
            parts.append(f"Día {day:%d/%m/%Y}:\n{night}")
        if week:
            parts.append(f"Últimos 7 días frente a los 7 anteriores:\n{week}")
        return "\n\n".join(parts)

    return [
        LocalTool(
            spec=ToolSpec(
                name="health_summary",
                description=(
                    "Datos del reloj del usuario ya resumidos: sueño y siestas, pulso en reposo, "
                    "HRV, pasos y entrenos del día y de los últimos 7 días frente a los 7 "
                    "anteriores. Consúltalo antes de recomendar sobre nutrición, sueño, descanso, "
                    "actividad o entreno."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "fecha": {
                            "type": "string",
                            "description": "Día de referencia AAAA-MM-DD (por defecto, hoy)",
                        },
                    },
                },
            ),
            handler=health_summary,
        )
    ]
