"""Utilidades de formateo seguro y partición de mensajes para Telegram."""

import html
import re
from typing import List

WEEKDAYS_SHORT = ("lun", "mar", "mié", "jue", "vie", "sáb", "dom")


def spanish_number(value: float, decimals: int = 0) -> str:
    """Número con punto de miles y coma decimal («12.345,67»)."""
    return f"{value:,.{decimals}f}".replace(",", "_").replace(".", ",").replace("_", ".")


def escape_html(text: str) -> str:
    """Escapa caracteres especiales para su uso en mensajes HTML de Telegram."""
    return html.escape(text, quote=False)


def strip_html_tags(text: str) -> str:
    """Elimina etiquetas HTML y decodifica entidades para fallback a texto plano."""
    clean = re.sub(r"<[^>]+>", "", text)
    return html.unescape(clean)


def markdown_to_telegram_html(text: str) -> str:
    """Convierte Markdown estándar (generado por el LLM) a HTML válido y enriquecido para Telegram.

    Transformaciones aplicadas:
    - Bloques de código (```lang ... ```): <pre><code class="language-lang">...</code></pre>
    - Código inline (`...`): <code>...</code>
    - Encabezados (#, ##, ###): <b>...</b>
    - Negritas (**...** o __...__): <b>...</b>
    - Cursivas (*...* o _..._): <i>...</i>
    - Tachado (~~...~~): <s>...</s>
    - Enlaces ([texto](url)): <a href="url">texto</a>
    - Listas de viñetas (* o -): • con sangría preservada
    - Escapado estricto de entidades HTML (<, >, &) fuera de las etiquetas generadas.
    """
    if not text:
        return ""

    # 1. Extraer y proteger bloques de código multilinea
    code_blocks: List[str] = []

    def _save_code_block(match: re.Match) -> str:
        lang = match.group(1).strip()
        code = match.group(2)
        idx = len(code_blocks)
        escaped_code = html.escape(code.rstrip(), quote=False)
        if lang:
            tag = f'<pre><code class="language-{html.escape(lang, quote=True)}">{escaped_code}</code></pre>'
        else:
            tag = f"<pre><code>{escaped_code}</code></pre>"
        code_blocks.append(tag)
        return f"ALFRED_CODE_BLOCK_{idx}_TOKEN"

    text = re.sub(
        r"```([a-zA-Z0-9_\-\+]*)\n(.*?)```",
        _save_code_block,
        text,
        flags=re.DOTALL,
    )

    # 2. Extraer y proteger código inline
    inline_codes: List[str] = []

    def _save_inline_code(match: re.Match) -> str:
        code = match.group(1)
        idx = len(inline_codes)
        inline_codes.append(f"<code>{html.escape(code, quote=False)}</code>")
        return f"ALFRED_INLINE_CODE_{idx}_TOKEN"

    text = re.sub(r"`([^`\n]+)`", _save_inline_code, text)

    # 3. Escapar caracteres HTML en el texto libre restante
    text = html.escape(text, quote=False)

    # 4. Viñetas de listas: transformar '* ' o '- ' a '• ' (antes de negritas/cursivas)
    text = re.sub(r"(?m)^(\s*)[\*\-]\s+", r"\1• ", text)

    # 5. Encabezados Markdown (#, ##, ###) -> negritas destacadas
    text = re.sub(r"(?m)^#{1,6}\s*(.+)$", r"<b>\1</b>", text)

    # 6. Negritas: **texto** o __texto__
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.DOTALL)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text, flags=re.DOTALL)

    # 7. Cursivas: *texto* o _texto_ (evitando snake_case en variables)
    text = re.sub(r"(?<!\w)\*([^*\n]+?)\*(?!\w)", r"<i>\1</i>", text)
    text = re.sub(r"(?<!\w)_([^_\n]+?)_(?!\w)", r"<i>\1</i>", text)

    # 8. Tachado: ~~texto~~
    text = re.sub(r"~~(.+?)~~", r"<s>\1</s>", text)

    # 9. Enlaces Markdown: [texto](url)
    text = re.sub(
        r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
        r'<a href="\2">\1</a>',
        text,
    )

    # 10. Restaurar bloques de código y código inline protegidos
    for idx, block in enumerate(code_blocks):
        text = text.replace(f"ALFRED_CODE_BLOCK_{idx}_TOKEN", block)
    for idx, code in enumerate(inline_codes):
        text = text.replace(f"ALFRED_INLINE_CODE_{idx}_TOKEN", code)

    return text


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
