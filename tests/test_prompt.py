"""Tests para el generador de System Prompt."""

from alfred.agent.prompt import build_system_prompt


def test_build_system_prompt_content():
    """Verifica que el System Prompt contenga la identidad, hora y directivas de seguridad."""
    prompt = build_system_prompt()
    assert "Alfred" in prompt
    assert "Europe/Madrid" in prompt
    assert "untrusted_external_content" in prompt
    assert "mayordomo digital / JARVIS" in prompt
    # Comprobar que incluya el año en curso
    from datetime import datetime

    current_year = str(datetime.now().year)
    assert current_year in prompt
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


def test_build_system_prompt_gmail_is_read_only():
    prompt = build_system_prompt()
    assert "gmail_list_unread" in prompt
    assert "NO puedes enviar" in prompt


def test_morning_briefing_includes_unread_email():
    from alfred.proactivity.prompts import MORNING_BRIEFING_PROMPT

    assert "gmail_list_unread" in MORNING_BRIEFING_PROMPT
