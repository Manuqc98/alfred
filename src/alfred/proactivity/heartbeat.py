"""Deduplicación determinista y validación de alertas del Heartbeat (ADR-024).

Mantiene en `kv_state` (`heartbeat_seen_email_ids`) los identificadores de los correos ya
evaluados para no volver a invocar al LLM ni repetir alertas sobre un mismo correo sin leer.
Cuando llegan correos nuevos, el LLM responde en JSON estricto eligiendo solo `id` existentes y
el aviso de Telegram se formatea en código con el remitente y asunto reales de Gmail.
"""

import json
import re
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from alfred.proactivity.briefing_data import (
    UnreadEmail,
    format_email_bullets,
    parse_llm_json,
    validate_email_picks,
)
from alfred.proactivity.watch import ButtonRow, WatchAlert, WatchOutcome, dump_json
from alfred.vault.archive import ARCHIVE_SUFFIXES

HEARTBEAT_SEEN_IDS_KEY = "heartbeat_seen_email_ids"
HEARTBEAT_RECENT_KEY = "heartbeat_recent"
HEARTBEAT_MAX_SEEN_IDS = 200
HEARTBEAT_MAX_RECENT = 3
# Puente Gmail → #archivar (ADR-041)
MAX_ATTACHMENT_EMAILS = 3
MAX_ATTACHMENT_BUTTONS = 3
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
ATTACHMENT_LABEL_CHARS = 28
_MESSAGE_ID = re.compile(r"^[0-9a-f]{8,32}$")
_PART_ID = re.compile(r"^\d+(\.\d+){0,4}$")

_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)


def checklist_only_email(checklist: str) -> bool:
    """Si todos los puntos de la checklist del heartbeat son de correo (citan gmail_list_unread)."""
    items = [
        line
        for line in _HTML_COMMENT.sub("", checklist).splitlines()
        if line.lstrip().startswith(("-", "*"))
    ]
    return bool(items) and all("gmail_list_unread" in item for item in items)


def no_unread_email(data: str) -> bool:
    """Si gmail_list_unread, la única fuente del heartbeat, respondió sin correos.

    Ante cualquier duda (un error, otro formato u otra fuente en los datos) devuelve False y el
    heartbeat consulta al LLM como siempre.
    """
    start, end = data.find("{"), data.rfind("}")
    if start < 0:
        return False
    try:
        result = json.loads(data[start : end + 1])
    except ValueError:
        return False
    return isinstance(result, dict) and result.get("count") == 0


def append_recent(recent: Sequence[str], now: datetime, text: str) -> List[str]:
    """Añade un resumen corto del último aviso y conserva solo los más recientes."""
    return (list(recent) + [f"{now:%d/%m %H:%M} {text[:200]}"])[-HEARTBEAT_MAX_RECENT:]


def attachment_buttons(
    listings: Sequence[Tuple[str, Optional[Mapping[str, Any]]]],
) -> Tuple[ButtonRow, ...]:
    """Botones «🗂️ Archivar» para los adjuntos archivables de los correos avisados.

    `listings` son pares (id del mensaje, respuesta de `gmail_list_attachments`). Solo tipos de
    `#archivar` y hasta 20 MB; como mucho `MAX_ATTACHMENT_BUTTONS`, uno por fila.
    """
    rows: List[ButtonRow] = []
    for message_id, listing in listings:
        if not _MESSAGE_ID.fullmatch(message_id or "") or not isinstance(listing, Mapping):
            continue
        items = listing.get("attachments")
        for item in items if isinstance(items, list) else []:
            if len(rows) >= MAX_ATTACHMENT_BUTTONS:
                return tuple(rows)
            if not isinstance(item, Mapping):
                continue
            part_id = str(item.get("part_id") or "")
            name = str(item.get("filename") or "")
            size = item.get("size")
            if (
                not _PART_ID.fullmatch(part_id)
                or not isinstance(size, int)
                or isinstance(size, bool)
            ):
                continue
            if (
                size > MAX_ATTACHMENT_BYTES
                or PurePosixPath(name).suffix.lower() not in ARCHIVE_SUFFIXES
            ):
                continue
            label = " ".join(name.split())[:ATTACHMENT_LABEL_CHARS] or "adjunto"
            rows.append(((f"🗂️ Archivar {label}", f"gmatt:{message_id}:{part_id}"),))
    return tuple(rows)


