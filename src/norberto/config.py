"""Módulo de configuración centralizada de Norberto basado en Pydantic Settings."""

from functools import lru_cache
from pathlib import Path
from typing import Optional
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Configuración del sistema Norberto cargada desde variables de entorno y archivo .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Telegram Gateway
    telegram_bot_token: SecretStr = Field(
        ...,
        description="Token de autenticación del bot de Telegram emitido por @BotFather",
    )
    telegram_allowed_user_id: int = Field(
        ...,
        description="ID numérico único del usuario autorizado (Zero-Trust Whitelist)",
    )

    # LLM Settings
    llm_provider: str = Field(
        default="gemini",
        description="Proveedor LLM activo ('gemini', 'claude', etc.)",
    )
    llm_model: str = Field(
        default="gemini-2.5-flash",
        description="Modelo específico a utilizar",
    )
    gemini_api_key: Optional[SecretStr] = Field(
        default=None,
        description="Clave de API para el SDK de Google Gemini",
    )

    # Obsidian & Vault
    vault_path: Path = Field(
        default=Path("~/SegundoCerebro"),
        description="Ruta absoluta al directorio del Vault de Obsidian",
    )
    obsidian_api_key: Optional[SecretStr] = Field(
        default=None,
        description="Clave de acceso al plugin Local REST API de Obsidian",
    )
    obsidian_host: str = Field(default="127.0.0.1")
    obsidian_port: int = Field(default=27124)
    obsidian_protocol: str = Field(default="http")

    # Persistencia & Logging
    database_path: Path = Field(
        default=Path("norberto.db"),
        description="Ruta a la base de datos local SQLite",
    )
    log_level: str = Field(
        default="INFO",
        description="Nivel de logging (DEBUG, INFO, WARNING, ERROR)",
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Devuelve la instancia singleton de la configuración."""
    return Settings()
