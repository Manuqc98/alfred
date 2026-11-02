"""Tests para utilidades de formato y partición de mensajes."""

from norberto.gateway.formatting import escape_html, split_long_message


def test_escape_html():
    """Verifica el escapado de caracteres HTML."""
    raw = "<hello> & 'world' \"test\""
    escaped = escape_html(raw)
    assert "<" not in escaped
    assert ">" not in escaped
    assert "&lt;hello&gt; &amp; 'world' \"test\"" == escaped


def test_split_long_message_empty():
    """Mensaje vacío o None devuelve lista vacía."""
    assert split_long_message("") == []


def test_split_long_message_short():
    """Mensajes dentro del límite no se fragmentan."""
    text = "Hola Norberto, ¿qué tal?"
    assert split_long_message(text, max_length=100) == [text]


def test_split_long_message_by_paragraphs():
    """Fragmenta preferentemente por saltos de párrafo doble."""
    p1 = "Párrafo 1 con información importante."
    p2 = "Párrafo 2 con más detalles relevantes."
    text = f"{p1}\n\n{p2}"

    chunks = split_long_message(text, max_length=50)
    assert len(chunks) == 2
    assert chunks[0] == p1
    assert chunks[1] == p2


def test_split_long_message_by_lines():
    """Si no hay párrafos dobles, fragmenta por líneas."""
    line1 = "Línea 1 bastante larga que casi llena el buffer"
    line2 = "Línea 2 con otro contenido"
    text = f"{line1}\n{line2}"

    chunks = split_long_message(text, max_length=55)
    assert len(chunks) == 2
    assert chunks[0] == line1
    assert chunks[1] == line2


def test_split_long_message_by_words():
    """Si no hay saltos de línea, fragmenta por espacios."""
    words = "uno dos tres cuatro cinco seis siete ocho nueve diez"
    chunks = split_long_message(words, max_length=20)
    for c in chunks:
        assert len(c) <= 20
    assert " ".join(chunks) == words


def test_split_long_message_forced_cut():
    """Si una sola palabra excede max_length, realiza corte forzado."""
    huge_word = "A" * 100
    chunks = split_long_message(huge_word, max_length=30)
    assert len(chunks) == 4
    assert "".join(chunks) == huge_word
    for c in chunks:
        assert len(c) <= 30


def test_markdown_to_telegram_html_conversion():
    """Verifica que el markdown del LLM se convierta a HTML nativo y limpio de Telegram."""
    from norberto.gateway.formatting import markdown_to_telegram_html

    sample_md = (
        "### 🏋️ Rutinas en Hevy\n"
        '* **"Lunes — Fuerza"**\n'
        "* Item con `codigo_inline` y [enlace](https://example.com)\n\n"
        "```python\n"
        "def test():\n"
        "    return 1 < 2\n"
        "```"
    )

    html_out = markdown_to_telegram_html(sample_md)

    # 1. Encabezados convertidos a <b>
    assert "<b>🏋️ Rutinas en Hevy</b>" in html_out
    assert "###" not in html_out

    # 2. Negritas convertidas a <b>
    assert '<b>"Lunes — Fuerza"</b>' in html_out
    assert "**" not in html_out

    # 3. Viñetas convertidas a •
    assert '• <b>"Lunes — Fuerza"</b>' in html_out

    # 4. Código inline y bloques protegidos y escapados
    assert "<code>codigo_inline</code>" in html_out
    assert (
        '<pre><code class="language-python">def test():\n    return 1 &lt; 2</code></pre>'
        in html_out
    )

    # 5. Enlaces HTML
    assert '<a href="https://example.com">enlace</a>' in html_out


def test_strip_html_tags():
    """Verifica el fallback de eliminación de etiquetas HTML."""
    from norberto.gateway.formatting import strip_html_tags

    html_text = "<b>Texto en negrita</b> y <code>código</code> con &amp; y &lt;tag&gt;"
    stripped = strip_html_tags(html_text)
    assert stripped == "Texto en negrita y código con & y <tag>"
