"""Tests para el gestor de clientes MCP."""

import asyncio
import json
import logging
import os
import socket
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import uvicorn
from mcp.server.mcpserver import MCPServer

from alfred.config import Settings
from alfred.mcp.client import MCPManager, _expand_env_vars, read_token_file


def test_expand_env_vars(monkeypatch):
    """Verifica la expansión de variables ${VAR} y $VAR."""
    env_source = {
        "API_KEY": "secret_123",
        "PORT": "8080",
    }

    raw = "http://localhost:${PORT}/v1?key=${API_KEY}&other=$API_KEY"
    expanded = _expand_env_vars(raw, env_source)

    assert expanded == "http://localhost:8080/v1?key=secret_123&other=secret_123"

    # Fallback to os.environ
    monkeypatch.setenv("TEST_SYSTEM_VAR", "system_val")
    assert _expand_env_vars("${TEST_SYSTEM_VAR}/app", {}) == "system_val/app"


@pytest.mark.asyncio
async def test_vault_search_goes_straight_to_segundo_cerebro():
    """Las alternativas (OR, comas) y los resultados parciales los resuelve el servidor.

    Una sola llamada: su orden de relevancia y su límite de tamaño llegan intactos al modelo.
    """
    settings = Settings(telegram_bot_token="fake:token", telegram_allowed_user_id=123)
    manager = MCPManager(settings=settings, config_path=Path("tests/fixtures/nonexistent.yaml"))
    manager._sessions = {"segundo-cerebro": MagicMock()}
    manager._tool_to_server = {"vault_search": "segundo-cerebro"}
    reply = json.dumps({"count": 2, "results": [{"path": "A.md"}, {"path": "B.md"}]})
    manager._execute_session_tool = AsyncMock(return_value=reply)  # type: ignore[method-assign]

    arguments = {"query": "contrato OR proyecto"}
    assert await manager.call_tool("vault_search", arguments) == reply
    manager._execute_session_tool.assert_awaited_once_with(
        "segundo-cerebro", "vault_search", arguments
    )

    # La búsqueda de mcp-obsidian con Obsidian cerrado cae a la misma herramienta
    manager._execute_session_tool.reset_mock()
    assert (
        await manager._handle_obsidian_fallback("obsidian_simple_search", {"query": "x"}) == reply
    )
    manager._execute_session_tool.assert_awaited_once_with(
        "segundo-cerebro", "vault_search", {"query": "x"}
    )


@pytest.mark.asyncio
async def test_handle_obsidian_fallback():
    """Verifica la redirección a herramientas directas de disco cuando falla mcp-obsidian."""
    settings = Settings(telegram_bot_token="fake:token", telegram_allowed_user_id=123)
    manager = MCPManager(settings=settings, config_path=Path("tests/fixtures/nonexistent.yaml"))
    manager._sessions = {"segundo-cerebro": MagicMock()}

    manager._execute_session_tool = AsyncMock(return_value="content on disk")  # type: ignore[method-assign]

    # obsidian_list_files_in_vault -> vault_status_and_index
    res = await manager._handle_obsidian_fallback("obsidian_list_files_in_vault", {})
    assert res == "content on disk"
    manager._execute_session_tool.assert_called_with(
        "segundo-cerebro", "vault_status_and_index", {}
    )

    # obsidian_get_file_contents -> vault_read_note
    res_note = await manager._handle_obsidian_fallback(
        "obsidian_get_file_contents", {"filepath": "Notas/Test.md"}
    )
    assert res_note == "content on disk"
    manager._execute_session_tool.assert_called_with(
        "segundo-cerebro", "vault_read_note", {"relative_path": "Notas/Test.md"}
    )

    # obsidian_batch_get_file_contents lee TODAS las rutas, no solo la primera
    manager._execute_session_tool = AsyncMock(side_effect=["nota 1", "nota 2"])  # type: ignore[method-assign]
    res_batch = await manager._handle_obsidian_fallback(
        "obsidian_batch_get_file_contents", {"filepaths": ["A.md", "B.md"]}
    )
    assert res_batch is not None and "# A.md\nnota 1" in res_batch and "# B.md\nnota 2" in res_batch

    # obsidian_complex_search con dict JsonLogic no intenta pasar un dict a vault_search
    assert (
        await manager._handle_obsidian_fallback(
            "obsidian_complex_search", {"query": {"glob": ["*.md"]}}
        )
        is None
    )


