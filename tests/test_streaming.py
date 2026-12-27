"""Watchlist de Letterboxd en plataformas de streaming con TMDB (ADR-040), sin red real."""

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from alfred.agent.deep_think import DEEP_GATHER_TOOLS
from alfred.agent.loop import BACKGROUND_EXCLUDED_TOOLS
from alfred.config import Settings
from alfred.memory.db import get_state, init_db
from alfred.tools import streaming
from alfred.tools.streaming import (
    CACHE_KEY,
    Film,
    build_streaming_tools,
    format_report,
    letterboxd_path,
    needs_lookup,
    parse_platforms,
    pick_movie,
    platform_keys,
    refresh_cache,
)

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


def _vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    folder = vault / "99_Attachments" / "Cine"
    folder.mkdir(parents=True)
    db = sqlite3.connect(folder / "letterboxd.sqlite")
    db.execute("PRAGMA synchronous = OFF")
    db.execute(
        "CREATE TABLE films (slug TEXT, tmdb_id TEXT, title TEXT, release_year TEXT, "
        "status TEXT, updated_at TEXT)"
    )
    db.executemany(
        "INSERT INTO films VALUES (?, '', ?, ?, ?, '2026-12-01T10:00:00')",
        [
            ("a", "Película Uno", "2001", "watchlist"),
            ("b", "Desconocida", "1999", "watchlist"),
            ("c", "Vista", "2010", "watched"),
        ],
    )
    db.commit()
    db.close()
    return vault


def _transport(calls: list) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path.endswith("/search/movie"):
            query = request.url.params["query"]
            if query == "Película Uno":
                results = [{"id": 11, "title": "Pelicula uno", "release_date": "2002-03-01"}]
            else:
                results = [{"id": 99, "title": "Otra cosa", "release_date": "1999-01-01"}]
            return httpx.Response(200, json={"results": results})
        if request.url.path.endswith("/movie/11/watch/providers"):
            return httpx.Response(
                200,
                json={
                    "results": {
                        "ES": {
                            "flatrate": [
                                {"provider_name": "Netflix"},
                                {"provider_name": "Max Amazon Channel"},
                                {"provider_name": "Proveedor <script>"},
                            ]
                        }
                    }
                },
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_pick_movie_requires_same_title_and_year_within_one():
    results = [
        {"id": 1, "title": "Otra", "release_date": "2001-01-01"},
        {"id": 2, "title": "Amélie", "release_date": "2003-01-01"},
        {"id": 3, "original_title": "Amelie", "release_date": "2001-05-01"},
    ]
    assert pick_movie(results, Film("Amelie", 2001)) == 3
    assert pick_movie(results, Film("Amelie", 1990)) is None
    assert pick_movie(results, Film("Amelie", None)) is None


def test_platforms_come_from_the_closed_table():
    providers = [{"provider_name": "Netflix basic with Ads"}, {"provider_name": "Max"}]
    assert platform_keys(providers, tuple(streaming.PLATFORMS)) == ["netflix", "hbo"]
    assert platform_keys([{"provider_name": "Max Amazon Channel"}], ("hbo",)) == []
    assert parse_platforms("filmin, inventada") == ("filmin",)
    assert parse_platforms("") == tuple(streaming.PLATFORMS)


def test_cache_ttls():
    assert needs_lookup(None, "ES", NOW)
    fresh = {"id": 1, "region": "ES", "checked": NOW.isoformat(), "providers": []}
    assert not needs_lookup(fresh, "ES", NOW + timedelta(days=6))
    assert needs_lookup(fresh, "ES", NOW + timedelta(days=7))
    assert needs_lookup(fresh, "PT", NOW)
    unknown = {"id": None, "unidentified_until": (NOW + timedelta(days=30)).isoformat()}
    assert not needs_lookup(unknown, "ES", NOW + timedelta(days=29))
    assert needs_lookup(unknown, "ES", NOW + timedelta(days=30))


async def test_refresh_cache_with_mock_transport_and_report():
    calls: list = []
    films = [Film("Película Uno", 2001), Film("Desconocida", 1999)]
    cache: dict = {}
    async with httpx.AsyncClient(
        base_url=streaming.API_ROOT, transport=_transport(calls)
    ) as client:
        pending = await refresh_cache(client, films, cache, "ES", NOW)
    assert pending == 0
    assert cache[films[0].key]["providers"] == ["netflix"]
    assert cache[films[1].key]["id"] is None
    report = format_report(films, cache, parse_platforms(""), "2026-12-01", 0)
    assert "Netflix (1): Película Uno (2001)" in report
    assert "1 sin identificar" in report and report.endswith("Datos: TMDB / JustWatch")
    assert "<script>" not in report


async def test_refresh_cache_deadline_leaves_films_unchecked():
    import asyncio

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json={})

    films = [Film(f"Peli {i}", 2000) for i in range(3)]
    async with httpx.AsyncClient(
        base_url=streaming.API_ROOT, transport=httpx.MockTransport(slow)
    ) as client:
        pending = await refresh_cache(client, films, {}, "ES", NOW, deadline=0.02)
    assert pending == 3


