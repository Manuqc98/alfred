"""Tests para el módulo de enmascaramiento y anonimización de datos sensibles (S6)."""

from alfred.security.redaction import redact_sensitive_data


def test_redact_empty():
    assert redact_sensitive_data("") == ""
    assert redact_sensitive_data(None) is None


def test_redact_iban_with_spaces():
    text = "Mi cuenta en España es ES91 2100 0418 4502 0005 1332 y tengo saldo."
    redacted = redact_sensitive_data(text)
    assert "ES91 2100 0418 4502 0005 1332" not in redacted
    assert "ES91 **** **** 1332" in redacted
    assert "y tengo saldo." in redacted


def test_redact_iban_without_spaces():
    text = "Transferir a ES9121000418450200051332 urgentemente."
    redacted = redact_sensitive_data(text)
    assert "ES9121000418450200051332" not in redacted
    assert "ES91 **** **** 1332" in redacted


def test_redact_foreign_iban():
    text = "Cuenta alemana DE89 3704 0044 0532 0130 00 abierta."
    redacted = redact_sensitive_data(text)
    assert "DE89 3704 0044 0532 0130 00" not in redacted
    assert "DE89 **** **** 3000" in redacted


def test_redact_credit_card():
    text = "Pago con tarjeta 4532 1234 5678 9012 procesado."
    redacted = redact_sensitive_data(text)
    assert "4532 1234 5678 9012" not in redacted
    assert "****-****-****-9012" in redacted


def test_redact_ccc_account():
    text = "Cuenta corriente 2100 0418 45 0200051332 asociada."
    redacted = redact_sensitive_data(text)
    assert "2100 0418 45 0200051332" not in redacted
    assert "****-****-**-******1332" in redacted


def test_redact_dni_and_nie():
    text = "Titular con DNI 12345678Z y NIE X1234567A."
    redacted = redact_sensitive_data(text)
    assert "12345678Z" not in redacted
    assert "X1234567A" not in redacted
    assert "[DNI ENMASCARADO]" in redacted
    assert "[NIE ENMASCARADO]" in redacted


def test_preserve_normal_text_and_numbers():
    text = "El entrenamiento de press banca fue de 4 series de 10 repeticiones con 80 kg el 2026-11-02."
    assert redact_sensitive_data(text) == text


def test_redact_allowlist_keeps_own_document_ids():
    from alfred.security.redaction import parse_allowlist

    allow = parse_allowlist(" 12345678-z , X1234567L ")
    text = "Yo, con DNI 12345678Z y NIE X1234567L; el arrendador 87654321X."
    redacted = redact_sensitive_data(text, allow)
    assert "12345678Z" in redacted
    assert "X1234567L" in redacted
    assert "87654321X" not in redacted
    assert "[DNI ENMASCARADO]" in redacted


def test_redact_alphanumeric_foreign_iban_and_compact_card():
    text = "IBAN IE29 AIBK 9311 5212 3456 78 y GB82WEST12345698765432 y tarjeta 4532123456789012."
    redacted = redact_sensitive_data(text)
    assert "AIBK 9311" not in redacted and "WEST12345698765432" not in redacted
    assert "IE29 **** **** 5678" in redacted
    assert "4532123456789012" not in redacted and "****-****-****-9012" in redacted


def test_redact_keeps_normal_words_and_short_codes():
    text = "Pedido AB12 CDEF de la semana 2026 con referencia ES12 ABCD."
    assert redact_sensitive_data(text) == text
