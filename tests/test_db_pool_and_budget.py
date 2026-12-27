"""Tests del pool persistente de SQLite (`db_pool`) y caché mensual de `BudgetMonitor`."""

from __future__ import annotations

import asyncio
from pathlib import Path
from zoneinfo import ZoneInfo

import aiosqlite
import pytest

from alfred.agent.budget import BudgetMonitor
from alfred.llm.types import Usage
from alfred.memory import db as memory_db


@pytest.mark.asyncio
async def test_db_pool_reuses_connection_applies_pragmas_and_closes_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "pooled.db"
    # Probamos modo producción (synchronous=NORMAL) para verificar que no cae en FULL (2)
    monkeypatch.setattr(memory_db, "_TEST_SYNCHRONOUS_OFF", False)

    async with memory_db.db_pool():
        await memory_db.init_db(db_path)
        async with memory_db.connect_db(db_path) as first:
            first_id = id(first)
            cur = await first.execute("PRAGMA synchronous;")
            sync_row = await cur.fetchone()
            assert sync_row is not None and sync_row[0] == 1  # NORMAL

        async with memory_db.connect_db(db_path, row_factory=aiosqlite.Row) as second:
            assert id(second) == first_id
            assert second.row_factory is aiosqlite.Row

        # row_factory se restaura al salir del contexto
        async with memory_db.connect_db(db_path) as third:
            assert id(third) == first_id
            assert third.row_factory is None

        # Rollback automático si falla en mitad de una transacción
        with pytest.raises(RuntimeError, match="boom"):
            async with memory_db.connect_db(db_path) as conn:
                await conn.execute(
                    "INSERT INTO kv_state(key, value, updated_at) VALUES ('bad', '1', 'now')"
                )
                raise RuntimeError("boom")
        assert await memory_db.get_state(db_path, "bad") is None

        # Concurrencia segura bajo lock
        await asyncio.gather(*(memory_db.set_state(db_path, f"k{i}", f"v{i}") for i in range(10)))
        assert await memory_db.get_state(db_path, "k9") == "v9"

    # Al salir del pool se cierran y liberan todas las conexiones del bucle
    loop = asyncio.get_running_loop()
    assert loop not in memory_db._POOLED_LOOPS


@pytest.mark.asyncio
async def test_budget_monitor_caches_monthly_summary_between_tracks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "budget.db"
    await memory_db.init_db(db_path)

    alerts: list[str] = []

    async def notify(text: str) -> None:
        alerts.append(text)

    monitor = BudgetMonitor(
        db_path=db_path,
        tz=ZoneInfo("Europe/Madrid"),
        monthly_budget_usd=10.0,
        notifier=notify,
    )

    summary_calls = 0
    original_summary = monitor.month_summary

    async def counting_summary(now=None):
        nonlocal summary_calls
        summary_calls += 1
        return await original_summary(now)

    monkeypatch.setattr(monitor, "month_summary", counting_summary)

    # 10 llamadas pequeñas por debajo del 50%: solo 1 consulta inicial a month_summary()
    small = Usage(prompt_tokens=1_000, completion_tokens=100)
    for _ in range(10):
        await monitor.track("gemini-2.5-flash", "chat", small)
    assert summary_calls == 1
    assert alerts == []

    # Una llamada grande que cruza el 50%: dispara 1 refresh y 1 alerta
    big = Usage(prompt_tokens=10_000_000, completion_tokens=1_000_000)
    await monitor.track("gemini-2.5-pro", "gym", big)
    assert len(alerts) == 1
    assert summary_calls == 2
