"""Deduplicación determinista y validación de alertas del Heartbeat (ADR-024).

Mantiene en `kv_state` (`heartbeat_seen_email_ids`) los identificadores de los correos ya
evaluados para no volver a invocar al LLM ni repetir alertas sobre un mismo correo sin leer.
Cuando llegan correos nuevos, el LLM responde en JSON estricto eligiendo solo `id` existentes y
el aviso de Telegram se formatea en código con el remitente y asunto reales de Gmail.
"""

import json
from typing import List, Optional, Sequence, Tuple

from alfred.proactivity.briefing_data import (
    UnreadEmail,
    format_email_bullets,
    parse_llm_json,
    validate_email_picks,
)

HEARTBEAT_SEEN_IDS_KEY = "heartbeat_seen_email_ids"
HEARTBEAT_MAX_SEEN_IDS = 200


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
