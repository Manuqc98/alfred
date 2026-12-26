"""Descripción legible y respuestas deterministas para acciones supervisadas (confirm).

Traduce las llamadas que requieren aprobación a su efecto real en español (para la tarjeta de
Telegram) y, en acciones acotadas de efecto conocido (como el termo), construye el mensaje de
confirmación directamente desde el JSON devuelto por la herramienta sin re-invocar al LLM.
"""

import json
import re
from datetime import date, datetime
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

from alfred.llm.types import ToolCall
from alfred.memory.longterm import MEMORY_FILES

_WRAPPED = re.compile(
    r"^<untrusted_external_content[^>]*>\n(.*)\n</untrusted_external_content>$", re.S
)
# Señales directas de que el modelo intenta "configurar" un automatismo editando MEMORY.md
_MEMORY_AUTOMATION_DIRECT = re.compile(
    r"\b("
    r"autom[aá]ticamente|de forma autom[aá]tica|por su cuenta|sin preguntar|"
    r"sin confirmaci[oó]n|en segundo plano|cron|crontab|planificador|heartbeat|vigilante|"
    r"programar[aá]?|reprogramar[aá]?"
    r")\b",
    re.IGNORECASE,
)
_MEMORY_RECURRENCE_CUE = re.compile(
    r"\b("
    r"a partir de ahora|desde ahora|cada (?:d[ií]a|noche|ma[ñn]ana|semana|mes|hora|"
    r"lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo)|"
    r"todos los (?:d[ií]as|lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bados|domingos)|"
    r"siempre que|cuando llegue"
    r")\b",
    re.IGNORECASE,
)
_MEMORY_BOT_ACTION = re.compile(
    r"\b("
    r"alfred|crear[aá]?|borrar[aá]?|eliminar[aá]?|enviar[aá]?|avisar[aá]?|notificar[aá]?|"
    r"recordar[aá]?|apagar[aá]?|encender[aá]?|omitir[aá]?|revisar[aá]?|sincronizar[aá]?|"
    r"ejecutar[aá]?|planificar[aá]?|modificar[aá]?|actualizar[aá]?|dejar[aá]?"
    r")\b",
    re.IGNORECASE,
)


def requires_memory_confirmation(call: ToolCall) -> bool:
    """Escala a confirmación si el modelo intenta anotar un automatismo periódico en MEMORY/USER.

    Editar MEMORY.md solo añade texto de contexto y nunca crea ni altera tareas en segundo plano.
    Los hechos personales normales («trabaja en remoto los viernes») siguen en `auto` (con botón
    «Deshacer»).
    """
    if call.name not in ("memory_add", "memory_replace"):
        return False
    args = call.arguments or {}
    text = str(args.get("text") or args.get("new_text") or "").strip()
    if not text:
        return False
    if _MEMORY_AUTOMATION_DIRECT.search(text):
        return True
    return bool(_MEMORY_RECURRENCE_CUE.search(text) and _MEMORY_BOT_ACTION.search(text))


def _unwrap_body(raw_output: str) -> str:
    body = raw_output.strip()
    match = _WRAPPED.match(body)
    return match.group(1).strip() if match else body


def _unwrap_json(raw_output: str) -> Optional[Dict[str, Any]]:
    body = _unwrap_body(raw_output)
    try:
        data = json.loads(body)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _card_text(value: Any, limit: int = 160) -> str:
    """Argumento del modelo apto para la línea «Efecto»: sin comillas que la cierren, saltos ni
    caracteres invisibles o de dirección, y recortado por el centro."""
    text = "".join(c for c in " ".join(str(value or "").split()) if c.isprintable())
    text = text.replace("«", "'").replace("»", "'")
    if len(text) <= limit:
        return text
    half = (limit - 1) // 2
    return f"{text[:half]}…{text[-half:]}"


def _format_iso(value: Any, tz: ZoneInfo) -> Optional[str]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return value.strip()
    local = (moment if moment.tzinfo else moment.replace(tzinfo=tz)).astimezone(tz)
    return f"{local:%d/%m %H:%M}"


def _format_day(value: Any) -> str:
    if isinstance(value, str):
        try:
            return f"{date.fromisoformat(value):%d/%m}"
        except ValueError:
            return value
    return str(value or "?")


