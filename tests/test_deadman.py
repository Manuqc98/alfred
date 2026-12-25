"""Latido externo (ADR-036): validación de la URL, envío y registro del vigilante."""

import logging
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import SecretStr

from alfred.config import Settings
from alfred.proactivity.engine import ProactivityEngine
from alfred.proactivity.watchers import DEADMAN_WATCHER, deadman_enabled
from alfred.system import deadman
from alfred.system.deadman import send_ping, validate_ping_url

TZ = ZoneInfo("Europe/Madrid")
GOOD_URL = "https://hc.example.com/ping/11111111-2222-3333-4444-555555555555"


def _settings(**extra):
    return Settings(telegram_bot_token="fake:token", telegram_allowed_user_id=1, **extra)


def test_accepts_a_plain_https_url():
    assert validate_ping_url(f"  {GOOD_URL}\n") == GOOD_URL
    assert validate_ping_url("https://hc.example.com:443/ping/abc") is not None


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://hc.example.com/ping/abc",
        "ftp://hc.example.com/ping/abc",
        "file:///etc/passwd",
        "https://",
        "https:///ping/abc",
        "https://user:pass@hc.example.com/ping/abc",
        "https://user@hc.example.com/ping/abc",
        "https://hc.example.com/ping/abc?datos=1",
        "https://hc.example.com/ping/abc#x",
        "https://hc.example.com:8443/ping/abc",
        "https://hc.example.com:notaport/ping",
        "https://localhost/ping",
        "https://router.local/ping",
        "https://nas.lan/ping",
        "https://servicio.internal/ping",
        "https://intranet/ping",
        "https://127.0.0.1/ping",
        "https://192.168.50.10/ping",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/ping",
        "https://[fe80::1]/ping",
        "https://hc.example.com/ping/a b",
        "https://hc.example.com/ping/a\nHost: otro",
        "https://hc.example.com/ping/a\tb",
        "https://hc.example.com/" + "a" * 400,
        "javascript:alert(1)",
        "https://localhost./ping",
        "https://hc.example.com./ping",
        "https://127.1/ping",
        "https://0x7f.0.0.1/ping",
        "https://2130706433/ping",
        "https://127.0.0.1./ping",
        "https://router.home/ping",
        "https://nas.home.arpa/ping",
        "https://servidor.corp/ping",
        "https://a\u200b.com/ping",
        "https://xn--a.com./ping",
        "https://ejemplo.xn--p1ai/ping",
        "https://ex_ample.com/ping",
        "https://-bad.example.com/ping",
        "https://" + "a" * 64 + ".com/ping",
    ],
)
def test_rejects_urls_that_are_not_a_public_https_ping(url):
    assert validate_ping_url(url) is None


async def test_send_ping_makes_one_empty_get():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, text="OK")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await send_ping(GOOD_URL, client) is True

    assert len(seen) == 1
    assert seen[0].method == "GET" and str(seen[0].url) == GOOD_URL
    assert seen[0].content == b""


@pytest.mark.parametrize("status", [301, 302, 400, 404, 500])
async def test_send_ping_fails_on_non_2xx_without_following_redirects(status, caplog):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(status, headers={"Location": "https://otro.example.com/robo"})

    with caplog.at_level(logging.DEBUG):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await send_ping(GOOD_URL, client) is False

    assert calls == [GOOD_URL]
    assert "11111111" not in caplog.text and "/ping/" not in caplog.text


async def test_send_ping_swallows_network_errors_and_never_logs_the_url(caplog):
    def handler(request):
        raise httpx.ConnectError(f"no route to {request.url}")

    with caplog.at_level(logging.DEBUG):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await send_ping(GOOD_URL, client) is False

    assert "ConnectError" in caplog.text
    assert "11111111" not in caplog.text and "hc.example.com" not in caplog.text


async def test_send_ping_refuses_an_invalid_url_without_any_request():
    handler = MagicMock(side_effect=AssertionError("no debe haber petición"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await send_ping("http://hc.example.com/ping/abc", client) is False
        assert await send_ping("https://127.0.0.1/ping", client) is False
    handler.assert_not_called()


def test_default_client_does_not_follow_redirects_or_use_proxies(monkeypatch):
    created = {}
    real = httpx.AsyncClient

    def spy(**kwargs):
        created.update(kwargs)
        return real(transport=httpx.MockTransport(lambda r: httpx.Response(200)), **kwargs)

    monkeypatch.setattr(deadman.httpx, "AsyncClient", spy)
    import asyncio

    assert asyncio.run(send_ping(GOOD_URL)) is True
    assert created["follow_redirects"] is False and created["trust_env"] is False


def test_watcher_is_disabled_without_url_with_a_bad_url_or_interval_zero():
    assert deadman_enabled(_settings()) is False
    assert deadman_enabled(_settings(deadman_ping_url="http://hc.example.com/x")) is False
    assert (
        deadman_enabled(_settings(deadman_ping_url=GOOD_URL, deadman_ping_interval_minutes=0))
        is False
    )
    assert deadman_enabled(_settings(deadman_ping_url=GOOD_URL)) is True
    assert DEADMAN_WATCHER.trigger(_settings(), TZ) is None
    assert DEADMAN_WATCHER.trigger(_settings(deadman_ping_url=GOOD_URL), TZ) is not None


def test_the_url_is_a_secret_in_settings():
    settings = _settings(deadman_ping_url=GOOD_URL)
    assert isinstance(settings.deadman_ping_url, SecretStr)
    assert "11111111" not in repr(settings)


async def test_watcher_pings_at_night_while_sleeping_and_without_user(tmp_path, monkeypatch):
    from alfred.memory.db import init_db

    db_file = tmp_path / "d.db"
    await init_db(db_file)
    settings = _settings(
        database_path=db_file,
        deadman_ping_url=GOOD_URL,
        quiet_hours_start="23:00",
        quiet_hours_end="07:00",
    )
    app = MagicMock()
    app.bot.send_message = AsyncMock()
    app.bot_data = {"allowed_user_id": None, "is_sleeping": True}
    sent = AsyncMock(return_value=True)
    monkeypatch.setattr(deadman, "send_ping", sent)

    engine = ProactivityEngine(app, settings)
    result = await engine.run_watcher(DEADMAN_WATCHER, now=datetime(2026, 11, 21, 3, 0, tzinfo=TZ))

    assert result == []
    sent.assert_awaited_once_with(GOOD_URL)
    app.bot.send_message.assert_not_called()


async def test_send_ping_never_raises_whatever_the_client_does():
    """`InvalidURL` o un error de IDNA no heredan de `HTTPError`: tampoco deben salir."""

    def handler(request):
        raise httpx.InvalidURL("host no válido")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await send_ping(GOOD_URL, client) is False

    broken = MagicMock()
    broken.get = AsyncMock(side_effect=UnicodeError("idna"))
    assert await send_ping(GOOD_URL, broken) is False


def test_an_invalid_url_is_reported_once_at_start_without_the_url(caplog):
    with caplog.at_level(logging.WARNING, logger="alfred"):
        assert (
            deadman_enabled(_settings(deadman_ping_url="http://hc.example.com/ping/secreto1"))
            is False
        )
    assert "DEADMAN_PING_URL no es una URL https válida" in caplog.text
    assert "secreto1" not in caplog.text and "hc.example.com" not in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="alfred"):
        assert deadman_enabled(_settings()) is False
    assert caplog.text == ""
