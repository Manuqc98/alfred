"""Regresión de exportaciones perezosas PEP 562 en subpaquetes de Alfred."""

import subprocess
import sys

import pytest


def test_light_submodules_do_not_import_heavy_dependencies():
    """Importar módulos ligeros no debe arrastrar telegram, google.genai ni aiohttp."""
    code = (
        "import sys\n"
        "import alfred.gateway.formatting\n"
        "import alfred.llm.types\n"
        "import alfred.proactivity.due_dates\n"
        "heavy = [m for m in ('telegram', 'google.genai', 'aiohttp', 'apscheduler') if m in sys.modules]\n"
        "assert not heavy, f'Se importaron módulos pesados: {heavy}'\n"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_importing_proactivity_engine_standalone_has_no_circular_import():
    """Regresión: importar alfred.proactivity.engine en frío no falla por import circular con gateway."""
    code = "from alfred.proactivity.engine import ProactivityEngine\nassert ProactivityEngine is not None\n"
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_lazy_package_exports_preserve_public_api():
    import alfred.agent as agent_pkg
    import alfred.gateway as gateway_pkg
    import alfred.llm as llm_pkg
    import alfred.mcp as mcp_pkg
    import alfred.proactivity as proactivity_pkg
    import alfred.voice as voice_pkg

    assert gateway_pkg.create_bot_application is not None
    assert llm_pkg.LLMProvider is not None
    assert llm_pkg.Role is not None
    assert agent_pkg.AgentOrchestrator is not None
    assert agent_pkg.build_system_prompt is not None
    assert proactivity_pkg.ProactivityEngine is not None
    assert mcp_pkg.MCPManager is not None
    assert voice_pkg.WhisperTranscriber is not None

    with pytest.raises(AttributeError):
        getattr(gateway_pkg, "no_existe_en_gateway")
    with pytest.raises(AttributeError):
        getattr(llm_pkg, "no_existe_en_llm")
