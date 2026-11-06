"""Tests para el orquestador conversacional del agente."""

import pytest

from alfred.agent.loop import AgentOrchestrator
from alfred.config import Settings
from alfred.llm.base import LLMProvider
from alfred.llm.types import LLMResponse, Role, Usage
from alfred.memory.db import get_recent_messages, init_db


class FakeProvider(LLMProvider):
    """Proveedor mock para pruebas de integración del orquestador."""

    @property
    def provider_name(self) -> str:
        return "fake"

    @property
    def model_name(self) -> str:
        return "fake-model"

    async def generate(self, messages, tools=None, options=None):
        last_msg = messages[-1].content
        return LLMResponse(
            content=f"Respuesta a: {last_msg}",
            usage=Usage(total_tokens=42),
        )


@pytest.mark.asyncio
async def test_agent_orchestrator_turn(tmp_path):
    """Verifica que el orquestador persista la conversación y devuelva la respuesta del modelo."""
    db_file = tmp_path / "agent_test.db"
    await init_db(db_file)

    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123,
        database_path=db_file,
        memory_window_size=10,
    )

    provider = FakeProvider()
    orchestrator = AgentOrchestrator(settings=settings, provider=provider, db_path=db_file)

    # 1. Primer turno
    res1 = await orchestrator.process_user_message("Hola Alfred", session_id="user_1")
    # El LLM recibe la hora delante del mensaje; la base de datos guarda solo el texto
    assert res1.text.startswith("Respuesta a: [Ahora: ")
    assert res1.text.endswith("]\nHola Alfred")

    # Verificar persistencia en base de datos
    messages = await get_recent_messages(db_file, session_id="user_1")
    assert len(messages) == 2
    assert messages[0].role == Role.USER
    assert messages[0].content == "Hola Alfred"
    assert messages[1].role == Role.ASSISTANT
    assert messages[1].content == res1.text

    # 2. Segundo turno (debe incluir el turno anterior en contexto)
    res2 = await orchestrator.process_user_message("¿Cómo estás?", session_id="user_1")
    assert res2.text.endswith("]\n¿Cómo estás?")

    messages_after = await get_recent_messages(db_file, session_id="user_1")
    assert len(messages_after) == 4