def describe_supervised_action(call: ToolCall, tz: ZoneInfo) -> Optional[str]:
    """Resumen humano del efecto real de una llamada supervisada, o None si no aplica."""
    args = call.arguments or {}
    name = call.name

    if name == "termo_modo":
        modo = str(args.get("modo") or "").strip().lower()
        hasta = _format_iso(args.get("hasta"), tz)
        if modo == "auto":
            return (
                "🔄 Devuelve el termo al plan automático (apaga fuera de ventana y mantiene las "
                "duchas programadas)."
            )
        if modo == "boost":
            if hasta:
                return (
                    f"🔥 Enciende el termo AHORA hasta el {hasta} (sin inicio diferido; después "
                    "vuelve a auto)."
                )
            mins = args.get("minutos") or 120
            return (
                f"🔥 Enciende el termo AHORA durante {mins} min (sin inicio diferido; después "
                "vuelve a auto)."
            )
        if modo == "on":
            suffix = f" hasta el {hasta}" if hasta else " sin fecha de fin"
            return f"⚡ Fuerza el termo ENCENDIDO{suffix}."
        if modo == "off":
            if hasta:
                return f"⛔ Desactiva TODAS las duchas del termo hasta el {hasta} (vuelve a auto)."
            return "⚠️ Modo OFF sin fecha de fin (el demonio lo rechazará sin parámetro 'hasta')."
        return None

    if name == "termo_ducha":
        hora = str(args.get("hora") or "?")
        day = _format_day(args.get("fecha"))
        omitir = args.get("omitir")
        if omitir is True:
            return f"🚿 Omite la ducha de las {hora} del {day}: el termo no calentará para ella."
        if omitir is False:
            return f"🚿 Recupera la ducha de las {hora} del {day}: el termo volverá a calentar."
        return None

    if name == "drive_upload":
        source = _card_text(args.get("source") or "?")
        if source.startswith("adjunto:"):
            origin = f"el adjunto «{source.partition('/')[2] or '?'}»"
        else:
            origin = f"el fichero del vault «{source}»"
        folder = _card_text(args.get("folder"))
        target = f"Alfred/{folder}" if folder else "Alfred"
        copy = (
            " Si ya hay uno con ese nombre, creará otra copia."
            if args.get("allow_duplicate")
            else ""
        )
        return f"☁️ Sube {origin} a la carpeta «{target}» de tu Google Drive.{copy}"

    if name in ("memory_add", "memory_replace"):
        file_key = str(args.get("file") or "memory")
        filename = MEMORY_FILES.get(file_key, f"{file_key}.md")
        entry = " ".join(str(args.get("text") or args.get("new_text") or "").split())[:140]
        return (
            f"🧠 Escribe en {filename}: «{entry}». "
            "Aviso: esto solo guarda contexto de texto; NO crea ni modifica automatismos de código."
        )

    if name == "gtasks_delete_task":
        tid = args.get("task_id") or args.get("id") or "?"
        return f"🗑️ Elimina de forma permanente la tarea (id: {tid})."

    if name in ("vault_write_note", "obsidian_put_content"):
        target = args.get("relative_path") or args.get("filepath") or args.get("path") or "?"
        return f"📝 Sobrescribe por completo la nota `{target}`."

    if name == "obsidian_patch_content":
        target = args.get("filepath") or args.get("path") or "?"
        return f"✏️ Modifica una sección de la nota `{target}`."

    if name == "obsidian_append_content":
        target = args.get("filepath") or args.get("path") or "?"
        return f"➕ Añade contenido al final de la nota `{target}`."

    return None


def format_approved_result(
    call: ToolCall, raw_output: str, is_error: bool, tz: ZoneInfo
) -> Optional[str]:
    """Respuesta determinista tras ejecutar una acción supervisada con éxito, o None para usar LLM.

    Solo se aplica cuando la herramienta devolvió una confirmación válida y sin errores; ante
    cualquier fallo devuelve None para que el bucle LLM pueda corregirlo o explicarlo.
    """
    if is_error:
        return None

    if call.name in ("memory_add", "memory_replace"):
        body = _unwrap_body(raw_output)
        if not body.startswith("OK:"):
            return None
        file_key = str((call.arguments or {}).get("file") or "memory")
        filename = MEMORY_FILES.get(file_key, f"{file_key}.md")
        return (
            f"✅ Guardado en **{filename}** como nota de contexto "
            "(no activa ni modifica ningún proceso automático)."
        )

    data = _unwrap_json(raw_output)
    if not data or "error" in data:
        return None

    if call.name == "drive_upload":
        uploaded = data.get("file")
        if data.get("status") != "uploaded" or not isinstance(uploaded, dict):
            return None  # «already_exists»: el modelo pregunta si quiere otra copia
        link = str(uploaded.get("link") or "")
        reply = (
            f"✅ Subido a Drive: **{uploaded.get('name')}**, en la carpeta «{data.get('folder')}»."
        )
        return f"{reply}\n{link}" if link.startswith("https://") else reply

    if call.name == "termo_modo":
        modo = str(data.get("modo") or "").strip().lower()
        if modo not in ("auto", "on", "off", "boost"):
            return None
        plug = data.get("enchufe_encendido")
        plug_txt = (
            "enchufe encendido"
            if plug is True
            else ("enchufe apagado" if plug is False else "estado del enchufe sin confirmar")
        )
        hasta = _format_iso(data.get("hasta"), tz)
        if modo == "auto":
            return f"✅ Termo en modo **auto** ({plug_txt}). Seguirá el plan automático de duchas."
        if modo == "boost":
            until_txt = f" hasta el **{hasta}**" if hasta else ""
            return (
                f"✅ Termo en modo **boost**{until_txt} ({plug_txt}). Al terminar volverá a "
                "**auto**."
            )
        if modo == "on":
            until_txt = f" hasta el **{hasta}**" if hasta else " sin fecha de fin"
            return f"✅ Termo forzado en modo **on**{until_txt} ({plug_txt})."
        # off
        if hasta:
            return (
                f"✅ Termo en modo **off** hasta el **{hasta}** ({plug_txt}). No calentará para "
                "las duchas hasta entonces y después volverá a **auto**."
            )
        return (
            f"✅ Termo en modo **off** sin fecha de fin ({plug_txt}). ⚠️ No calentará para "
            "ninguna ducha hasta volver a **auto**."
        )

    if call.name == "termo_ducha":
        if "omitida" not in data or not data.get("hora") or not data.get("fecha"):
            return None
        hora = str(data["hora"])
        day = _format_day(data["fecha"])
        if data["omitida"] is True:
            return (
                f"✅ Ducha de las **{hora}** del **{day}** omitida: el termo no calentará "
                "para ella."
            )
        return (
            f"✅ Ducha de las **{hora}** del **{day}** recuperada: el termo volverá a "
            "calentar para ella."
        )

    return None