@pytest.mark.asyncio
async def test_mcp_propagates_is_error_and_enforces_call_timeout():
    """CallToolResult.isError=True lanza MCPToolError y una herramienta colgada expira."""
    import asyncio
    from types import SimpleNamespace

    from alfred.mcp.client import MCPToolError

    settings = Settings(telegram_bot_token="fake:token", telegram_allowed_user_id=123)
    manager = MCPManager(
        settings=settings,
        config_path=Path("tests/fixtures/nonexistent.yaml"),
        call_timeout_seconds=0.05,
    )

    err_session = MagicMock()
    err_session.call_tool = AsyncMock(
        return_value=SimpleNamespace(
            content=[SimpleNamespace(text='{"error": "off requiere hasta"}')],
            isError=True,
        )
    )
    manager._sessions = {"wiz-termo-pvpc": err_session}
    manager._tool_to_server = {"termo_modo": "wiz-termo-pvpc"}

    with pytest.raises(MCPToolError) as exc_info:
        await manager.call_tool("termo_modo", {"modo": "off"})
    assert exc_info.value.tool_name == "termo_modo"
    assert "off requiere hasta" in exc_info.value.content

    # Herramienta colgada → TimeoutError
    async def hung(**_kwargs):
        await asyncio.sleep(5)

    err_session.call_tool = AsyncMock(side_effect=hung)
    with pytest.raises(TimeoutError):
        await manager.call_tool("termo_modo", {"modo": "auto"})


@pytest.mark.asyncio
async def test_obsidian_fallback_only_triggers_on_obsidian_errors_and_deny_blocks():
    """El texto normal con 'Connection refused' no dispara el fallback; los errores de Obsidian sí."""
    from types import SimpleNamespace

    from alfred.mcp.client import OBSIDIAN_SERVER
    from alfred.security.permissions import PermissionGate, PermissionLevel

    settings = Settings(telegram_bot_token="fake:token", telegram_allowed_user_id=123)
    gate = MagicMock(spec=PermissionGate)
    gate.get_level.side_effect = lambda name: (
        PermissionLevel.DENY if name == "obsidian_delete_file" else PermissionLevel.AUTO
    )
    manager = MCPManager(
        settings=settings,
        config_path=Path("tests/fixtures/nonexistent.yaml"),
        permission_gate=gate,
    )

    # 1) DENY en capa de transporte (defensa en profundidad)
    with pytest.raises(PermissionError):
        await manager.call_tool("obsidian_delete_file", {"filepath": "x.md"})

    # 2) Nota normal leída de mcp-obsidian que menciona "Connection refused" NO dispara fallback
    obs_session = MagicMock()
    obs_session.call_tool = AsyncMock(
        return_value=SimpleNamespace(
            content=[
                SimpleNamespace(text="Apuntes de redes: si sale Connection refused revisa ufw.")
            ],
            isError=False,
        )
    )
    sc_session = MagicMock()
    sc_session.call_tool = AsyncMock(
        return_value=SimpleNamespace(
            content=[SimpleNamespace(text="leído desde disco")],
            isError=False,
        )
    )
    manager._sessions = {OBSIDIAN_SERVER: obs_session, "segundo-cerebro": sc_session}
    manager._tool_to_server = {
        "obsidian_get_file_contents": OBSIDIAN_SERVER,
        "vault_read_note": "segundo-cerebro",
    }

    note = await manager.call_tool("obsidian_get_file_contents", {"filepath": "Redes.md"})
    assert "Apuntes de redes" in note
    sc_session.call_tool.assert_not_awaited()

    # 3) Si mcp-obsidian devuelve isError=True con Connection refused → sí dispara fallback a disco
    obs_session.call_tool = AsyncMock(
        return_value=SimpleNamespace(
            content=[SimpleNamespace(text="Error: Connection refused on 127.0.0.1:27124")],
            isError=True,
        )
    )
    fallback_note = await manager.call_tool("obsidian_get_file_contents", {"filepath": "Redes.md"})
    assert fallback_note == "leído desde disco"
    sc_session.call_tool.assert_awaited_once()