def test_letterboxd_path_rejects_outside_and_symlinks(tmp_path):
    vault = _vault(tmp_path)
    assert letterboxd_path(vault, "99_Attachments/Cine/letterboxd.sqlite").is_file()
    (vault / "enlace.sqlite").symlink_to(vault / "99_Attachments/Cine/letterboxd.sqlite")
    for bad in ("../fuera.sqlite", "/abs.sqlite", "enlace.sqlite", ""):
        with pytest.raises(ValueError):
            letterboxd_path(vault, bad)


async def test_tool_without_token_makes_no_network(tmp_path, monkeypatch):
    def fail_client(_token):
        raise AssertionError("no debe abrir red sin token")

    monkeypatch.setattr(streaming, "build_client", fail_client)
    settings = Settings(telegram_bot_token="x:y", telegram_allowed_user_id=1)
    tool = build_streaming_tools(settings)[0]
    assert "TMDB_API_TOKEN" in await tool.handler({})


async def test_tool_never_logs_token_on_http_error(tmp_path, monkeypatch, caplog):
    import logging

    vault = _vault(tmp_path)
    db = tmp_path / "t.db"
    await init_db(db)
    secret = "tmdb-super-secreto-12345"
    settings = Settings(
        telegram_bot_token="x:y",
        telegram_allowed_user_id=1,
        vault_path=vault,
        database_path=db,
        tmdb_api_token=SecretStr(secret),
    )

    def failing_client(token: str) -> httpx.AsyncClient:
        client = (
            streaming.build_client.__wrapped__(token)
            if hasattr(streaming.build_client, "__wrapped__")
            else httpx.AsyncClient(
                base_url=streaming.API_ROOT,
                headers={"Authorization": f"Bearer {token}"},
                transport=httpx.MockTransport(lambda _r: httpx.Response(500)),
            )
        )
        return client

    monkeypatch.setattr(streaming, "build_client", failing_client)
    tool = build_streaming_tools(settings)[0]
    with caplog.at_level(logging.DEBUG):
        text = await tool.handler({})
    assert secret not in text
    assert secret not in caplog.text


async def test_tool_end_to_end_uses_bearer_header_and_caches(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    db = tmp_path / "t.db"
    await init_db(db)
    settings = Settings(
        telegram_bot_token="x:y",
        telegram_allowed_user_id=1,
        vault_path=vault,
        database_path=db,
        tmdb_api_token=SecretStr("token-de-prueba"),
    )
    calls: list = []
    original = streaming.build_client

    def fake_client(token: str) -> httpx.AsyncClient:
        client = original(token)
        client._transport = _transport(calls)
        return client

    monkeypatch.setattr(streaming, "build_client", fake_client)
    tool = build_streaming_tools(settings)[0]
    text = await tool.handler({})
    assert "Netflix (1)" in text and "sincronizada el 2026-12-01" in text
    assert all(c.headers["authorization"] == "Bearer token-de-prueba" for c in calls)
    assert all("token" not in str(c.url) for c in calls)
    assert json.loads(await get_state(db, CACHE_KEY) or "{}")

    first = len(calls)
    await tool.handler({})
    assert len(calls) == first  # Todo en caché


def test_streaming_is_kept_out_of_background_and_deep_think():
    assert "watchlist_streaming" in BACKGROUND_EXCLUDED_TOOLS
    assert "watchlist_streaming" not in DEEP_GATHER_TOOLS
