"""Herramienta interna de búsqueda híbrida (léxica + semántica) sobre el Segundo Cerebro (ADR-033)."""

import json
from typing import Any, Dict, List

from alfred.llm.types import ToolSpec
from alfred.tools.registry import LocalTool
from alfred.vault.index import HybridVaultIndex


def build_vault_tools(vault_index: HybridVaultIndex) -> List[LocalTool]:
    """Construye la herramienta interna `vault_semantic_search` respaldada por `HybridVaultIndex`."""

    async def _vault_semantic_search(args: Dict[str, Any]) -> str:
        query = str(args.get("query") or "").strip()
        if not query:
            return json.dumps({"results": [], "error": "Consulta vacía."}, ensure_ascii=False)
        folder = str(args.get("folder") or "").strip()
        try:
            limit = int(args.get("limit", 5))
        except (TypeError, ValueError):
            limit = 5
        limit = max(1, min(limit, 10))

        try:
            hits = await vault_index.search(
                query,
                limit=limit,
                folder=folder,
                mode="hybrid",
                semantic_timeout_seconds=5.0,
            )
        except ValueError as exc:
            return json.dumps({"results": [], "error": str(exc)}, ensure_ascii=False)

        payload = {
            "query": query,
            "count": len(hits),
            "results": [
                {
                    "path": h.rel_path,
                    "title": h.title,
                    "heading": h.heading,
                    "match_kind": h.match_kind,
                    "score": h.score,
                    "snippet": h.snippet,
                }
                for h in hits
            ],
        }
        return json.dumps(payload, indent=1, ensure_ascii=False)

    return [
        LocalTool(
            spec=ToolSpec(
                name="vault_semantic_search",
                description=(
                    "Búsqueda híbrida (semántica + texto completo FTS5) en el Segundo Cerebro "
                    "(Obsidian). Úsala para preguntas conceptuales o cuando `vault_search` no "
                    "encuentre la palabra exacta (p. ej. sinónimos o ideas relacionadas). "
                    "Devuelve las notas más relevantes con su ruta y extracto; abre la nota "
                    "completa con `vault_read_note` si hace falta."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Concepto o pregunta breve a buscar en el vault.",
                        },
                        "folder": {
                            "type": "string",
                            "description": "Carpeta relativa opcional para acotar la búsqueda (ej. '02_Areas').",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Máximo de notas a devolver (1-10, por defecto 5).",
                        },
                    },
                    "required": ["query"],
                },
            ),
            handler=_vault_semantic_search,
        )
    ]