@pytest.mark.asyncio
async def test_mcp_has_tool_and_call_json_uniform_errors():
    """has_tool y call_json unifican el descubrimiento y el manejo de errores JSON en MCPManager."""
    from types import SimpleNamespace

    from alfred.llm.types import ToolSpec
    from alfred.mcp.client import MCPToolError

    settings = Settings(telegram_bot_token="fake:token", telegram_allowed_user_id=123)
    manager = MCPManager(settings=settings, config_path=Path("tests/fixtures/nonexistent.yaml"))
    session = MagicMock()
    manager._sessions = {"srv": session}
    manager._tools = {"termo_estado": ToolSpec(name="termo_estado", description="", parameters={})}
    manager._tool_to_server = {"termo_estado": "srv"}

    assert manager.has_tool("termo_estado") is True
    assert manager.has_tool("inexistente") is False

    # 1) Dict JSON válido → se devuelve tal cual
    session.call_tool = AsyncMock(
        return_value=SimpleNamespace(
            content=[SimpleNamespace(text='{"modo": "auto"}')], isError=False
        )
    )
    assert await manager.call_json("termo_estado") == {"modo": "auto"}

    # 2) Campo "error" no vacío → MCPToolError con el detalle
    session.call_tool = AsyncMock(
        return_value=SimpleNamespace(
            content=[SimpleNamespace(text='{"error": "demonio caído"}')], isError=False
        )
    )
    with pytest.raises(MCPToolError, match="demonio caído"):
        await manager.call_json("termo_estado")

    # 3) status=ERROR / failed → MCPToolError con el mensaje
    session.call_tool = AsyncMock(
        return_value=SimpleNamespace(
            content=[SimpleNamespace(text='{"status": "ERROR", "message": "token caducado"}')],
            isError=False,
        )
    )
    with pytest.raises(MCPToolError, match="token caducado"):
        await manager.call_json("termo_estado")

    # 4) Texto no JSON o JSON no objeto (lista) → MCPToolError
    for bad in ("Error de red plano", "[1, 2, 3]", ""):
        session.call_tool = AsyncMock(
            return_value=SimpleNamespace(content=[SimpleNamespace(text=bad)], isError=False)
        )
        with pytest.raises(MCPToolError):
            await manager.call_json("termo_estado")


def test_mcp_env_map_exposes_wiz_termo_api_url_from_settings(monkeypatch):
    """WIZ_TERMO_API_URL configurada en Settings llega al subproceso aunque no esté en os.environ."""
    monkeypatch.delenv("WIZ_TERMO_API_URL", raising=False)
    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123,
        wiz_termo_api_url="http://127.0.0.1:8765",
    )
    manager = MCPManager(settings=settings, config_path=Path("tests/fixtures/nonexistent.yaml"))

    assert manager._env_map()["WIZ_TERMO_API_URL"] == "http://127.0.0.1:8765"


# ----------------------------------------------------------------------
# Transporte Streamable HTTP (Folio, ADR-028)
# ----------------------------------------------------------------------

FAKE_TOKEN = "token-de-prueba"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_config(tmp_path: Path, port: int) -> Path:
    config = tmp_path / "mcp_servers.json"
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "folio": {
                        "url": f"http://127.0.0.1:{port}/mcp",
                        "headers": {"Authorization": "Bearer ${FOLIO_TOKEN}"},
                    }
                }
            }
        )
    )
    return config


def _write_token(path: Path, text: str, mode: int = 0o600) -> Path:
    path.write_text(text)
    path.chmod(mode)
    return path


def _settings_with_token(token_path: Path) -> Settings:
    return Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123,
        folio_token_path=str(token_path),
    )


@pytest.fixture
async def fake_folio_server():
    """Servidor MCP Streamable HTTP real en un puerto libre que exige el token Bearer."""
    server_mcp = MCPServer("folio-simulado")

    @server_mcp.tool()
    def ledger_consents() -> str:
        return json.dumps({"consents": [{"provider": "ing", "status": "active"}]})

    app = server_mcp.streamable_http_app(json_response=True, stateless_http=True)
    seen_auth: list = []

    async def guarded(scope, receive, send):
        if scope["type"] == "http":
            auth = dict(scope["headers"]).get(b"authorization")
            seen_auth.append(auth)
            if auth != f"Bearer {FAKE_TOKEN}".encode():
                await send({"type": "http.response.start", "status": 401, "headers": []})
                await send({"type": "http.response.body", "body": b""})
                return
        await app(scope, receive, send)

    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(guarded, host="127.0.0.1", port=port, log_level="error", lifespan="on")
    )
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
    try:
        yield port, seen_auth
    finally:
        server.should_exit = True
        await task


