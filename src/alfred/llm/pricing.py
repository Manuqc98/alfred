"""Precios de la API de Gemini para estimar el gasto (USD por millón de tokens)."""

from dataclasses import dataclass

from alfred.llm.types import Usage


@dataclass(frozen=True)
class ModelPrice:
    input: float
    cached_input: float
    output: float


# Flash completos: tarifa vigente desde el 1/1/2027 (el doble de la promocional de 2026).
# Para un aviso de presupuesto es mejor sobrestimar que quedarse corto.
_FLASH = ModelPrice(input=1.50, cached_input=0.15, output=7.50)
_FLASH_LITE_35 = ModelPrice(input=0.30, cached_input=0.03, output=2.50)

# Fuente: aistudio.google.com/docs/pricing (nivel estándar, noviembre de 2026).
# El pensamiento (thinking) del modelo se cobra como salida.
MODEL_PRICES = {
    "gemini-3.5-flash-lite": _FLASH_LITE_35,
    "gemini-flash-lite-latest": _FLASH_LITE_35,
    "gemini-3.1-flash-lite": ModelPrice(input=0.25, cached_input=0.025, output=1.50),
    "gemini-2.5-flash": ModelPrice(input=0.30, cached_input=0.03, output=2.50),
    "gemini-2.5-flash-lite": ModelPrice(input=0.10, cached_input=0.01, output=0.40),
    "gemini-3-flash-preview": ModelPrice(input=0.50, cached_input=0.05, output=3.00),
    "gemini-3.5-flash": _FLASH,
    "gemini-3.6-flash": _FLASH,
    "gemini-3.8-flash": _FLASH,
    "gemini-flash-latest": _FLASH,
    # Modelos capaces del planificador de gimnasio (ADR-022). Argon, con la tarifa estándar
    # desde el 1/12/2026 (la de lanzamiento era la mitad); el Pro, con prompts de menos de 200k
    "gemini-4-argon": ModelPrice(input=4.00, cached_input=0.20, output=20.00),
    "gemini-3.1-pro-preview": ModelPrice(input=2.00, cached_input=0.20, output=12.00),
}

# Modelo desconocido: se estima con la tarifa más cara de la tabla
DEFAULT_PRICE = max(MODEL_PRICES.values(), key=lambda price: (price.input, price.output))


def estimate_cost(model: str, usage: Usage) -> float:
    """Coste estimado en USD de una petición según los tokens que devolvió el proveedor."""
    price = MODEL_PRICES.get(model, DEFAULT_PRICE)
    cached = min(usage.cached_tokens, usage.prompt_tokens)
    fresh = usage.prompt_tokens - cached
    output = usage.completion_tokens + usage.thoughts_tokens
    return (fresh * price.input + cached * price.cached_input + output * price.output) / 1_000_000
