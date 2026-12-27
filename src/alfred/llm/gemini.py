"""Adaptador oficial para Google Gemini utilizando google-genai SDK."""

import asyncio
import base64
import copy
import json
import logging
import time
import uuid
from typing import Any, Dict, List, Optional, Sequence, Tuple

from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from alfred.llm.base import LLMProvider
from alfred.llm.errors import (
    QUOTA_RESET_TZ,
    error_status_code,
    is_billing_error,
    is_daily_quota_error,
    next_quota_reset,
)
from alfred.llm.types import (
    GenerateOptions,
    LLMResponse,
    Message,
    Role,
    ToolCall,
    ToolSpec,
    Usage,
)

logger = logging.getLogger("alfred.llm.gemini")


def clean_schema_for_gemini(schema: Dict[str, Any]) -> Dict[str, Any]:
    """Limpia y normaliza un JSON Schema para la compatibilidad con Gemini."""
    if not isinstance(schema, dict):
        return {}

    cleaned = copy.deepcopy(schema)
    # Eliminar metacampos incompatibles de JSON Schema estándar
    for bad_key in ("$schema", "$id", "$defs", "definitions"):
        cleaned.pop(bad_key, None)

    # JSON Schema permite `type: ["integer", "null"]`; google-genai espera un tipo único + nullable
    raw_type = cleaned.get("type")
    if isinstance(raw_type, list):
        non_null = [t for t in raw_type if isinstance(t, str) and t.lower() != "null"]
        if any(isinstance(t, str) and t.lower() == "null" for t in raw_type):
            cleaned["nullable"] = True
        if non_null:
            cleaned["type"] = non_null[0]
        else:
            cleaned.pop("type", None)

    # Pydantic/FastMCP también emiten `anyOf`/`oneOf` con `{"type": "null"}` para campos opcionales
    for union_key in ("anyOf", "oneOf"):
        variants = cleaned.get(union_key)
        if isinstance(variants, list):
            non_null_variants = [
                v for v in variants if not (isinstance(v, dict) and v.get("type") == "null")
            ]
            has_null = len(non_null_variants) < len(variants)
            if len(non_null_variants) == 1 and isinstance(non_null_variants[0], dict):
                merged = clean_schema_for_gemini(non_null_variants[0])
                cleaned.pop(union_key, None)
                for key, val in merged.items():
                    cleaned.setdefault(key, val)
                if has_null:
                    cleaned["nullable"] = True
            else:
                cleaned[union_key] = [
                    clean_schema_for_gemini(v) if isinstance(v, dict) else v
                    for v in non_null_variants
                ]
                if has_null:
                    cleaned["nullable"] = True

    if "properties" in cleaned and "type" not in cleaned:
        cleaned["type"] = "object"

    if "properties" in cleaned and isinstance(cleaned["properties"], dict):
        for prop_name, prop_schema in list(cleaned["properties"].items()):
            if isinstance(prop_schema, dict):
                cleaned["properties"][prop_name] = clean_schema_for_gemini(prop_schema)

    if "items" in cleaned and isinstance(cleaned["items"], dict):
        cleaned["items"] = clean_schema_for_gemini(cleaned["items"])

    return cleaned


_THINKING_LEVELS = ("MINIMAL", "LOW", "MEDIUM", "HIGH")
_GEMINI_25_BUDGETS = {"MINIMAL": 0, "LOW": 512, "MEDIUM": 2048, "HIGH": 4096}


def _thinking_config_for(model_name: str, level: Optional[str]) -> Optional[types.ThinkingConfig]:
    """Traduce un nivel ('minimal'..'high') a ThinkingConfig según la familia de modelos."""
    if not level:
        return None
    normalized = level.strip().upper()
    if normalized not in _THINKING_LEVELS:
        return None
    lowered = model_name.lower()
    if lowered.startswith(("gemini-3", "gemini-4")):
        return types.ThinkingConfig(thinking_level=types.ThinkingLevel(normalized))
    if lowered.startswith("gemini-2.5"):
        return types.ThinkingConfig(thinking_budget=_GEMINI_25_BUDGETS[normalized])
    return None


