"""Tests de ahorro de tokens, fijación de modelo tras fallback y reducción de ruido de logs."""

from __future__ import annotations

import logging
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, Optional
from unittest.mock import AsyncMock

import pytest

from alfred.agent.loop import AgentOrchestrator
from alfred.agent.prompt import build_background_system_prompt, build_system_prompt
from alfred.config import Settings
from alfred.gym.plan import PlanningContext
from alfred.gym.planner import GymPlanner
from alfred.llm.base import LLMProvider
from alfred.llm.gemini import GeminiProvider
from alfred.llm.types import GenerateOptions, LLMResponse, Message, ToolSpec, Usage
from alfred.main import setup_logging
from alfred.security.permissions import PermissionGate


class _CapturingProvider(LLMProvider):
    def __init__(self, responses: List[LLMResponse]) -> None:
        self._responses = list(responses)
        self.calls: List[tuple[List[Message], Optional[GenerateOptions]]] = []

    @property
    def provider_name(self) -> str:
        return "fake"

    @property
    def model_name(self) -> str:
        return "fake-primary"

    async def generate(
        self,
        messages: List[Message],
        tools: Optional[List[ToolSpec]] = None,
        options: Optional[GenerateOptions] = None,
    ) -> LLMResponse:
        self.calls.append((list(messages), options))
        return self._responses.pop(0)


@pytest.mark.asyncio
async def test_toolless_background_task_uses_compact_system_prompt(tmp_path: Path) -> None:
    provider = _CapturingProvider([LLMResponse(content='{"ok": true}', usage=Usage())])
    settings = Settings(
        telegram_bot_token="123:abc",
        telegram_allowed_user_id=1,
        database_path=tmp_path / "alfred.db",
    )
    orchestrator = AgentOrchestrator(
        provider=provider,
        mcp_manager=SimpleNamespace(get_tools=lambda: []),  # type: ignore[arg-type]
        permission_gate=PermissionGate(),
        settings=settings,
    )

    await orchestrator.run_background_task(
        "Resume estos datos.",
        title="Heartbeat",
        include_tools=frozenset(),
        response_mime_type="application/json",
    )

    sent_messages, _ = provider.calls[0]
    sys_prompt = sent_messages[0].content or ""
    full_prompt = build_system_prompt(timezone_str=settings.timezone)
    assert len(sys_prompt) < len(full_prompt) // 5
    assert "<untrusted_external_content>" in sys_prompt
    assert "vault_search" not in sys_prompt
    assert sys_prompt == build_background_system_prompt(
        timezone_str=settings.timezone, tone=settings.alfred_tone
    )


@pytest.mark.asyncio
async def test_gym_planner_pins_fallback_model_on_correction_attempt(tmp_path: Path) -> None:
    # Intento 1: responde un modelo de fallback con JSON inválido; intento 2 debe fijar ese modelo
    provider = _CapturingProvider(
        [
            LLMResponse(
                content="not-json",
                provider_meta={"model": "gemini-3.1-pro-preview"},
                usage=Usage(),
            ),
            LLMResponse(
                content="still-not-json",
                provider_meta={"model": "gemini-3.1-pro-preview"},
                usage=Usage(),
            ),
        ]
    )
    settings = Settings(
        telegram_bot_token="123:abc",
        telegram_allowed_user_id=1,
        database_path=tmp_path / "alfred.db",
    )
    orchestrator = SimpleNamespace(track_usage=AsyncMock())
    planner = GymPlanner(
        provider=provider,
        mcp_manager=SimpleNamespace(),  # type: ignore[arg-type]
        orchestrator=orchestrator,  # type: ignore[arg-type]
        settings=settings,
    )
    from zoneinfo import ZoneInfo

    ctx = PlanningContext(
        monday=date(2026, 12, 28),
        catalog={},
        history=[],
        events=[],
        tz=ZoneInfo("Europe/Madrid"),
    )

    plan, errors = await planner._design("diseña la semana", ctx)
    assert plan is None and errors
    assert len(provider.calls) == 2
    assert provider.calls[0][1] is not None and provider.calls[0][1].preferred_model is None
    assert (
        provider.calls[1][1] is not None
        and provider.calls[1][1].preferred_model == "gemini-3.1-pro-preview"
    )


@pytest.mark.asyncio
async def test_gemini_provider_tries_preferred_model_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called_models: List[str] = []

    class _FakeAioModels:
        async def generate_content(self, *, model: str, **_: Any) -> Any:
            called_models.append(model)
            return SimpleNamespace(candidates=[], usage_metadata=None)

    class _FakeClient:
        def __init__(self, **_: Any) -> None:
            self.aio = SimpleNamespace(models=_FakeAioModels())

    monkeypatch.setattr("alfred.llm.gemini.genai.Client", _FakeClient)
    provider = GeminiProvider(
        api_key="test-key",
        model_name="gemini-4-argon",
        fallback_chain=["gemini-3.1-pro-preview"],
    )

    await provider.generate(
        [Message.user("hola")],
        options=GenerateOptions(preferred_model="gemini-3.1-pro-preview"),
    )
    assert called_models == ["gemini-3.1-pro-preview"]


def test_setup_logging_quiets_apscheduler_executor() -> None:
    setup_logging("INFO")
    assert logging.getLogger("apscheduler.executors.default").level == logging.WARNING
