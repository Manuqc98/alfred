"""Tests para el generador de System Prompt."""

import re
from pathlib import Path

from alfred.agent.prompt import build_system_prompt
from alfred.security.permissions import PermissionGate, PermissionLevel


def test_build_system_prompt_content():
    """Verifica que el System Prompt contenga la identidad, zona horaria y directivas de seguridad."""
    prompt = build_system_prompt()
    assert "Alfred" in prompt
    assert "Europe/Madrid" in prompt
    assert "untrusted_external_content" in prompt
    assert "mayordomo digital / JARVIS" in prompt
    assert "Segundo Cerebro" in prompt
    assert "Obsidian Vault" in prompt
    assert "vault_search" in prompt
    assert "REGLA DE ORO: Consulta Proactiva Obligatoria" in prompt
    assert "REGLA DE DETERMINISMO Y HONESTIDAD RADICAL" in prompt
    assert "CERO PROMESAS EN DIFERIDO" in prompt
    assert "RECONOCIMIENTO INMEDIATO DE LIMITACIONES" in prompt


def test_build_system_prompt_tones():
    """Verifica la configuración de diferentes tonos conversacionales."""
    from alfred.agent.prompt import TONOS_DISPONIBLES

    for tone_name in TONOS_DISPONIBLES:
        p = build_system_prompt(tone=tone_name)
        assert f"Tono activo: {TONOS_DISPONIBLES[tone_name]}" in p

    # Tono personalizado
    p_custom = build_system_prompt(tone="Irónico y extremadamente sarcástico")
    assert "Tono activo: Irónico y extremadamente sarcástico" in p_custom


def test_system_prompt_is_stable_and_time_goes_in_a_note():
    """Sin hora en el system prompt, Gemini puede reutilizarlo desde su caché."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from alfred.agent.prompt import current_time_note

    assert build_system_prompt() == build_system_prompt()
    note = current_time_note("Europe/Madrid", datetime(2026, 11, 6, 20, 45, tzinfo=ZoneInfo("UTC")))
    assert note == (
        "[Ahora: viernes, 6 de noviembre de 2026, 21:45 (Europe/Madrid) — "
        "ISO: 2026-11-06T21:45+01:00]"
    )


def test_system_prompt_lists_the_real_automatic_tasks():
    """Alfred no inventa horarios: cada tarea de sistema aparece en el prompt."""
    from alfred.proactivity.engine import SYSTEM_JOBS

    prompt = build_system_prompt()
    for _, title, _, _ in SYSTEM_JOBS:
        assert f"**{title}**" in prompt
    assert "Nunca digas que algo ocurre «habitualmente»" in prompt


def test_system_prompt_routes_all_finance_to_folio_only():
    """ADR-029/030: toda consulta financiera sale de las 7 ledger_* de Folio."""
    from alfred.agent.prompt import DEEP_GATHER_PROMPT, DEEP_THINK_PROMPT

    prompt = build_system_prompt()
    assert "la única fuente es **Folio**" in prompt
    assert "**Patrimonio neto consolidado**" in prompt
    folio_tools = {
        "ledger_spending",
        "ledger_balances",
        "ledger_positions",
        "ledger_net_worth",
        "ledger_consents",
        "ledger_import_status",
        "ledger_kpis",
    }
    for tool in folio_tools:
        assert f"`{tool}`" in prompt, tool
        assert f"`{tool}`" in DEEP_GATHER_PROMPT, tool
    # Las únicas ledger_* nombradas en los prompts son las 7 de lectura agregada de Folio
    for text in (prompt, DEEP_GATHER_PROMPT, DEEP_THINK_PROMPT):
        assert set(re.findall(r"\bledger_[a-z_]+", text)) <= folio_tools
    assert "consentimientos de Folio" in prompt
    assert "Extractos mensuales de ING" in prompt
    assert "solo de Folio (`ledger_*`" in DEEP_THINK_PROMPT
    assert "TODO sale de las `ledger_*` de Folio" in DEEP_GATHER_PROMPT


def test_deep_think_and_progress_include_folio_read_tools():
    from alfred.agent.deep_think import DEEP_GATHER_TOOLS
    from alfred.gateway.turn import _PROGRESS_LABELS

    ledger = {name for name in DEEP_GATHER_TOOLS if name.startswith("ledger_")}
    assert ledger == {
        "ledger_import_status",
        "ledger_balances",
        "ledger_positions",
        "ledger_net_worth",
        "ledger_consents",
        "ledger_spending",
        "ledger_kpis",
    }
    # /pensar solo recoge herramientas en auto en permissions.yaml (las 7 ledger_* para finanzas)
    gate = PermissionGate(config_path=Path("config/permissions.yaml"))
    assert all(gate.get_level(n) == PermissionLevel.AUTO for n in DEEP_GATHER_TOOLS)
    assert ("ledger_", "📈 Consultando finanzas…") in _PROGRESS_LABELS
