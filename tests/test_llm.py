"""Tests para la capa LLM agnóstica y el adaptador GeminiProvider."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import SecretStr

from alfred.config import Settings
from alfred.llm.base import LLMProvider
from alfred.llm.factory import get_llm_provider
from alfred.llm.gemini import GeminiProvider, clean_schema_for_gemini
from alfred.llm.types import (
    GenerateOptions,
    LLMResponse,
    Message,
    Role,
    ToolCall,
    ToolResult,
    ToolSpec,
)


@pytest.fixture(autouse=True)
def _fast_genai_client(monkeypatch):
    """Evita cargar los certificados SSL del sistema (~190 ms) en cada GeminiProvider de test."""
    import alfred.llm.gemini as gemini_mod

    class _StubGenAIClient:
        def __init__(self, *, api_key=None, http_options=None, **_kwargs):
            self.api_key = api_key
            self._api_client = MagicMock()
            self._api_client._http_options = http_options
            self.aio = MagicMock()
            self.aio.models = MagicMock()
            self.aio.models.generate_content = AsyncMock()

    monkeypatch.setattr(gemini_mod.genai, "Client", _StubGenAIClient)


def test_neutral_types():
    """Verifica la creación y comportamiento de los tipos neutros."""
    u = Message.user("Hola Alfred")
    assert u.role == Role.USER
    assert u.content == "Hola Alfred"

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


def test_clean_schema_for_gemini_nullable_types_and_anyof():
    """Regresión: MCP/FastMCP con type=['integer', 'null'] o anyOf+[null] no rompe Gemini."""
    from google.genai import types

    raw_schema = {
        "type": "object",
        "properties": {
            "days": {"type": ["integer", "null"], "description": "Días opcionales"},
            "tag": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
                "description": "Etiqueta opcional",
            },
            "ids": {
                "type": "array",
                "items": {"type": ["integer", "null"]},
            },
        },
    }
    cleaned = clean_schema_for_gemini(raw_schema)
    assert cleaned["properties"]["days"]["type"] == "integer"
    assert cleaned["properties"]["days"]["nullable"] is True
    assert cleaned["properties"]["tag"]["type"] == "string"
    assert cleaned["properties"]["tag"]["nullable"] is True
    assert "anyOf" not in cleaned["properties"]["tag"]
    assert cleaned["properties"]["ids"]["items"]["type"] == "integer"
    assert cleaned["properties"]["ids"]["items"]["nullable"] is True

    # Debe validar sin lanzar ValueError/AttributeError en google-genai
    decl = types.FunctionDeclaration(
        name="sample_mcp_tool",
        description="Herramienta con parámetros opcionales",
        parameters=cleaned,  # type: ignore[arg-type]
    )
    assert decl.name == "sample_mcp_tool"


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
    mock_raw_resp.usage_metadata.cached_content_token_count = 100
    mock_raw_resp.usage_metadata.thoughts_token_count = 12

    provider._client.aio.models.generate_content = AsyncMock(return_value=mock_raw_resp)

    tool = ToolSpec(
        name="gcal_list_events",
        description="Lista eventos",
        parameters={"type": "object", "properties": {"days_ahead": {"type": "integer"}}},
    )

    response = await provider.generate(
        messages=[Message.user("¿Qué tengo hoy?")],
        tools=[tool],
        options=GenerateOptions(temperature=0.5, system_instruction="Eres Alfred"),
    )

    assert response.content == "Respuesta del modelo"
    assert len(response.tool_calls) == 1
    assert response.tool_calls[0].name == "gcal_list_events"
    assert response.tool_calls[0].arguments == {"days_ahead": 1}
    assert response.usage.total_tokens == 165
    assert response.provider_meta["model"] == "gemini-2.5-flash"
    assert response.usage.cached_tokens == 100 and response.usage.thoughts_tokens == 12


@pytest.mark.asyncio
async def test_gemini_logs_truncated_responses(caplog):
    """Una respuesta cortada por el modelo (p. ej. MAX_TOKENS) queda registrada en el log."""
    from google.genai import types

    provider = GeminiProvider(api_key="fake_key", model_name="gemini-2.5-flash")
    part = MagicMock()
    part.text = "Respuesta a medi"
    part.function_call = None
    candidate = MagicMock()
    candidate.content.parts = [part]
    candidate.finish_reason = types.FinishReason.MAX_TOKENS
    raw = MagicMock()
    raw.candidates = [candidate]
    provider._client.aio.models.generate_content = AsyncMock(return_value=raw)

    with caplog.at_level("WARNING", logger="alfred.llm.gemini"):
        response = await provider.generate(messages=[Message.user("hola")])

    assert response.content == "Respuesta a medi"
    assert "MAX_TOKENS" in caplog.text
    assert "Respuesta a medi" not in caplog.text  # Nunca el contenido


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


def test_gemini_user_attachments_become_inline_parts():
    """Las imágenes adjuntas al mensaje del usuario se envían como partes binarias."""
    from alfred.llm.types import Attachment

    provider = GeminiProvider(api_key="fake_key", model_name="gemini-2.5-flash")
    msg = Message.user("¿Qué es esto?", attachments=[Attachment("image/jpeg", b"\xff\xd8jpeg")])
    contents = provider._convert_messages([msg])
    assert contents[0].parts[0].text == "¿Qué es esto?"
    assert contents[0].parts[1].inline_data.mime_type == "image/jpeg"
    assert contents[0].parts[1].inline_data.data == b"\xff\xd8jpeg"


def test_factory_light_provider_and_fallback():
    from alfred.llm.factory import get_light_llm_provider

    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=1,
        gemini_api_key="k",
        llm_model="gemini-flash-latest",
        llm_fallback_model="gemini-2.5-flash",
        llm_light_model=None,
    )
    assert get_light_llm_provider(settings) is None
    settings.llm_light_model = "gemini-3.5-flash-lite"
    light = get_light_llm_provider(settings)
    assert light is not None and light.model_name == "gemini-3.5-flash-lite"
    provider = get_llm_provider(settings)
    assert provider._fallback_model == "gemini-2.5-flash"  # type: ignore[attr-defined]
    candidates = provider._get_candidate_models()  # type: ignore[attr-defined]
    assert candidates[0] == "gemini-flash-latest"
    # Los Flash-Lite (baratos) van antes que el Flash completo de último recurso
    assert candidates.index("gemini-3.1-flash-lite") < candidates.index("gemini-3.8-flash")
    assert candidates[-1] == "gemini-3.8-flash"


DAILY_429 = (
    "429 RESOURCE_EXHAUSTED. {'error': {'code': 429, 'details': [{'violations': [{'quotaMetric': "
    "'generativelanguage.googleapis.com/generate_content_free_tier_requests', "
    "'quotaId': 'GenerateRequestsPerDayPerProjectPerModel-FreeTier'}]}]}}"
)
MINUTE_429 = DAILY_429.replace("PerDay", "PerMinute")


def _ok_response():
    part = MagicMock()
    part.text = "ok"
    part.function_call = None
    candidate = MagicMock()
    candidate.content.parts = [part]
    raw = MagicMock()
    raw.candidates = [candidate]
    return raw


@pytest.mark.asyncio
@pytest.mark.parametrize("error, marks_exhausted", [(DAILY_429, True), (MINUTE_429, False)])
async def test_gemini_switches_model_and_only_parks_daily_quota(error, marks_exhausted):
    provider = GeminiProvider(api_key="k", model_name="main-model", fallback_model="backup-model")
    provider._client.aio.models.generate_content = AsyncMock(
        side_effect=[Exception(error), _ok_response()]
    )

    response = await provider.generate(messages=[Message.user("hola")])

    assert response.content == "ok"
    second_call = provider._client.aio.models.generate_content.call_args_list[1]
    assert second_call.kwargs["model"] == "backup-model"
    assert ("main-model" in provider._exhausted_until) is marks_exhausted
    if marks_exhausted:
        # Apartado hasta el reinicio real de la cuota, no una hora fija
        assert provider._get_candidate_models()[-1] == "main-model"


def test_next_quota_reset_is_pacific_midnight_in_madrid():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from alfred.llm.errors import next_quota_reset

    madrid = ZoneInfo("Europe/Madrid")
    evening = datetime(2026, 11, 3, 20, 3, tzinfo=madrid)
    reset = next_quota_reset(madrid, evening)
    assert (reset.day, reset.hour, reset.minute) == (4, 9, 0)


def test_describe_llm_error_messages():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from alfred.llm.errors import describe_llm_error

    madrid = ZoneInfo("Europe/Madrid")
    evening = datetime(2026, 11, 3, 20, 3, tzinfo=madrid)
    early = datetime(2026, 11, 4, 7, 30, tzinfo=madrid)

    assert "mañana a las 09:00" in describe_llm_error(Exception(DAILY_429), madrid, evening)
    assert "hoy a las 09:00" in describe_llm_error(Exception(DAILY_429), madrid, early)
    assert "por minuto" in describe_llm_error(Exception(MINUTE_429), madrid, evening)
    assert "saturados" in describe_llm_error(Exception("503 UNAVAILABLE"), madrid, evening)
    assert describe_llm_error(ValueError("otra cosa"), madrid, evening) is None


BILLING_402 = (
    "402 RESOURCE_EXHAUSTED. {'error': {'code': 402, 'message': 'Your prepayment credits are "
    "depleted. Please go to AI Studio to manage your project and billing.', "
    "'status': 'RESOURCE_EXHAUSTED'}}"
)


def test_prepay_billing_error_is_not_reported_as_rate_limit():
    from zoneinfo import ZoneInfo

    from alfred.llm.errors import describe_llm_error, is_billing_error

    assert is_billing_error(BILLING_402) and not is_billing_error(MINUTE_429)
    message = describe_llm_error(Exception(BILLING_402), ZoneInfo("Europe/Madrid"))
    assert message is not None and "saldo prepagado" in message and "por minuto" not in message


@pytest.mark.asyncio
async def test_billing_error_does_not_walk_the_fallback_chain():
    """Todos los modelos comparten la cuenta de facturación: no se prueban uno tras otro."""
    provider = GeminiProvider(api_key="k", model_name="gemini-3.5-flash-lite")
    provider._client.aio.models.generate_content = AsyncMock(side_effect=Exception(BILLING_402))

    with pytest.raises(Exception, match="402"):
        await provider.generate(messages=[Message.user("hola")])

    assert provider._client.aio.models.generate_content.await_count == 1


@pytest.mark.asyncio
async def test_gemini_thinking_level_mapping():
    """Gemini 3.x usa thinking_level, 2.5 usa thinking_budget y desconocidos lo omiten."""
    from google.genai import types

    p3 = GeminiProvider(api_key="k", model_name="gemini-3.5-flash-lite")
    p3._client.aio.models.generate_content = AsyncMock(return_value=_ok_response())
    await p3.generate(
        messages=[Message.user("plan")],
        options=GenerateOptions(thinking_level="medium"),
    )
    cfg3 = p3._client.aio.models.generate_content.await_args.kwargs["config"]
    assert cfg3.thinking_config.thinking_level == types.ThinkingLevel.MEDIUM

    p25 = GeminiProvider(api_key="k", model_name="gemini-2.5-flash")
    p25._client.aio.models.generate_content = AsyncMock(return_value=_ok_response())
    await p25.generate(
        messages=[Message.user("plan")],
        options=GenerateOptions(thinking_level="low"),
    )
    cfg25 = p25._client.aio.models.generate_content.await_args.kwargs["config"]
    assert cfg25.thinking_config.thinking_budget == 512

    p_alias = GeminiProvider(api_key="k", model_name="gemini-flash-lite-latest")
    p_alias._client.aio.models.generate_content = AsyncMock(return_value=_ok_response())
    await p_alias.generate(
        messages=[Message.user("plan")],
        options=GenerateOptions(thinking_level="medium"),
    )
    cfg_alias = p_alias._client.aio.models.generate_content.await_args.kwargs["config"]
    assert cfg_alias.thinking_config is None


@pytest.mark.asyncio
async def test_gemini_explicit_fallback_chain_and_json_output():
    """Una cadena propia sustituye a la de Flash-Lite y se puede pedir solo JSON."""
    provider = GeminiProvider(
        api_key="k",
        model_name="gemini-4-argon",
        fallback_model="backup-model",
        fallback_chain=["gemini-3.1-pro-preview", "gemini-3.8-flash"],
    )
    assert provider._get_candidate_models() == [
        "gemini-4-argon",
        "gemini-3.1-pro-preview",
        "gemini-3.8-flash",
    ]
    provider._client.aio.models.generate_content = AsyncMock(return_value=_ok_response())

    await provider.generate(
        messages=[Message.user("plan")],
        options=GenerateOptions(response_mime_type="application/json"),
    )

    config = provider._client.aio.models.generate_content.call_args.kwargs["config"]
    assert config.response_mime_type == "application/json"


def test_gemini_strips_stale_prior_turn_thought_signatures():
    """Solo las llamadas del turno activo conservan thought_signature; las antiguas usan bypass."""
    provider = GeminiProvider(api_key="k", model_name="gemini-3.5-flash-lite")
    old_call = ToolCall(id="old1", name="termo_estado", arguments={}, thought_signature="b2xk")
    cur_call = ToolCall(
        id="cur1", name="termo_modo", arguments={"modo": "auto"}, thought_signature="Y3Vy"
    )
    messages = [
        Message.user("¿Cómo está el termo?"),
        Message.assistant(tool_calls=[old_call]),
        Message.tool([ToolResult(call_id="old1", name="termo_estado", content="{}")]),
        Message.assistant("Está en auto."),
        Message.user("Pásalo a auto"),
        Message.assistant(tool_calls=[cur_call]),
        Message.tool([ToolResult(call_id="cur1", name="termo_modo", content="{}")]),
    ]

    contents = provider._convert_messages(messages)
    # contents[1] = old_call (antes del último USER), contents[5] = cur_call (turno activo)
    assert contents[1].parts[0].thought_signature == b"skip_thought_signature_validator"
    assert contents[5].parts[0].thought_signature == b"cur"


@pytest.mark.asyncio
async def test_gemini_provider_enforces_timeout_and_describes_it():
    """Un socket colgado en Gemini expira por timeout en vez de congelar Telegram."""
    import asyncio
    from zoneinfo import ZoneInfo

    from alfred.llm.errors import describe_llm_error

    provider = GeminiProvider(api_key="k", model_name="gemini-3.5-flash-lite", timeout_ms=50)
    assert provider._client._api_client._http_options.timeout == 50

    async def hung_generate(**_kwargs):
        await asyncio.sleep(10)

    provider._client.aio.models.generate_content = AsyncMock(side_effect=hung_generate)
    # Reducir el margen interno a 0 para que el test acabe en ~50 ms
    provider._timeout_ms = -4950
    with pytest.raises(TimeoutError):
        await provider.generate(messages=[Message.user("hola")])

    friendly = describe_llm_error(TimeoutError("timed out"), ZoneInfo("Europe/Madrid"))
    assert friendly and "tardado demasiado" in friendly


@pytest.mark.asyncio
async def test_gemini_daily_quota_stops_instead_of_retrying_last_model():
    """En cadenas de <4 modelos, una cuota diaria agotada en el último no reintenta el mismo modelo."""
    provider = GeminiProvider(
        api_key="k",
        model_name="gemini-4-argon",
        fallback_chain=["gemini-3.1-pro-preview"],
    )
    provider._client.aio.models.generate_content = AsyncMock(side_effect=Exception(DAILY_429))

    with pytest.raises(Exception, match="429"):
        await provider.generate(messages=[Message.user("hola")])

    assert provider._client.aio.models.generate_content.await_count == 2


def test_gemini_convert_tools_caches_by_schema(monkeypatch):
    """`_convert_tools` reutiliza el resultado mientras no cambien las especificaciones."""
    from alfred.llm import gemini as gemini_mod
    from alfred.llm.types import ToolSpec

    calls = 0
    real_clean = gemini_mod.clean_schema_for_gemini

    def counting_clean(schema):
        nonlocal calls
        calls += 1
        return real_clean(schema)

    monkeypatch.setattr(gemini_mod, "clean_schema_for_gemini", counting_clean)
    provider = GeminiProvider(api_key="k")
    specs = [
        ToolSpec(name="ping", description="p", parameters={"type": "object", "properties": {}})
    ]

    first = provider._convert_tools(specs)
    second = provider._convert_tools(specs)

    assert first is second
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status_code, payload",
    [
        (500, {"error": {"code": 500, "message": "Internal error", "status": "INTERNAL"}}),
        (
            504,
            {"error": {"code": 504, "message": "Deadline exceeded", "status": "DEADLINE_EXCEEDED"}},
        ),
    ],
)
async def test_gemini_server_error_falls_back_to_next_model(status_code, payload):
    """Regresión: un ServerError 500/504 en Argon debe conmutar al respaldo del planificador."""
    from google.genai import errors as genai_errors

    provider = GeminiProvider(
        api_key="k",
        model_name="gemini-4-argon",
        fallback_chain=["gemini-3.1-pro-preview", "gemini-3.8-flash"],
    )
    provider._client.aio.models.generate_content = AsyncMock(
        side_effect=[genai_errors.ServerError(status_code, payload, None), _ok_response()]
    )

    response = await provider.generate(messages=[Message.user("plan")])

    assert response.content == "ok"
    assert provider._client.aio.models.generate_content.await_count == 2
    assert (
        provider._client.aio.models.generate_content.call_args_list[1].kwargs["model"]
        == "gemini-3.1-pro-preview"
    )


@pytest.mark.asyncio
async def test_gemini_client_error_mentioning_5xx_digits_is_not_transient():
    """Un 400 cuyo mensaje cita «1500» o «INTERNAL» no recorre la cadena de respaldo."""
    from google.genai import errors as genai_errors

    provider = GeminiProvider(
        api_key="k",
        model_name="gemini-4-argon",
        fallback_chain=["gemini-3.1-pro-preview"],
    )
    payload = {
        "error": {
            "code": 400,
            "message": "Request exceeds 1500 tokens; INTERNAL limit 5040",
            "status": "INVALID_ARGUMENT",
        }
    }
    provider._client.aio.models.generate_content = AsyncMock(
        side_effect=genai_errors.ClientError(400, payload, None)
    )

    with pytest.raises(genai_errors.ClientError):
        await provider.generate(messages=[Message.user("plan")])
    assert provider._client.aio.models.generate_content.await_count == 1


def test_error_status_code_reads_only_the_real_code():
    from alfred.llm.errors import error_status_code

    assert error_status_code(Exception("503 UNAVAILABLE")) == 503
    assert error_status_code(Exception("{'error': {'code': 504, 'message': 'x'}}")) == 504
    assert error_status_code(Exception("Request exceeds 1500 tokens")) is None
    assert error_status_code(Exception("límite de 500 elementos")) is None


@pytest.mark.asyncio
async def test_gemini_timeout_falls_back_and_does_not_retry_last_model():
    """Un TimeoutError salta al siguiente modelo, pero no reintenta el último si vuelve a expirar."""
    provider = GeminiProvider(
        api_key="k",
        model_name="gemini-4-argon",
        fallback_chain=["gemini-3.1-pro-preview"],
    )
    provider._client.aio.models.generate_content = AsyncMock(
        side_effect=[TimeoutError("timed out"), _ok_response()]
    )

    response = await provider.generate(messages=[Message.user("plan")])
    assert response.content == "ok"
    assert (
        provider._client.aio.models.generate_content.call_args_list[1].kwargs["model"]
        == "gemini-3.1-pro-preview"
    )

    provider._client.aio.models.generate_content = AsyncMock(side_effect=TimeoutError("timed out"))
    with pytest.raises(TimeoutError):
        await provider.generate(messages=[Message.user("plan")])
    assert provider._client.aio.models.generate_content.await_count == 2


def test_describe_llm_error_handles_server_errors():
    from zoneinfo import ZoneInfo

    from alfred.llm.errors import describe_llm_error

    tz = ZoneInfo("Europe/Madrid")
    msg_504 = describe_llm_error(Exception("504 DEADLINE_EXCEEDED"), tz)
    msg_500 = describe_llm_error(Exception("500 INTERNAL"), tz)
    assert msg_504 and "tardado demasiado" in msg_504
    assert msg_500 and "servidores de Gemini" in msg_500