def test_read_token_file_strips_and_tolerates_missing(tmp_path):
    token = tmp_path / "token"
    _write_token(token, f"  {FAKE_TOKEN}\n")
    assert read_token_file(str(token)) == FAKE_TOKEN
    assert read_token_file(str(tmp_path / "no-existe")) == ""
    # Un directorio no es legible como fichero: tampoco lanza
    assert read_token_file(str(tmp_path)) == ""


@pytest.mark.asyncio
async def test_http_server_connects_with_bearer_header_and_registers_tools(
    tmp_path, fake_folio_server
):
    port, seen_auth = fake_folio_server
    token = tmp_path / "token"
    _write_token(token, FAKE_TOKEN + "\n")
    manager = MCPManager(
        settings=_settings_with_token(token),
        config_path=_http_config(tmp_path, port),
        init_timeout_seconds=5,
    )
    try:
        await manager.start()
        assert manager.has_tool("ledger_consents")
        assert seen_auth and all(a == f"Bearer {FAKE_TOKEN}".encode() for a in seen_auth)
        data = await manager.call_json("ledger_consents")
        assert data["consents"][0]["provider"] == "ing"
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_http_server_rejecting_token_does_not_break_startup(tmp_path, fake_folio_server):
    port, _ = fake_folio_server
    token = tmp_path / "token"
    _write_token(token, "token-incorrecto")
    manager = MCPManager(
        settings=_settings_with_token(token),
        config_path=_http_config(tmp_path, port),
        init_timeout_seconds=5,
    )
    await manager.start()
    assert manager.get_tools() == []
    await manager.close()


@pytest.mark.asyncio
async def test_http_server_down_does_not_break_startup_or_later_reconnect(tmp_path, caplog):
    token = tmp_path / "token"
    _write_token(token, FAKE_TOKEN)
    manager = MCPManager(
        settings=_settings_with_token(token),
        config_path=_http_config(tmp_path, _free_port()),
        init_timeout_seconds=5,
    )
    with caplog.at_level(logging.ERROR, logger="alfred.mcp.client"):
        await manager.start()
        assert await manager.connect_server("folio") is False
    assert manager.get_tools() == []
    assert "ConnectError" in caplog.text
    assert FAKE_TOKEN not in caplog.text
    # La tarea sigue sana tras el fallo contenido del grupo de tareas de anyio
    await asyncio.sleep(0)
    await manager.close()


@pytest.mark.asyncio
async def test_http_server_without_token_file_is_skipped_without_connecting(tmp_path, caplog):
    manager = MCPManager(
        settings=_settings_with_token(tmp_path / "no-existe"),
        config_path=_http_config(tmp_path, _free_port()),
    )
    with caplog.at_level(logging.WARNING, logger="alfred.mcp.client"):
        await manager.start()
    assert manager.get_tools() == []
    assert "falta FOLIO_TOKEN" in caplog.text
    assert "Error al conectar" not in caplog.text
    await manager.close()


def test_read_token_file_rejects_multiline_spaces_and_control_chars(tmp_path, caplog):
    token = tmp_path / "token"
    with caplog.at_level(logging.WARNING, logger="alfred.mcp.client"):
        for bad in ("tok1\ntok2\n", "tok 1", "tok\x00x", "tók"):
            assert read_token_file(str(_write_token(token, bad))) == "", repr(bad)
    assert "tok1" not in caplog.text and "tok2" not in caplog.text
    assert str(tmp_path) not in caplog.text


def test_read_token_file_rejects_oversized_file(tmp_path):
    assert read_token_file(str(_write_token(tmp_path / "token", "a" * 5000))) == ""


