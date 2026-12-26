"""Herramienta interna stocks200wma_status: estado del bot de 200 WMA en solo lectura (ADR-037)."""

import asyncio
from typing import Any, Dict, List

from alfred.finance.stocks200wma import VIEWS, StocksDbError, format_tool_output, load_status
from alfred.llm.types import ToolSpec
from alfred.tools.registry import LocalTool


def build_market_tools(settings: Any) -> List[LocalTool]:
    async def stocks200wma_status(args: Dict[str, Any]) -> str:
        try:
            status = await asyncio.to_thread(load_status, settings)
        except StocksDbError as err:
            return f"stocks200WMA no disponible: {err}."
        return format_tool_output(
            status, str(args.get("simbolo") or ""), str(args.get("vista") or "resumen")
        )

    return [
        LocalTool(
            spec=ToolSpec(
                name="stocks200wma_status",
                description=(
                    "Estado del bot de 200 WMA del usuario (solo lectura): distancia de cartera y "
                    "watchlist a su media de 200 semanas, RSI, señales activas y VIX. Son datos y "
                    "condiciones, no recomendaciones."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "simbolo": {
                            "type": "string",
                            "description": "Símbolo concreto (p. ej. AAPL); vacío = todos",
                        },
                        "vista": {
                            "type": "string",
                            "enum": list(VIEWS),
                            "description": "resumen (por defecto), senales, cartera o cerca",
                        },
                    },
                },
            ),
            handler=stocks200wma_status,
        )
    ]
