"""Módulo de anonimización y enmascaramiento de datos sensibles (Data Redaction).

Protege la privacidad del usuario eliminando o enmascarando identificadores financieros,
números de cuenta, IBANs y tarjetas de crédito antes de que los resultados de las herramientas
se envíen a las APIs de LLMs en la nube (ej. Google Gemini).
"""

import re
from typing import Pattern

# 1. IBAN Internacional (ej. ES91 2100 0418 4502 0005 1332 o sin espacios)
# Formato: 2 letras de país + 2 dígitos de control + hasta 30 caracteres alfanuméricos agrupados
_IBAN_REGEX: Pattern = re.compile(
    r"\b([A-Z]{2}\d{2})(?:[\s\-]?\d{4}){2,7}(?:[\s\-]?\d{1,4})?\b",
    re.IGNORECASE,
)

# 2. Tarjetas de crédito / débito (16 dígitos en bloques de 4)
_CARD_REGEX: Pattern = re.compile(
    r"\b(?:\d{4}[\s\-]){3}(\d{4})\b"
)

# 3. Código Cuenta Cliente (CCC español: 20 dígitos en bloques 4-4-2-10)
_CCC_REGEX: Pattern = re.compile(
    r"\b\d{4}[\s\-]?\d{4}[\s\-]?\d{2}[\s\-]?\d{6}(\d{4})\b"
)

# 4. DNI / NIE Español
_DNI_REGEX: Pattern = re.compile(
    r"\b\d{8}[\s\-]?[A-Za-z]\b"
)
_NIE_REGEX: Pattern = re.compile(
    r"\b[XYZxyz]\d{7}[\s\-]?[A-Za-z]\b"
)


def _mask_iban(match: re.Match) -> str:
    raw = match.group(0).replace(" ", "").replace("-", "")
    country_and_check = raw[:4].upper()
    last4 = raw[-4:] if len(raw) >= 8 else ""
    return f"{country_and_check} **** **** {last4}"


def _mask_card(match: re.Match) -> str:
    last4 = match.group(1)
    return f"****-****-****-{last4}"


def _mask_ccc(match: re.Match) -> str:
    last4 = match.group(1)
    return f"****-****-**-******{last4}"


def redact_sensitive_data(text: str) -> str:
    """Enmascara datos sensibles (IBANs, cuentas, tarjetas, documentos) en el texto."""
    if not text:
        return text

    # Enmascarar IBANs
    redacted = _IBAN_REGEX.sub(_mask_iban, text)

    # Enmascarar tarjetas de crédito
    redacted = _CARD_REGEX.sub(_mask_card, redacted)

    # Enmascarar cuentas bancarias CCC
    redacted = _CCC_REGEX.sub(_mask_ccc, redacted)

    # Enmascarar DNIs y NIEs
    redacted = _DNI_REGEX.sub("[DNI ENMASCARADO]", redacted)
    redacted = _NIE_REGEX.sub("[NIE ENMASCARADO]", redacted)

    return redacted
