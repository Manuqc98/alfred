"""Herramienta interna vault_append (captura append-only en el vault)."""

from typing import Any, Dict, List

from alfred.llm.types import ToolSpec
from alfred.tools.registry import LocalTool
from alfred.vault.capture import VaultWriter


def build_capture_tools(writer: VaultWriter) -> List[LocalTool]:
    async def vault_append(args: Dict[str, Any]) -> str:
        note = args.get("note") or None
        written = writer.append(str(args.get("text", "")), note=str(note) if note else None)
        return f"Añadido al final de '{written}'."

    return [
        LocalTool(
            spec=ToolSpec(
                name="vault_append",
                description=(
                    "Añade texto al FINAL de una nota del vault sin sobrescribir nada (no requiere "
                    "confirmación). Sin `note`, va a la nota diaria del inbox o a la nota asociada a "
                    "su hashtag (#idea, #gasto, #leer…). Úsalo para capturas rápidas: ideas, gastos, "
                    "enlaces, apuntes. Solo admite el inbox y las notas de captura configuradas; para "
                    "otras notas usa vault_write_note."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "text": {"type": "string", "description": "Contenido a añadir (Markdown)"},
                        "note": {
                            "type": "string",
                            "description": "Ruta relativa opcional de la nota .md destino",
                        },
                    },
                    "required": ["text"],
                },
            ),
            handler=vault_append,
        )
    ]