@pytest.mark.skipif(os.name != "posix", reason="permisos POSIX")
def test_read_token_file_rejects_group_or_other_permissions(tmp_path, caplog):
    token = _write_token(tmp_path / "token", FAKE_TOKEN, mode=0o644)
    with caplog.at_level(logging.WARNING, logger="alfred.mcp.client"):
        assert read_token_file(str(token)) == ""
    assert "permisos inseguros" in caplog.text
    assert FAKE_TOKEN not in caplog.text and str(token) not in caplog.text


@pytest.mark.asyncio
async def test_http_server_with_multiline_token_is_skipped_without_leaking(
    tmp_path, fake_folio_server, caplog
):
    port, seen_auth = fake_folio_server
    token = _write_token(tmp_path / "token", "tok1\ntok2\n")
    manager = MCPManager(
        settings=_settings_with_token(token),
        config_path=_http_config(tmp_path, port),
        init_timeout_seconds=5,
    )
    with caplog.at_level(logging.DEBUG, logger="alfred.mcp.client"):
        await manager.start()
    assert manager.get_tools() == []
    assert seen_auth == []
    assert "falta FOLIO_TOKEN" in caplog.text
    assert "tok1" not in caplog.text and "tok2" not in caplog.text
    await manager.close()


@pytest.mark.skipif(os.name != "posix", reason="permisos POSIX")
@pytest.mark.asyncio
async def test_http_server_with_world_readable_token_is_skipped(tmp_path, fake_folio_server):
    port, seen_auth = fake_folio_server
    token = _write_token(tmp_path / "token", FAKE_TOKEN, mode=0o644)
    manager = MCPManager(
        settings=_settings_with_token(token),
        config_path=_http_config(tmp_path, port),
        init_timeout_seconds=5,
    )
    await manager.start()
    assert manager.get_tools() == []
    assert seen_auth == []
    await manager.close()


@pytest.mark.asyncio
async def test_http_client_ignores_proxy_environment(tmp_path, fake_folio_server, monkeypatch):
    """`trust_env=False`: un proxy del entorno (aquí un puerto muerto) no intercepta el token."""
    port, seen_auth = fake_folio_server
    dead_proxy = f"http://127.0.0.1:{_free_port()}"
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "all_proxy"):
        monkeypatch.setenv(var, dead_proxy)
    for var in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(var, raising=False)
    token = _write_token(tmp_path / "token", FAKE_TOKEN)
    manager = MCPManager(
        settings=_settings_with_token(token),
        config_path=_http_config(tmp_path, port),
        init_timeout_seconds=5,
    )
    try:
        await manager.start()
        assert manager.has_tool("ledger_consents")
        assert seen_auth
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_http_authorization_over_plain_http_outside_loopback_is_rejected(
    tmp_path, monkeypatch, caplog
):
    import alfred.mcp.client as client_module

    opened = MagicMock(side_effect=AssertionError("no debe abrir el cliente HTTP"))
    monkeypatch.setattr(client_module.httpx2, "AsyncClient", opened)
    config = tmp_path / "mcp_servers.json"
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "folio": {
                        "url": "http://example.invalid/mcp",
                        "headers": {"authorization": "Bearer ${FOLIO_TOKEN}"},
                    }
                }
            }
        )
    )
    token = _write_token(tmp_path / "token", FAKE_TOKEN)
    manager = MCPManager(settings=_settings_with_token(token), config_path=config)
    with caplog.at_level(logging.WARNING, logger="alfred.mcp.client"):
        await manager.start()
    assert manager.get_tools() == []
    opened.assert_not_called()
    assert "fuera de loopback" in caplog.text
    assert FAKE_TOKEN not in caplog.text
    await manager.close()


@pytest.mark.asyncio
async def test_http_connection_error_logs_only_exception_type(tmp_path, monkeypatch, caplog):
    """Un error del transporte HTTP con la cabecera en su mensaje no la vuelca al log."""
    import alfred.mcp.client as client_module

    def leaky_client(*args, **kwargs):
        raise ValueError(f"Illegal header value b'Bearer {FAKE_TOKEN}'")

    monkeypatch.setattr(client_module.httpx2, "AsyncClient", leaky_client)
    token = _write_token(tmp_path / "token", FAKE_TOKEN)
    manager = MCPManager(
        settings=_settings_with_token(token), config_path=_http_config(tmp_path, _free_port())
    )
    with caplog.at_level(logging.ERROR, logger="alfred.mcp.client"):
        await manager.start()
    assert "ValueError" in caplog.text
    assert FAKE_TOKEN not in caplog.text
    await manager.close()


