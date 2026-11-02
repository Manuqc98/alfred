"""Tests para el gestor de clientes MCP."""

from norberto.mcp.client import _expand_env_vars


def test_expand_env_vars():
    """Verifica la expansión de variables ${VAR} y $VAR."""
    env_source = {
        "API_KEY": "secret_123",
        "PORT": "8080",
    }

    raw = "http://localhost:${PORT}/v1?key=${API_KEY}&other=$API_KEY"
    expanded = _expand_env_vars(raw, env_source)

    assert expanded == "http://localhost:8080/v1?key=secret_123&other=secret_123"

    # Fallback to os.environ
    import os

    os.environ["TEST_SYSTEM_VAR"] = "system_val"
    assert _expand_env_vars("${TEST_SYSTEM_VAR}/app", {}) == "system_val/app"
