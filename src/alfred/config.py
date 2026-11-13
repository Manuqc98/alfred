import os
from functools import lru_cache
from pathlib import Path
from typing import Optional

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


def get_project_root() -> Path:
    """Devuelve la ruta absoluta al directorio raíz del repositorio de Alfred."""
    return Path(__file__).resolve().parents[2]


def get_config_path(filename: str) -> Path:
    """Resuelve la ruta canónica de un archivo en config/ garantizando independencia del CWD."""
    env_dir = os.getenv("ALFRED_CONFIG_DIR")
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
    """Configuración del sistema Alfred cargada desde variables de entorno y archivo .env."""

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
        default="gemini-3.5-flash-lite",
        description="Modelo específico a utilizar",
    )
    gemini_api_key: Optional[SecretStr] = Field(
        default=None,
        description="Clave de API para el SDK de Google Gemini",
    )
    llm_fallback_model: Optional[str] = Field(
        default="gemini-3.1-flash-lite",
        description="Modelo de respaldo ante errores transitorios (429/503) del modelo principal",
    )
    llm_light_model: Optional[str] = Field(
        default=None,
        description="Modelo ligero opcional para tareas de fondo baratas (heartbeat)",
    )
    llm_temperature: float = Field(
        default=0.4,
        description="Temperatura de generación del LLM",
    )
    llm_thinking_level: Optional[str] = Field(
        default="medium",
        description="Nivel de razonamiento en conversación para modelos Gemini 3.x ('minimal', 'low', 'medium', 'high' o vacío)",
    )
    deep_think_enabled: bool = Field(
        default=True,
        description="Modo /pensar: Gemini 4 Argon vía el CLI de Antigravity (agy), con respaldo de la API",
    )
    agy_path: str = Field(
        default="",
        description="Ruta del binario agy (vacío = PATH o ~/.local/bin/agy)",
    )
    deep_think_model: str = Field(
        default="gemini-4-argon-high",
        description="Modelo de agy para /pensar (lista: `agy models`)",
    )
    deep_think_timeout_seconds: int = Field(
        default=300,
        ge=30,
        description="Tiempo máximo de una respuesta de agy antes de pasar a la API",
    )
    llm_monthly_budget_usd: float = Field(
        default=10.0,
        ge=0,
        description="Presupuesto mensual estimado del LLM en USD para los avisos (0 = sin avisos)",
    )
    alfred_tone: str = Field(
        default="jarvis",
        description="Tono conversacional: 'jarvis', 'cercano', 'ejecutivo', 'mentor'",
    )
    timezone: str = Field(
        default="Europe/Madrid",
        description="Zona horaria del usuario (prompt, recordatorios y planificador)",
    )

    # Orquestador
    max_tool_iterations: int = Field(
        default=10,
        description="Número máximo de iteraciones de herramientas por turno",
    )
    max_tool_output_chars: int = Field(
        default=12000,
        description="Longitud máxima de la salida de una herramienta enviada al LLM",
    )
    redaction_allowlist: str = Field(
        default="",
        description="Identificadores propios (DNI/NIE) separados por comas que no se enmascaran",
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
    alfred_vault_dir: str = Field(
        default="02_Areas/Alfred",
        description="Carpeta del vault con USER.md, MEMORY.md y HEARTBEAT.md",
    )
    capture_note_template: str = Field(
        default="00_Inbox/{date}.md",
        description="Nota destino de las capturas rápidas ({date} = AAAA-MM-DD)",
    )
    finance_extracts_dir: str = Field(
        default="99_Attachments/Finanzas/Extractos",
        description="Carpeta del vault con los extractos financieros (la de finance_sync y broker_sync)",
    )
    read_later_note: str = Field(
        default="03_Resources/Leer_despues.md",
        description="Nota donde se guardan los enlaces para leer después",
    )

    # Persistencia & Memoria Conversacional
    database_path: Path = Field(
        default_factory=lambda: get_project_root() / "alfred.db",
        description="Ruta a la base de datos local SQLite",
    )
    memory_window_size: int = Field(
        default=50,
        description="Número de mensajes recientes recuperados para el contexto activo (50-100)",
    )
    long_term_memory_max_chars: int = Field(
        default=2500,
        description="Tamaño máximo de USER.md y MEMORY.md (fuerza a consolidar)",
    )
    log_level: str = Field(
        default="INFO",
        description="Nivel de logging (DEBUG, INFO, WARNING, ERROR)",
    )

    # Motor proactivo
    heartbeat_enabled: bool = Field(default=True)
    heartbeat_interval_minutes: int = Field(default=120)
    heartbeat_start_hour: int = Field(default=9)
    heartbeat_end_hour: int = Field(default=22)
    quiet_hours_start: str = Field(
        default="23:00",
        description="Inicio del horario de silencio para avisos no solicitados (HH:MM)",
    )
    quiet_hours_end: str = Field(
        default="07:30",
        description="Fin del horario de silencio para avisos no solicitados (HH:MM)",
    )
    termo_watch_interval_minutes: int = Field(
        default=15,
        description="Minutos entre revisiones de alertas del termo (wiz-termo-pvpc); 0 = desactivado",
    )
    tradeando_watch_interval_minutes: int = Field(
        default=5,
        description="Minutos entre revisiones del bot de Tradeando en horario de sesión; 0 = desactivado",
    )
    due_dates_interval_minutes: int = Field(
        default=60,
        ge=0,
        description="Minutos entre revisiones de VENCIMIENTOS.md; 0 = desactivado",
    )
    pc_watch_interval_minutes: int = Field(
        default=15,
        ge=0,
        description="Minutos entre revisiones del estado del PC (config/pc_watch.yaml); 0 = desactivado",
    )
    weather_latitude: Optional[float] = Field(
        default=None,
        ge=-90,
        le=90,
        description="Latitud para la previsión del tiempo del briefing (sin definir = sin previsión)",
    )
    weather_longitude: Optional[float] = Field(
        default=None,
        ge=-180,
        le=180,
        description="Longitud para la previsión del tiempo del briefing",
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
