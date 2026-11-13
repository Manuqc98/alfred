"""Vencimientos del usuario: fechas límite de VENCIMIENTOS.md con avisos anticipados, sin LLM.

Cada línea de la nota es un vencimiento:

    - 2027-03-15 | Seguro del coche | anual | avisar 30, 7, 1

«anual» y «avisar …» son opcionales. Se avisa al cruzar cada umbral de antelación y el mismo
día; si el portátil estuvo apagado, llega el aviso del umbral más cercano ya cruzado.
"""

import hashlib
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Dict, List, Optional, Tuple

DEFAULT_LEAD_DAYS: Tuple[int, ...] = (30, 7, 1)
# Un vencimiento pasado se sigue avisando estos días (por si el portátil estuvo apagado)
GRACE_DAYS = 7
# Días que se conserva el estado de un vencimiento ya pasado
STATE_RETENTION_DAYS = 30
# Valor guardado cuando el usuario pulsa «Hecho»: ya no se avisa más de esa fecha
DONE = -1

_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_ITEM = re.compile(r"^\s*[-*]\s+(?:\[(?P<check>[ xX])\]\s+)?(?P<body>.+)$")
_ISO_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_SPANISH_DATE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$")


@dataclass(frozen=True)
class DueDate:
    due: date  # Próxima fecha (la de este año o el siguiente si es anual)
    title: str
    lead_days: Tuple[int, ...] = DEFAULT_LEAD_DAYS

    @property
    def key(self) -> str:
        return f"{self.due.isoformat()}|{self.title}"

    @property
    def token(self) -> str:
        return key_token(self.key)


def key_token(key: str) -> str:
    """Identificador corto para el botón «Hecho» (callback_data admite 64 bytes)."""
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def _parse_date(text: str) -> Optional[date]:
    try:
        if match := _ISO_DATE.match(text):
            year, month, day = (int(part) for part in match.groups())
        elif match := _SPANISH_DATE.match(text):
            day, month, year = (int(part) for part in match.groups())
        else:
            return None
        return date(year, month, day)
    except ValueError:
        return None


def _with_year(day: date, year: int) -> date:
    try:
        return day.replace(year=year)
    except ValueError:  # 29 de febrero en un año no bisiesto
        return day.replace(year=year, day=28)


def next_occurrence(base: date, today: date) -> date:
    """Próxima fecha de un vencimiento anual; la de este año sigue valiendo durante GRACE_DAYS."""
    year = max(base.year, today.year - 1)
    while (today - _with_year(base, year)).days > GRACE_DAYS:
        year += 1
    return _with_year(base, year)


def parse_due_dates(text: str, today: date) -> Tuple[List[DueDate], int]:
    """Devuelve los vencimientos vigentes y cuántas líneas de lista no se han entendido."""
    items: List[DueDate] = []
    invalid = 0
    for line in _COMMENT.sub("", text).splitlines():
        match = _ITEM.match(line)
        if not match:
            continue
        if (match.group("check") or "").lower() == "x":
            continue
        fields = [field.strip() for field in match.group("body").split("|")]
        due = _parse_date(fields[0])
        if due is None or len(fields) < 2 or not fields[1]:
            invalid += 1
            continue
        annual = False
        lead_days = DEFAULT_LEAD_DAYS
        for option in fields[2:]:
            lowered = option.lower()
            if lowered == "anual":
                annual = True
            elif lowered.startswith("avisar"):
                numbers = [int(n) for n in re.findall(r"\d+", option)]
                if numbers:
                    lead_days = tuple(sorted(set(numbers), reverse=True))
            elif option:
                invalid += 1
        if annual:
            due = next_occurrence(due, today)
        if (today - due).days > GRACE_DAYS:
            continue
        items.append(DueDate(due=due, title=fields[1], lead_days=lead_days))
    return items, invalid


def pending_threshold(item: DueDate, today: date, notified: Dict[str, int]) -> Optional[int]:
    """Umbral del que toca avisar ahora (0 = el mismo día o ya vencido), o None si no toca."""
    days_left = (item.due - today).days
    if days_left < -GRACE_DAYS:
        return None
    crossed = [days for days in (*item.lead_days, 0) if days_left <= days]
    if not crossed:
        return None
    threshold = min(crossed)
    last = notified.get(item.key)
    if last is not None and last <= threshold:
        return None
    return threshold


def describe_due(item: DueDate, today: date) -> str:
    """«Vence el 15/03/2027 (en 30 días).»"""
    days_left = (item.due - today).days
    when = f"{item.due:%d/%m/%Y}"
    if days_left > 1:
        return f"Vence el {when} (en {days_left} días)."
    if days_left == 1:
        return f"Vence mañana ({when})."
    if days_left == 0:
        return f"Vence hoy ({when})."
    if days_left == -1:
        return f"Venció ayer ({when})."
    return f"Venció el {when} (hace {-days_left} días)."


def prune_state(notified: Dict[str, int], today: date) -> Dict[str, int]:
    """Descarta el estado de los vencimientos que pasaron hace más de STATE_RETENTION_DAYS."""
    oldest = today - timedelta(days=STATE_RETENTION_DAYS)
    kept: Dict[str, int] = {}
    for key, value in notified.items():
        due = _parse_date(key.split("|", 1)[0])
        if due is not None and due >= oldest:
            kept[key] = value
    return kept
