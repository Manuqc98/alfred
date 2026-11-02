"""Tests para la capa LLM agnóstica y el adaptador GeminiProvider."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import SecretStr

from norberto.config import Settings
from norberto.llm.base import LLMProvider
from norberto.llm.factory import get_llm_provider
from norberto.llm.gemini import GeminiProvider, clean_schema_for_gemini
from norberto.llm.types import (
    GenerateOptions,
    LLMResponse,
    Message,
    Role,
    ToolCall,
    ToolResult,
    ToolSpec,
)


def test_neutral_types():
    """Verifica la creación y comportamiento de los tipos neutros."""
    u = Message.user("Hola Norberto")
    assert u.role == Role.USER
    assert u.content == "Hola Norberto"

    tc = ToolCall(id="call_1", name="search", arguments={"q": "test"})
    a = Message.assistant(text="Buscando...", tool_calls=[tc])
    assert a.role == Role.ASSISTANT
    assert len(a.tool_calls) == 1
    assert a.tool_calls[0].name == "search"

    tr = ToolResult(call_id="call_1", name="search", content="Resultados")
    t = Message.tool([tr])
    assert t.role == Role.TOOL
    assert len(t.tool_results) == 1

    resp = LLMResponse(content="Listo", tool_calls=[tc])
    assert resp.has_tool_calls is True


def test_clean_schema_for_gemini():
    """Verifica que clean_schema_for_gemini elimine metacampos incompatibles."""
    raw_schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "$id": "https://example.com/schema",
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "$defs": {},
                "description": "Texto a buscar",
            },
            "limit": {"type": "integer"},
        },
        "required": ["query"],
    }
    cleaned = clean_schema_for_gemini(raw_schema)
    assert "$schema" not in cleaned
    assert "$id" not in cleaned
    assert "query" in cleaned["properties"]
    assert "$defs" not in cleaned["properties"]["query"]


def test_gemini_message_conversion():
    """Verifica la conversión de mensajes neutros a tipos Content de Gemini."""
    provider = GeminiProvider(api_key="fake_key", model_name="gemini-2.5-flash")
    messages = [
        Message.system("Instrucción del sistema"),
        Message.user("¿Qué hora es?"),
        Message.assistant(
            text="Consultando...",
            tool_calls=[ToolCall(id="1", name="get_time", arguments={})],
        ),
        Message.tool([ToolResult(call_id="1", name="get_time", content="12:00")]),
    ]

    contents = provider._convert_messages(messages)
    # El mensaje SYSTEM se omite de contents (va a config.system_instruction)
    assert len(contents) == 3

    # Usuario
    assert contents[0].role == "user"
    assert contents[0].parts[0].text == "¿Qué hora es?"

    # Asistente con llamada a función
    assert contents[1].role == "model"
    assert contents[1].parts[0].text == "Consultando..."
    assert contents[1].parts[1].function_call.name == "get_time"
    assert contents[1].parts[1].thought_signature == b"skip_thought_signature_validator"

    # Verificación de thought_signature explícito
    tc_with_sig = ToolCall(id="2", name="foo", arguments={}, thought_signature="c2lnbmF0dXJl")
    c_sig = provider._convert_messages([Message.assistant(tool_calls=[tc_with_sig])])
    assert c_sig[0].parts[0].thought_signature == b"signature"

    # Respuesta de herramienta (en Gemini es role='user')
    assert contents[2].role == "user"
    assert contents[2].parts[0].function_response.name == "get_time"


@pytest.mark.asyncio
async def test_gemini_generate_mocked():
    """Verifica el flujo generate() de GeminiProvider con cliente simulado."""
    provider = GeminiProvider(api_key="fake_key", model_name="gemini-2.5-flash")

    # Mock de la respuesta de google-genai
    mock_candidate = MagicMock()
    mock_part_text = MagicMock()
    mock_part_text.text = "Respuesta del modelo"
    mock_part_text.function_call = None

    mock_part_func = MagicMock()
    mock_part_func.text = None
    mock_part_func.function_call.name = "gcal_list_events"
    mock_part_func.function_call.args = {"days_ahead": 1}

    mock_candidate.content.parts = [mock_part_text, mock_part_func]

    mock_raw_resp = MagicMock()
    mock_raw_resp.candidates = [mock_candidate]
    mock_raw_resp.usage_metadata.prompt_token_count = 120
    mock_raw_resp.usage_metadata.candidates_token_count = 45
    mock_raw_resp.usage_metadata.total_token_count = 165

    provider._client.aio.models.generate_content = AsyncMock(return_value=mock_raw_resp)

    tool = ToolSpec(
        name="gcal_list_events",
        description="Lista eventos",
        parameters={"type": "object", "properties": {"days_ahead": {"type": "integer"}}},
    )

    response = await provider.generate(
        messages=[Message.user("¿Qué tengo hoy?")],
        tools=[tool],
        options=GenerateOptions(temperature=0.5, system_instruction="Eres Norberto"),
    )

    assert response.content == "Respuesta del modelo"
    assert len(response.tool_calls) == 1
    assert response.tool_calls[0].name == "gcal_list_events"
    assert response.tool_calls[0].arguments == {"days_ahead": 1}
    assert response.usage.total_tokens == 165


def test_factory_gemini_valid():
    """La factoría inicializa GeminiProvider cuando se configuran las variables adecuadas."""
    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123,
        llm_provider="gemini",
        llm_model="gemini-2.5-flash",
        gemini_api_key=SecretStr("real_api_key_123"),
    )
    provider = get_llm_provider(settings)
    assert isinstance(provider, LLMProvider)
    assert provider.provider_name == "gemini"
    assert provider.model_name == "gemini-2.5-flash"


def test_factory_missing_api_key():
    """La factoría lanza error si falta la API Key del proveedor."""
    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123,
        llm_provider="gemini",
        gemini_api_key=None,
    )
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        get_llm_provider(settings)


def test_factory_unsupported_provider():
    """La factoría lanza error si se solicita un proveedor no registrado."""
    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=123,
        llm_provider="desconocido",
    )
    with pytest.raises(ValueError, match="no soportado"):
        get_llm_provider(settings)