class GeminiProvider(LLMProvider):
    """Adaptador de Gemini para la interfaz agnóstica LLMProvider."""

    # En el nivel de pago cada salto cuesta dinero: primero los Flash-Lite y, como último
    # recurso, un Flash completo (más del doble de caro por token)
    _DEFAULT_FALLBACK_CHAIN = (
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-flash-lite-latest",
        "gemini-3.8-flash",
    )

    # Tiempo máximo por petición HTTP a Gemini (ms): evita que un socket colgado congele Telegram
    DEFAULT_TIMEOUT_MS = 90_000

    def __init__(
        self,
        api_key: str,
        model_name: str = "gemini-3.5-flash-lite",
        fallback_model: Optional[str] = None,
        fallback_chain: Optional[Sequence[str]] = None,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
    ) -> None:
        """`fallback_chain` sustituye a la cadena por defecto (y a `fallback_model`): una tarea
        que necesita un modelo capaz no debe acabar en un Flash-Lite."""
        self._api_key = api_key
        self._model_name = model_name
        self._fallback_model = fallback_model
        self._fallback_chain = tuple(fallback_chain) if fallback_chain is not None else None
        self._timeout_ms = timeout_ms
        self._exhausted_until: Dict[str, float] = {}
        self._tools_cache: Dict[Tuple[Tuple[str, str, str], ...], List[types.Tool]] = {}
        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=timeout_ms,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )

    def _get_candidate_models(self) -> List[str]:
        """Devuelve la cadena de modelos priorizando los que no tengan cuota diaria agotada."""
        raw_chain: List[str] = [self._model_name]
        if self._fallback_chain is not None:
            fallbacks: Sequence[str] = self._fallback_chain
        else:
            fallbacks = ((self._fallback_model,) if self._fallback_model else ()) + (
                self._DEFAULT_FALLBACK_CHAIN
            )
        for candidate in fallbacks:
            if candidate and candidate not in raw_chain:
                raw_chain.append(candidate)

        # Reloj de pared: el monotónico no avanza mientras el portátil está suspendido
        now = time.time()
        active = [m for m in raw_chain if self._exhausted_until.get(m, 0.0) <= now]
        exhausted = [m for m in raw_chain if self._exhausted_until.get(m, 0.0) > now]
        return active + exhausted

    @property
    def provider_name(self) -> str:
        return "gemini"

    @property
    def model_name(self) -> str:
        return self._model_name

    def _convert_messages(self, messages: List[Message]) -> List[types.Content]:
        """Convierte los mensajes neutros de Alfred a Content de Gemini."""
        contents: List[types.Content] = []
        # Gemini 3.x exige conservar `thought_signature` dentro del turno activo, pero reenviar
        # firmas de turnos pasados bloquea el razonamiento en 0 tokens en modelos Flash-Lite.
        last_user_idx = max((i for i, m in enumerate(messages) if m.role == Role.USER), default=-1)

        for idx, msg in enumerate(messages):
            if msg.role == Role.SYSTEM:
                # Las instrucciones de sistema se envían en GenerateContentConfig
                continue

            parts: List[types.Part] = []

            if msg.role == Role.USER:
                if msg.content:
                    parts.append(types.Part.from_text(text=msg.content))
                for att in msg.attachments or []:
                    parts.append(types.Part.from_bytes(data=att.data, mime_type=att.mime_type))
                contents.append(types.Content(role="user", parts=parts))

            elif msg.role == Role.ASSISTANT:
                if msg.content:
                    parts.append(types.Part.from_text(text=msg.content))
                if msg.tool_calls:
                    keep_signature = idx > last_user_idx
                    for call in msg.tool_calls:
                        p = types.Part.from_function_call(
                            name=call.name,
                            args=call.arguments,
                        )
                        if keep_signature and call.thought_signature:
                            try:
                                p.thought_signature = base64.b64decode(call.thought_signature)
                            except Exception:
                                p.thought_signature = b"skip_thought_signature_validator"
                        else:
                            p.thought_signature = b"skip_thought_signature_validator"
                        parts.append(p)
                contents.append(types.Content(role="model", parts=parts))

            elif msg.role == Role.TOOL:
                if msg.tool_results:
                    for result in msg.tool_results:
                        parts.append(
                            types.Part.from_function_response(
                                name=result.name,
                                response={
                                    "result": result.content,
                                    "is_error": result.is_error,
                                },
                            )
                        )
                # En Gemini las respuestas a herramientas se envían con role='user'
                contents.append(types.Content(role="user", parts=parts))

        return contents

    def _convert_tools(self, tools: List[ToolSpec]) -> List[types.Tool]:
        """Convierte especificaciones neutras de herramientas a Tools de Gemini (con caché)."""
        cache_key = tuple(
            (tool.name, tool.description, json.dumps(tool.parameters, sort_keys=True))
            for tool in tools
        )
        cached = self._tools_cache.get(cache_key)
        if cached is not None:
            return cached

        declarations: List[types.FunctionDeclaration] = []
        for tool in tools:
            params = clean_schema_for_gemini(tool.parameters)
            declarations.append(
                types.FunctionDeclaration(
                    name=tool.name,
                    description=tool.description,
                    parameters=params if params else None,  # type: ignore[arg-type]
                )
            )
        converted = [types.Tool(function_declarations=declarations)]
        if len(self._tools_cache) >= 16:
            self._tools_cache.clear()
        self._tools_cache[cache_key] = converted
        return converted

    async def generate(
        self,
        messages: List[Message],
        tools: Optional[List[ToolSpec]] = None,
        options: Optional[GenerateOptions] = None,
    ) -> LLMResponse:
        """Invoca a Gemini asíncronamente y devuelve un LLMResponse normalizado."""
        opts = options or GenerateOptions()
        contents = self._convert_messages(messages)

        config_kwargs: Dict[str, Any] = {
            "temperature": opts.temperature,
        }

        # Extraer instrucciones del sistema (de options o del primer mensaje SYSTEM)
        system_inst = opts.system_instruction
        if not system_inst:
            for m in messages:
                if m.role == Role.SYSTEM and m.content:
                    system_inst = m.content
                    break

        if system_inst:
            config_kwargs["system_instruction"] = system_inst

        if opts.max_tokens:
            config_kwargs["max_output_tokens"] = opts.max_tokens

        if opts.response_mime_type:
            config_kwargs["response_mime_type"] = opts.response_mime_type

        if tools:
            config_kwargs["tools"] = self._convert_tools(tools)

        candidates = self._get_candidate_models()
        if opts.preferred_model and opts.preferred_model in candidates:
            candidates = [
                opts.preferred_model,
                *(m for m in candidates if m != opts.preferred_model),
            ]
        retries = max(4, len(candidates))
        delay = 1.0
        raw_response = None
        for attempt in range(1, retries + 1):
            model_to_use = candidates[min(attempt - 1, len(candidates) - 1)]
            model_kwargs = dict(config_kwargs)
            thinking_cfg = _thinking_config_for(model_to_use, opts.thinking_level)
            if thinking_cfg is not None:
                model_kwargs["thinking_config"] = thinking_cfg
            config = types.GenerateContentConfig(**model_kwargs)
            try:
                raw_response = await asyncio.wait_for(
                    self._client.aio.models.generate_content(
                        model=model_to_use,
                        contents=contents,
                        config=config,
                    ),
                    timeout=self._timeout_ms / 1000.0 + 5.0,
                )
                break
            except Exception as e:
                err_str = str(e)
                # El límite por minuto también usa la métrica free_tier_requests: solo PerDay
                # justifica apartar el modelo, y hasta el reinicio real de la cuota
                is_daily_quota = is_daily_quota_error(err_str)
                if is_daily_quota:
                    self._exhausted_until[model_to_use] = next_quota_reset(
                        QUOTA_RESET_TZ
                    ).timestamp()

                # El código sale del error, no de buscar «500» en el texto: un 400 cuyo mensaje
                # cite una cifra o un estado no es transitorio
                status = error_status_code(e)
                is_other_client_error = (
                    status is not None and 400 <= status < 500 and status not in (408, 429)
                )
                is_timeout = isinstance(e, TimeoutError) or (
                    not is_other_client_error
                    and (
                        status in (408, 504)
                        or any(mark in err_str for mark in ("DEADLINE_EXCEEDED", "timed out"))
                    )
                )
                is_server_error = isinstance(e, genai_errors.ServerError) or (
                    not is_other_client_error
                    and (
                        status in (500, 502, 503)
                        or any(
                            mark in err_str
                            for mark in (
                                "INTERNAL",
                                "ServiceUnavailable",
                                "overloaded",
                                "UNAVAILABLE",
                            )
                        )
                    )
                )
                is_rate_limited = status == 429 or (
                    not is_other_client_error
                    and any(mark in err_str for mark in ("ResourceExhausted", "rate limit"))
                )
                is_transient = not is_billing_error(err_str) and (
                    is_daily_quota or is_timeout or is_server_error or is_rate_limited
                )
                next_model = candidates[min(attempt, len(candidates) - 1)]
                stop_same_model = (is_daily_quota or is_timeout) and next_model == model_to_use
                can_retry = is_transient and attempt < retries and not stop_same_model
                if can_retry:
                    code_hint = getattr(e, "code", None)
                    err_label = (
                        f"{type(e).__name__} ({code_hint})" if code_hint else type(e).__name__
                    )
                    logger.warning(
                        "Error transitorio en '%s' (%s, intento %d/%d). Conmutando a '%s'...",
                        model_to_use,
                        err_label,
                        attempt,
                        retries,
                        next_model,
                    )
                    if not is_daily_quota and next_model == model_to_use:
                        await asyncio.sleep(delay)
                        delay *= 2.0
                else:
                    code_hint = getattr(e, "code", None)
                    err_label = (
                        f"{type(e).__name__} ({code_hint})" if code_hint else type(e).__name__
                    )
                    logger.error("Error al invocar API de Gemini (%s): %s", model_to_use, err_label)
                    raise

        if raw_response is None:
            raise RuntimeError("No se obtuvo respuesta de Gemini tras agotar reintentos.")

        # Procesar respuesta
        text_content: Optional[str] = None
        tool_calls: List[ToolCall] = []

        if raw_response.candidates:
            candidate = raw_response.candidates[0]
            # MAX_TOKENS, SAFETY, RECITATION…: el texto puede llegar incompleto
            finish = getattr(candidate.finish_reason, "name", candidate.finish_reason)
            if isinstance(finish, str) and finish not in ("STOP", "FINISH_REASON_UNSPECIFIED"):
                logger.warning(
                    "Gemini (%s) cortó la respuesta por '%s': puede estar incompleta.",
                    model_to_use,
                    finish,
                )
            if candidate.content and candidate.content.parts:
                text_parts = []
                for part in candidate.content.parts:
                    if part.text:
                        text_parts.append(part.text)
                    if part.function_call:
                        call_name = part.function_call.name
                        call_args = dict(part.function_call.args or {})
                        call_id = f"call_{uuid.uuid4().hex[:8]}"
                        thought_sig: Optional[str] = None
                        if getattr(part, "thought_signature", None):
                            sig_val = part.thought_signature
                            if isinstance(sig_val, bytes):
                                thought_sig = base64.b64encode(sig_val).decode("ascii")
                            elif isinstance(sig_val, str):
                                thought_sig = sig_val
                        tool_calls.append(
                            ToolCall(
                                id=call_id,
                                name=call_name or "",
                                arguments=call_args,
                                thought_signature=thought_sig,
                            )
                        )
                if text_parts:
                    text_content = "".join(text_parts)

        # Extraer métricas de uso
        usage = Usage()
        if raw_response.usage_metadata:
            meta = raw_response.usage_metadata
            usage.prompt_tokens = meta.prompt_token_count or 0
            usage.completion_tokens = meta.candidates_token_count or 0
            usage.total_tokens = meta.total_token_count or 0
            usage.cached_tokens = meta.cached_content_token_count or 0
            usage.thoughts_tokens = meta.thoughts_token_count or 0

        provider_meta: Dict[str, Any] = {
            "model_version": getattr(raw_response, "model_version", self._model_name),
            "model": model_to_use,  # El solicitado, que es el que fija el precio
        }

        return LLMResponse(
            content=text_content,
            tool_calls=tool_calls,
            usage=usage,
            provider_meta=provider_meta,
        )