@pytest.mark.asyncio
async def test_stdio_entries_keep_their_command_args_and_env(tmp_path, monkeypatch):
    """La rama stdio no cambia: el comando, los argumentos y el entorno se resuelven igual."""
    config = tmp_path / "mcp_servers.json"
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "local": {
                        "command": "${HOME}/bin/servidor",
                        "args": ["--vault", "${VAULT_PATH}"],
                        "env": {"OBSIDIAN_PORT": "${OBSIDIAN_PORT}"},
                    }
                }
            }
        )
    )
    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123,
        vault_path=tmp_path,
        obsidian_port=27124,
    )
    manager = MCPManager(settings=settings, config_path=config)
    captured = {}

    def fake_stdio_client(params):
        captured["params"] = params
        raise OSError("sin subproceso en el test")

    monkeypatch.setattr("alfred.mcp.client.stdio_client", fake_stdio_client)
    await manager.start()

    params = captured["params"]
    assert params.command == f"{Path.home()}/bin/servidor"
    assert params.args == ["--vault", str(tmp_path)]
    assert params.env["OBSIDIAN_PORT"] == "27124"
    assert manager.get_tools() == []


@pytest.mark.asyncio
async def test_lazy_server_starts_on_demand_and_closes_after_idle(tmp_path, fake_folio_server):
    """Un servidor lazy expone sus herramientas sin arrancar, conecta al usarlo y cierra al quedar inactivo."""
    port, seen_auth = fake_folio_server
    token = _write_token(tmp_path / "token", FAKE_TOKEN)
    config = tmp_path / "mcp_servers.json"
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "folio": {
                        "url": f"http://127.0.0.1:{port}/mcp",
                        "headers": {"Authorization": "Bearer ${FOLIO_TOKEN}"},
                        "lazy": True,
                        "idle_timeout_seconds": 0.1,
                        "tools": [
                            {
                                "name": "ledger_consents",
                                "description": "Consulta consentimientos",
                                "parameters": {"type": "object", "properties": {}},
                            }
                        ],
                    }
                }
            }
        )
    )
    manager = MCPManager(
        settings=_settings_with_token(token),
        config_path=config,
        init_timeout_seconds=5,
    )
    try:
        await manager.start()
        # No se ha abierto conexión todavía, pero la herramienta ya es visible para el modelo
        assert manager.has_tool("ledger_consents")
        assert "folio" not in manager._sessions
        assert seen_auth == []

        # Primera llamada: conecta bajo demanda y devuelve datos reales
        data = await manager.call_json("ledger_consents")
        assert data["consents"][0]["provider"] == "ing"
        assert "folio" in manager._sessions
        calls_after_first = len(seen_auth)
        assert calls_after_first > 0

        # Tras superar idle_timeout_seconds, la sesión se cierra pero la herramienta sigue registrada
        for _ in range(30):
            if "folio" not in manager._sessions:
                break
            await asyncio.sleep(0.05)
        assert "folio" not in manager._sessions
        assert manager.has_tool("ledger_consents")

        # Segunda llamada tras cierre por inactividad: reconecta sin intervención
        data2 = await manager.call_json("ledger_consents")
        assert data2["consents"][0]["provider"] == "ing"
        assert "folio" in manager._sessions
        assert len(seen_auth) > calls_after_first
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_eager_servers_connect_in_parallel(tmp_path, monkeypatch):
    """Los servidores activos arrancan en paralelo en lugar de bloquearse secuencialmente."""
    config = tmp_path / "mcp_servers.json"
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "srv_a": {"command": "echo", "args": ["a"]},
                    "srv_b": {"command": "echo", "args": ["b"]},
                    "srv_c": {"command": "echo", "args": ["c"]},
                }
            }
        )
    )
    settings = Settings(telegram_bot_token="fake:token", telegram_allowed_user_id=123)
    manager = MCPManager(settings=settings, config_path=config)

    in_flight = 0
    max_in_flight = 0

    async def fake_connect(s_name, _s_conf):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.05)
        in_flight -= 1
        return True

    monkeypatch.setattr(manager, "_connect", fake_connect)
    await manager.start()

    assert max_in_flight == 3
