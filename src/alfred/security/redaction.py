"""Módulo de anonimización y enmascaramiento de datos sensibles (Data Redaction).

Protege la privacidad del usuario eliminando o enmascarando identificadores financieros,
números de cuenta, IBANs y tarjetas de crédito antes de que los resultados de las herramientas
se envíen a las APIs de LLMs en la nube (ej. Google Gemini).
"""

import re
from typing import Iterable, Optional, Pattern

# 1. IBAN Internacional (ej. ES91 2100 0418 4502 0005 1332, IE29 AIBK 9311 5212 3456 78 o sin espacios)
# Formato: país + control + 1er bloque alfanumérico (código de banco, p. ej. AIBK) + bloques numéricos
# (?<![A-Za-z0-9]) en vez de \b para enmascarar también tras guion bajo (ej. Cuenta_ES91… en nombres de archivo)
_IBAN_REGEX: Pattern = re.compile(
    r"(?<![A-Za-z0-9])([A-Z]{2}\d{2})[\s\-]?[A-Z0-9]{4}(?:[\s\-]?\d{4}){2,6}(?:[\s\-]?\d{1,4})?(?![A-Za-z0-9])",
    re.IGNORECASE,
)

# 2. Tarjetas de crédito / débito (16 dígitos con separadores o seguidos)
_CARD_REGEX: Pattern = re.compile(r"(?<![A-Za-z0-9])(?:\d{4}[\s\-]?){3}(\d{4})(?![A-Za-z0-9])")

# 3. Código Cuenta Cliente (CCC español: 20 dígitos en bloques 4-4-2-10)
_CCC_REGEX: Pattern = re.compile(
    r"(?<![A-Za-z0-9])\d{4}[\s\-]?\d{4}[\s\-]?\d{2}[\s\-]?\d{6}(\d{4})(?![A-Za-z0-9])"
)

# 4. DNI / NIE Español
_DNI_REGEX: Pattern = re.compile(r"(?<![A-Za-z0-9])\d{8}[\s\-]?[A-Za-z](?![A-Za-z0-9])")
_NIE_REGEX: Pattern = re.compile(r"(?<![A-Za-z0-9])[XYZxyz]\d{7}[\s\-]?[A-Za-z](?![A-Za-z0-9])")


def _mask_iban(match: re.Match) -> str:
    raw = match.group(0).replace(" ", "").replace("-", "")
    if not (15 <= len(raw) <= 34) or sum(c.isdigit() for c in raw) < 8:
        return match.group(0)
    country_and_check = raw[:4].upper()
    last4 = raw[-4:]
    return f"{country_and_check} **** **** {last4}"


def _mask_card(match: re.Match) -> str:
    last4 = match.group(1)
    return f"****-****-****-{last4}"


def _mask_ccc(match: re.Match) -> str:
    last4 = match.group(1)
    return f"****-****-**-******{last4}"


def _normalize_id(value: str) -> str:
    return re.sub(r"[\s\-]", "", value).upper()


def parse_allowlist(raw: str) -> frozenset[str]:
    """Convierte la lista separada por comas de REDACTION_ALLOWLIST en identificadores normalizados."""
    return frozenset(_normalize_id(v) for v in raw.split(",") if v.strip())


def redact_sensitive_data(text: str, allowlist: Optional[Iterable[str]] = None) -> str:
    """Enmascara datos sensibles (IBANs, cuentas, tarjetas, documentos) en el texto.

    `allowlist` contiene identificadores de documento propios (DNI/NIE normalizados) que el
    usuario permite enviar al LLM, p. ej. para redactar cartas o contratos con sus datos.
    """
    if not text:
        return text

    allowed = frozenset(_normalize_id(v) for v in allowlist) if allowlist else frozenset()

    def _mask_document(label: str):
        def _replace(match: re.Match) -> str:
            if _normalize_id(match.group(0)) in allowed:
                return match.group(0)
            return f"[{label} ENMASCARADO]"

        return _replace

    # Enmascarar IBANs
    redacted = _IBAN_REGEX.sub(_mask_iban, text)

    # Enmascarar tarjetas de crédito
    redacted = _CARD_REGEX.sub(_mask_card, redacted)

    # Enmascarar cuentas bancarias CCC
    redacted = _CCC_REGEX.sub(_mask_ccc, redacted)

    # Enmascarar DNIs y NIEs
    redacted = _DNI_REGEX.sub(_mask_document("DNI"), redacted)
    redacted = _NIE_REGEX.sub(_mask_document("NIE"), redacted)

    return redacted
