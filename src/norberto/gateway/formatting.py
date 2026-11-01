"""Utilidades de formateo seguro y partición de mensajes para Telegram."""

import html
from typing import List


def escape_html(text: str) -> str:
    """Escapa caracteres especiales para su uso en mensajes HTML de Telegram."""
    return html.escape(text, quote=False)


def split_long_message(text: str, max_length: int = 4096) -> List[str]:
    """Divide un mensaje extenso en fragmentos menores o iguales a max_length.

    Prioriza cortes en:
    1. Saltos de párrafo dobles ('\n\n')
    2. Saltos de línea simples ('\n')
    3. Espacios en blanco (' ')
    4. Corte directo si una sola palabra excede max_length.
    """
    if not text:
        return []

    if len(text) <= max_length:
        return [text]

    chunks: List[str] = []
    remaining = text

    while remaining:
        if len(remaining) <= max_length:
            chunks.append(remaining)
            break

        # Buscar el mejor punto de corte dentro del límite max_length
        candidate = remaining[:max_length]

        # 1. Intentar cortar por párrafo doble
        cut_idx = candidate.rfind("\n\n")
        if cut_idx != -1 and cut_idx > 0:
            chunks.append(remaining[:cut_idx].strip())
            remaining = remaining[cut_idx + 2 :].lstrip()
            continue

        # 2. Intentar cortar por salto de línea simple
        cut_idx = candidate.rfind("\n")
        if cut_idx != -1 and cut_idx > 0:
            chunks.append(remaining[:cut_idx].strip())
            remaining = remaining[cut_idx + 1 :].lstrip()
            continue

        # 3. Intentar cortar por espacio
        cut_idx = candidate.rfind(" ")
        if cut_idx != -1 and cut_idx > 0:
            chunks.append(remaining[:cut_idx].strip())
            remaining = remaining[cut_idx + 1 :].lstrip()
            continue

        # 4. Corte forzado por longitud si no hay espacios ni saltos
        chunks.append(candidate)
        remaining = remaining[max_length:]

    return [c for c in chunks if c]
