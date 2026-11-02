import os
from functools import lru_cache
from pathlib import Path
from typing import Optional

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


def get_project_root() -> Path:
    """Devuelve la ruta absoluta al directorio raíz del repositorio de Norberto."""
    return Path(__file__).resolve().parents[2]


def get_config_path(filename: str) -> Path:
    """Resuelve la ruta canónica de un archivo en config/ garantizando independencia del CWD."""
    env_dir = os.getenv("NORBERTO_CONFIG_DIR")
    if env_dir:
        cand = Path(env_dir) / filename
        if cand.exists():
            return cand

    repo_cand = get_project_root() / "config" / filename
    if repo_cand.exists():
        return repo_cand

    cwd_cand = Path.cwd() / "config" / filename
    if cwd_cand.exists():
        return cwd_cand

    return repo_cand


class Settings(BaseSettings):
    """Configuración del sistema Norberto cargada desde variables de entorno y archivo .env."""

    model_config = SettingsConfigDict(
        env_file=(str(get_project_root() / ".env"), ".env"),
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
    norberto_tone: str = Field(
        default="jarvis",
        description="Tono conversacional: 'jarvis', 'cercano', 'ejecutivo', 'mentor'",
    )

    # Obsidian & Vault
    vault_path: Path = Field(
        default_factory=lambda: Path.home() / "SegundoCerebro",
        description="Ruta absoluta al directorio del Vault de Obsidian",
    )
    obsidian_api_key: Optional[SecretStr] = Field(
        default=None,
        description="Clave de acceso al plugin Local REST API de Obsidian",
    )
    obsidian_host: str = Field(default="127.0.0.1")
    obsidian_port: int = Field(default=27124)
    obsidian_protocol: str = Field(default="http")

    # Persistencia & Memoria Conversacional
    database_path: Path = Field(
        default_factory=lambda: get_project_root() / "norberto.db",
        description="Ruta a la base de datos local SQLite",
    )
    memory_window_size: int = Field(
        default=50,
        description="Número de mensajes recientes recuperados para el contexto activo (50-100)",
    )
    log_level: str = Field(
        default="INFO",
        description="Nivel de logging (DEBUG, INFO, WARNING, ERROR)",
    )

    # Audio & Transcripción
    voice_transcriber: str = Field(
        default="whisper",
        description="Motor de transcripción: 'whisper' (local) o 'gemini' (API nube)",
    )
    whisper_model: str = Field(
        default="small",
        description="Modelo de Faster-Whisper ('tiny', 'base', 'small', 'medium')",
    )
    whisper_device: str = Field(
        default="auto",
        description="Dispositivo de cómputo para Whisper ('auto', 'cuda', 'cpu')",
    )
    whisper_compute_type: str = Field(
        default="int8",
        description="Tipo de cuantización ('int8', 'float16', 'float32')",
    )
    whisper_initial_prompt: Optional[str] = Field(
        default=None,
        description="Prompt de vocabulario y contexto inicial para Whisper",
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Devuelve la instancia singleton de la configuración."""
    return Settings()  # type: ignore[call-arg]
