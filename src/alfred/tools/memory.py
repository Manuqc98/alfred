"""Herramientas internas de memoria a largo plazo y búsqueda en conversaciones pasadas."""

import json
from pathlib import Path
from typing import Any, Dict, List

from alfred.llm.types import ToolSpec
from alfred.memory.db import search_messages
from alfred.memory.longterm import LongTermMemory
from alfred.tools.registry import LocalTool

_FILE_PARAM = {
    "type": "string",
    "enum": ["user", "memory"],
    "description": "'user' = perfil del usuario (USER.md); 'memory' = hechos duraderos (MEMORY.md)",
}


def build_memory_tools(memory: LongTermMemory) -> List[LocalTool]:
    """Herramientas memory_add / memory_replace / memory_remove sobre los ficheros del vault."""

    async def memory_add(args: Dict[str, Any]) -> str:
        return memory.add(str(args.get("file", "memory")), str(args.get("text", "")))

    async def memory_replace(args: Dict[str, Any]) -> str:
        return memory.replace(
            str(args.get("file", "memory")),
            str(args.get("old_text", "")),
            str(args.get("new_text", "")),
        )

    async def memory_remove(args: Dict[str, Any]) -> str:
        return memory.remove(str(args.get("file", "memory")), str(args.get("text", "")))

    return [
        LocalTool(
            spec=ToolSpec(
                name="memory_add",
                description=(
                    "Guarda un hecho o preferencia DURADERA del usuario en su memoria a largo plazo "
                    "(visible en cada conversación). Una frase breve por hecho."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "file": _FILE_PARAM,
                        "text": {"type": "string", "description": "Hecho a recordar"},
                    },
                    "required": ["file", "text"],
                },
            ),
            handler=memory_add,
        ),
        LocalTool(
            spec=ToolSpec(
                name="memory_replace",
                description="Corrige un fragmento existente de la memoria a largo plazo.",
                parameters={
                    "type": "object",
                    "properties": {
                        "file": _FILE_PARAM,
                        "old_text": {"type": "string", "description": "Fragmento exacto actual"},
                        "new_text": {"type": "string", "description": "Texto corregido"},
                    },
                    "required": ["file", "old_text", "new_text"],
                },
            ),
            handler=memory_replace,
        ),
        LocalTool(
            spec=ToolSpec(
                name="memory_remove",
                description="Elimina de la memoria a largo plazo la línea que contiene el fragmento indicado.",
                parameters={
                    "type": "object",
                    "properties": {
                        "file": _FILE_PARAM,
                        "text": {"type": "string", "description": "Fragmento de la línea a borrar"},
                    },
                    "required": ["file", "text"],
                },
            ),
            handler=memory_remove,
        ),
    ]


def build_search_tools(db_path: Path) -> List[LocalTool]:
    """Herramienta conversation_search sobre el índice FTS5 del historial."""

    async def conversation_search(args: Dict[str, Any]) -> str:
        limit = max(1, min(int(args.get("limit", 8) or 8), 20))
        results = await search_messages(db_path, str(args.get("query", "")), limit=limit)
        return json.dumps({"count": len(results), "results": results}, ensure_ascii=False, indent=2)

    return [
        LocalTool(
            spec=ToolSpec(
                name="conversation_search",
                description=(
                    "Busca en todas las conversaciones pasadas con el usuario (incluidas las archivadas "
                    "con /clear). Devuelve fecha, autor y fragmento. Usa palabras clave concretas."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Palabras clave"},
                        "limit": {"type": "integer", "description": "Máximo de resultados (1-20)"},
                    },
                    "required": ["query"],
                },
            ),
            handler=conversation_search,
        )
    ]