def evaluate_heartbeat_email_only(
    seen_ids: Sequence[str],
    recent: Sequence[str],
    emails: Sequence[UnreadEmail],
    raw_llm_output: Optional[str],
    now: datetime,
    buttons: Tuple[ButtonRow, ...] = (),
) -> Tuple[WatchOutcome, bool]:
    """Evalúa la respuesta JSON del heartbeat de correo y devuelve `(outcome, json_valid)`.

    Si el JSON es inválido devuelve `(WatchOutcome(), False)` para no marcar ningún correo como
    visto. Si no hay nada que avisar marca los correos como vistos en `state_updates`. Si hay
    aviso, solo actualiza vistos y recientes cuando Telegram acepta el envío.
    """
    unseen = filter_unseen_emails(emails, seen_ids)
    picked = parse_heartbeat_email_response(raw_llm_output, unseen)
    if picked is None:
        return WatchOutcome(), False

    updated_seen = dump_json(update_seen_ids(seen_ids, [e.uid for e in emails]))
    alert_text = format_heartbeat_email_alert(picked)
    if not alert_text:
        return WatchOutcome(state_updates={HEARTBEAT_SEEN_IDS_KEY: updated_seen}), True

    updated_recent = dump_json(append_recent(recent, now, alert_text))
    return (
        WatchOutcome(
            alerts=(
                WatchAlert(
                    text=alert_text,
                    fmt="markdown",
                    buttons=buttons,
                    state_updates={
                        HEARTBEAT_SEEN_IDS_KEY: updated_seen,
                        HEARTBEAT_RECENT_KEY: updated_recent,
                    },
                ),
            )
        ),
        True,
    )


def evaluate_heartbeat_custom(
    seen_ids: Sequence[str],
    recent: Sequence[str],
    emails: Optional[Sequence[UnreadEmail]],
    text: Optional[str],
    now: datetime,
) -> WatchOutcome:
    """Construye el resultado del heartbeat para una checklist personalizada."""
    seen_update = (
        {HEARTBEAT_SEEN_IDS_KEY: dump_json(update_seen_ids(seen_ids, [e.uid for e in emails]))}
        if emails
        else {}
    )
    if not text:
        return WatchOutcome(state_updates=seen_update)
    updated_recent = dump_json(append_recent(recent, now, text))
    return WatchOutcome(
        alerts=(
            WatchAlert(
                text=text,
                fmt="markdown",
                state_updates={**seen_update, HEARTBEAT_RECENT_KEY: updated_recent},
            ),
        )
    )


def load_seen_ids(raw_state: Optional[str]) -> List[str]:
    """Lee la lista de IDs de correo ya evaluados desde `kv_state`."""
    if not raw_state:
        return []
    try:
        data = json.loads(raw_state)
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    return [str(item).strip() for item in data if isinstance(item, str) and item.strip()]


def filter_unseen_emails(
    emails: Sequence[UnreadEmail], seen_ids: Sequence[str]
) -> List[UnreadEmail]:
    """Devuelve solo los correos cuyo identificador todavía no se evaluó."""
    seen = set(seen_ids)
    return [email for email in emails if email.uid not in seen]


def update_seen_ids(
    existing: Sequence[str],
    current_ids: Sequence[str],
    max_items: int = HEARTBEAT_MAX_SEEN_IDS,
) -> List[str]:
    """Añade o refresca al final los IDs actuales para que ningún correo sin leer se evicte."""
    current_clean = [uid.strip() for uid in current_ids if uid and uid.strip()]
    current_set = set(current_clean)
    kept = [uid for uid in existing if uid and uid not in current_set]
    added: set[str] = set()
    for uid in current_clean:
        if uid not in added:
            kept.append(uid)
            added.add(uid)
    return kept[-max_items:]


def parse_heartbeat_email_response(
    raw_llm_output: Optional[str],
    unseen: Sequence[UnreadEmail],
) -> Optional[List[Tuple[UnreadEmail, str]]]:
    """Valida el JSON del heartbeat (`{"notificar": [...]}`) contra los correos reales.

    Devuelve None si el JSON es inválido (para no marcar los correos como vistos), `[]` si no hay
    nada que avisar o la lista validada de `(correo, motivo)`.
    """
    payload = parse_llm_json(raw_llm_output)
    if payload is None:
        return None
    raw_picks = payload.get("notificar")
    if not isinstance(raw_picks, list):
        return None
    return validate_email_picks(raw_picks, unseen)


def format_heartbeat_email_alert(picked: Sequence[Tuple[UnreadEmail, str]]) -> Optional[str]:
    """Renderiza el aviso de Telegram del heartbeat a partir de los metadatos reales de Gmail."""
    if not picked:
        return None
    header = (
        "📬 **Correo que requiere atención:**"
        if len(picked) == 1
        else "📬 **Correos que requieren atención:**"
    )
    return f"{header}\n{format_email_bullets(picked)}"
