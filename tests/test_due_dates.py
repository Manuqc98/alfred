"""Tests de los vencimientos (VENCIMIENTOS.md): lectura de la nota y umbrales de aviso."""

from datetime import date

from alfred.proactivity.due_dates import (
    DONE,
    DueDate,
    describe_due,
    key_token,
    next_occurrence,
    parse_due_dates,
    pending_threshold,
    prune_state,
)

TODAY = date(2026, 11, 13)

NOTE = """# Vencimientos

<!-- Formato:
- 2020-01-01 | Ejemplo dentro del comentario | anual
-->

- 2027-03-15 | Seguro del coche | anual | avisar 45, 10
- 05/12/2026 | Revisión médica
- [ ] 2026-11-20 | Tarjeta de residentes
* 2024-06-30 | IVTM | anual
- [x] 2026-11-15 | Ya renovado
- 2026-01-10 | Pasado y sin repetición
- sin fecha | Esto no vale
- 2026-13-40 | Fecha imposible
- 2026-12-01 | Opción rara | mensual
- 2026-12-02 |
Texto libre que no es una lista.
"""


def test_parse_due_dates_reads_the_supported_formats():
    items, invalid = parse_due_dates(NOTE, TODAY)

    assert [(item.due, item.title, item.lead_days) for item in items] == [
        (date(2027, 3, 15), "Seguro del coche", (45, 10)),
        (date(2026, 12, 5), "Revisión médica", (30, 7, 1)),
        (date(2026, 11, 20), "Tarjeta de residentes", (30, 7, 1)),
        (date(2027, 6, 30), "IVTM", (30, 7, 1)),
        (date(2026, 12, 1), "Opción rara", (30, 7, 1)),
    ]
    # Sin fecha, fecha imposible, opción desconocida y línea sin título
    assert invalid == 4
    assert parse_due_dates("", TODAY) == ([], 0)


def test_next_occurrence_keeps_this_year_during_the_grace_days():
    assert next_occurrence(date(2020, 11, 20), TODAY) == date(2026, 11, 20)
    assert next_occurrence(date(2020, 11, 13), TODAY) == date(2026, 11, 13)
    # Pasó hace 7 días: aún se avisa de este año; hace 8, ya cuenta el siguiente
    assert next_occurrence(date(2020, 11, 6), TODAY) == date(2026, 11, 6)
    assert next_occurrence(date(2020, 11, 5), TODAY) == date(2027, 11, 5)
    # A principios de enero sigue contando un vencimiento de finales de diciembre
    assert next_occurrence(date(2020, 12, 30), date(2027, 1, 3)) == date(2026, 12, 30)
    # 29 de febrero en años no bisiestos y fechas futuras tal cual
    assert next_occurrence(date(2024, 2, 29), TODAY) == date(2027, 2, 28)
    assert next_occurrence(date(2030, 5, 1), TODAY) == date(2030, 5, 1)


def test_pending_threshold_notifies_once_per_threshold():
    item = DueDate(due=date(2026, 12, 13), title="Seguro")
    notified: dict = {}

    def check(day):
        threshold = pending_threshold(item, day, notified)
        if threshold is not None:
            notified[item.key] = threshold
        return threshold

    assert check(date(2026, 11, 12)) is None  # faltan 31 días
    assert check(date(2026, 11, 13)) == 30
    assert check(date(2026, 11, 14)) is None
    assert check(date(2026, 12, 6)) == 7
    assert check(date(2026, 12, 12)) == 1
    assert check(date(2026, 12, 13)) == 0
    assert check(date(2026, 12, 14)) is None


def test_pending_threshold_catches_up_and_respects_done():
    item = DueDate(due=date(2026, 11, 16), title="ORA")
    # Primera vez que se ve, a 3 días: llega el aviso del umbral ya cruzado (7), no el de 30
    assert pending_threshold(item, TODAY, {}) == 7
    # Portátil apagado el día del vencimiento: se avisa después, dentro de los días de gracia
    assert pending_threshold(item, date(2026, 11, 20), {item.key: 1}) == 0
    assert pending_threshold(item, date(2026, 11, 24), {item.key: 1}) is None
    assert pending_threshold(item, TODAY, {item.key: DONE}) is None
    # Sin antelación configurada solo se avisa el mismo día
    same_day = DueDate(due=date(2026, 11, 16), title="ORA", lead_days=())
    assert pending_threshold(same_day, TODAY, {}) is None
    assert pending_threshold(same_day, date(2026, 11, 16), {}) == 0


def test_describe_due_wording():
    item = DueDate(due=date(2026, 11, 20), title="x")

    assert describe_due(item, TODAY) == "Vence el 20/11/2026 (en 7 días)."
    assert describe_due(item, date(2026, 11, 19)) == "Vence mañana (20/11/2026)."
    assert describe_due(item, date(2026, 11, 20)) == "Vence hoy (20/11/2026)."
    assert describe_due(item, date(2026, 11, 21)) == "Venció ayer (20/11/2026)."
    assert describe_due(item, date(2026, 11, 23)) == "Venció el 20/11/2026 (hace 3 días)."


def test_prune_state_and_tokens():
    state = {
        "2026-11-20|Seguro": 7,
        "2026-10-20|Reciente": DONE,
        "2026-09-01|Antiguo": 0,
        "sin fecha": 1,
    }

    assert prune_state(state, TODAY) == {"2026-11-20|Seguro": 7, "2026-10-20|Reciente": DONE}

    item = DueDate(due=date(2026, 11, 20), title="Seguro")
    assert item.token == key_token("2026-11-20|Seguro") and len(item.token) == 12
    assert item.token != DueDate(due=date(2027, 11, 20), title="Seguro").token
