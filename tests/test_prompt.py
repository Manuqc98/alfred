"""Tests para el generador de System Prompt."""

from norberto.agent.prompt import build_system_prompt


def test_build_system_prompt_content():
    """Verifica que el System Prompt contenga la identidad, hora y directivas de seguridad."""
    prompt = build_system_prompt()
    assert "Norberto" in prompt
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
