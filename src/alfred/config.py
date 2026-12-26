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
        default=0.1,
        description="Temperatura de generación del LLM (baja para llamadas a herramientas deterministas)",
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
    deep_think_fallback_model: str = Field(
        default="gemini-3.8-flash",
        description="Modelo capaz de la API cuando agy falla en /pensar (nunca Flash-Lite)",
    )
    deep_think_fallback_models: str = Field(
        default="gemini-4-argon,gemini-3.1-pro-preview",
        description="Cadena de respaldo adicional de la API para /pensar, separada por comas",
    )
    # Planificador semanal de gimnasio (ADR-022): un modelo capaz por la API diseña la semana
    gym_planner_enabled: bool = Field(
        default=True,
        description="Planificador de rutinas de Hevy (viernes y /rutinas)",
    )
    gym_planner_model: str = Field(
        default="gemini-4-argon",
        description="Modelo de la API que diseña la semana de gimnasio",
    )
    gym_planner_fallback_models: str = Field(
        default="gemini-3.1-pro-preview,gemini-3.8-flash",
        description="Respaldo del planificador, separado por comas (nunca un Flash-Lite)",
    )
    gym_plan_dir: str = Field(
        default="",
        description="Carpeta del vault donde se añade la nota semanal del plan (vacío = sin nota)",
    )
    gym_planner_notes: str = Field(
        default="",
        description="Notas del vault, separadas por comas, que lee el planificador",
    )
    gym_event_location: str = Field(
        default="",
        description="Ubicación de los eventos de gimnasio en Google Calendar",
    )
    gym_match_keywords: str = Field(
        default="partido",
        description="Palabras, separadas por comas, del título de un evento de partido",
    )
    gym_event_margin_minutes: int = Field(
        default=45,
        ge=0,
        description="Margen entre el gimnasio y otros eventos (desplazamiento y ducha)",
    )
    hevy_max_routines: int = Field(
        default=4,
        ge=1,
        description="Rutinas que admite la cuenta de Hevy (4 en el plan gratuito)",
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
        description="Carpeta del vault donde se guardan los extractos que llegan con #extracto",
    )
    read_later_note: str = Field(
        default="03_Resources/Leer_despues.md",
        description="Nota donde se guardan los enlaces para leer después",
    )
    # Receta «documento → vault» (#resumen, ADR-031)
    document_attachments_dir: str = Field(
        default="99_Attachments/Documentos",
        description=(
            "Carpeta del vault (dentro de 99_Attachments) donde se guardan los PDF y Word que "
            "llegan con #resumen; las notas van al inbox"
        ),
    )
    archive_index_note: str = Field(
        default="",
        description=(
            "Nota del vault (.md) donde se añade una línea por cada documento subido con "
            "#archivar; vacía = desactivado"
        ),
    )
    drive_outbox_dir: str = Field(
        default="~/.cache/alfred/drive_outbox",
        description=(
            "Carpeta privada con una copia de 24 h de los adjuntos de Telegram, para poder "
            "subirlos a Google Drive si se pide (ADR-034)"
        ),
    )
    document_summary_max_chars: int = Field(
        default=60000,
        ge=2000,
        le=400000,
        description="Caracteres del documento convertido que se envían al LLM para resumirlo",
    )
    # Contexto automático del Segundo Cerebro (ADR-033)
    vault_map_max_chars: int = Field(
        default=2500,
        ge=0,
        le=12000,
        description="Caracteres máximos del mapa compacto del vault en el system prompt (0 = desactivado)",
    )
    vault_map_ttl_seconds: int = Field(
        default=600,
        ge=0,
        le=86400,
        description="TTL en segundos de la caché del mapa del vault (mantiene estable el caché de prompt)",
    )
    vault_prefetch_enabled: bool = Field(
        default=True,
        description="Prefetch automático ligero de pistas del vault antes de invocar al LLM",
    )
    vault_prefetch_max_results: int = Field(
        default=3,
        ge=0,
        le=8,
        description="Número máximo de notas sugeridas automáticamente en cada turno",
    )
    vault_prefetch_max_chars: int = Field(
        default=1200,
        ge=200,
        le=4000,
        description="Límite de caracteres del bloque de pistas del vault por turno",
    )
    vault_prefetch_timeout_seconds: float = Field(
        default=1.5,
        ge=0.1,
        le=10.0,
        description="Tiempo máximo de espera del prefetch automático del vault antes de continuar sin él",
    )
    vault_semantic_enabled: bool = Field(
        default=True,
        description="Activa embeddings semánticos en el índice híbrido del vault (si no, usa solo FTS5 local)",
    )
    vault_embedding_model: str = Field(
        default="gemini-embedding-001",
        description="Modelo de embeddings de Gemini para la búsqueda semántica del vault",
    )
    vault_embedding_dimensions: int = Field(
        default=768,
        ge=128,
        le=3072,
        description="Dimensionalidad de los vectores de embeddings guardados en SQLite",
    )
    vault_semantic_min_score: float = Field(
        default=0.55,
        ge=0.0,
        le=1.0,
        description="Similitud coseno mínima para incluir un resultado puramente semántico",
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
    wiz_termo_api_url: str = Field(
        default="",
        description="URL base de la API local del termo (wiz-termo-pvpc)",
    )
    termo_skip_shower_keywords: str = Field(
        default="",
        description=(
            "Palabras, separadas por comas, del título de un evento con hora tras el que el usuario "
            "se ducha fuera: ese día el termo solo calienta para la primera ducha. "
            "Vacío = desactivado (ADR-020)"
        ),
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
    # GitHub (ADR-036): CI fallido y pull requests nuevos, sin LLM y en solo lectura
    github_token: Optional[SecretStr] = Field(
        default=None,
        description="Token de GitHub de solo lectura; sin token el vigilante no se activa",
    )
    github_watch_interval_minutes: int = Field(
        default=30,
        ge=0,
        description="Minutos entre revisiones de GitHub; 0 = desactivado",
    )
    github_watch_repos: str = Field(
        default="",
        description="Repos «usuario/repo» separados por comas; vacío = los propios con actividad",
    )
    github_stale_pr_days: int = Field(
        default=7,
        ge=0,
        le=365,
        description="Días sin cambios tras los que se avisa (una vez) de un PR abierto; 0 = desactivado",
    )
    # Bot de medias de 200 semanas (stocks200WMA, ADR-037): lectura en solo lectura de su SQLite
    stocks200wma_db_path: str = Field(
        default="",
        description="Ruta absoluta a la SQLite del bot stocks200WMA; vacía = desactivado",
    )
    stocks200wma_watch_interval_minutes: int = Field(
        default=30,
        ge=0,
        description="Minutos entre revisiones de señales nuevas del bot de 200 WMA; 0 = sin espejo",
    )
    # Latido externo (ADR-036): un servicio avisa si Alfred o el portátil dejan de responder
    deadman_ping_url: Optional[SecretStr] = Field(
        default=None,
        description="URL https de latido (Healthchecks.io o compatible); vacía = desactivado",
    )
    deadman_ping_interval_minutes: int = Field(
        default=5,
        ge=0,
        description="Minutos entre latidos; 0 = desactivado",
    )
    # Folio (libro mayor financiero local, ADR-028): MCP por HTTP y vigilante de consentimientos
    folio_token_path: str = Field(
        default="~/.config/folio/token",
        description="Fichero local con el token Bearer del MCP de Folio (sin él no se conecta)",
    )
    folio_consent_lead_days: int = Field(
        default=7,
        ge=0,
        le=90,
        description=(
            "Días de antelación del recordatorio de renovación de consentimientos bancarios de "
            "Folio; 0 = vigilante desactivado"
        ),
    )
    # Recordatorio mensual de los extractos de ING que no ofrece PSD2 (ADR-029)
    folio_ing_monthly_reminder_enabled: bool = Field(
        default=True,
        description=(
            "Recordatorio mensual (primer domingo) para cargar en Folio los extractos de ING "
            "fuera de PSD2: Cuenta Naranja, Plan de Pensiones y Préstamo Personal"
        ),
    )
    folio_ing_monthly_reminder_hour: int = Field(
        default=18,
        ge=12,
        le=22,
        description="Hora de la tarde (domingo) para el recordatorio mensual de extractos ING no-PSD2",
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

    # Cuotas de la SM1 (voleibol): aviso cuando las casas publican los partidos (ADR-021)
    oddspapi_api_key: Optional[SecretStr] = Field(
        default=None,
        description="Clave del plan gratuito de OddsPapi; sin clave el vigilante no se activa",
    )
    sm1_odds_bookmakers: str = Field(
        default="winamax.es,1xbet",
        description="Casas que se vigilan, separadas por comas (nombres de OddsPapi)",
    )
    sm1_odds_links: str = Field(
        default="",
        description="Enlace del aviso por casa, «casa=https://…» separados por comas",
    )
    sm1_odds_start_hours: int = Field(
        default=18,
        ge=1,
        le=72,
        description="Horas antes del primer partido de la jornada en que empieza a revisar",
    )
    sm1_odds_fast_hours: int = Field(
        default=6,
        ge=0,
        le=72,
        description="Horas antes del primer partido en que pasa a revisar con más frecuencia",
    )
    sm1_odds_slow_minutes: int = Field(
        default=60,
        ge=5,
        description="Minutos entre revisiones al principio de la ventana",
    )
    sm1_odds_fast_minutes: int = Field(
        default=15,
        ge=5,
        description="Minutos entre revisiones en las últimas horas antes del primer partido",
    )
    sm1_rfevb_group_id: int = Field(
        default=206,
        description="Grupo de la SM1 en el API de la RFEVB (cambia cada temporada)",
    )
    sm1_oddspapi_tournament_id: int = Field(
        default=1480,
        description="Torneo de la Superliga Masculina española en OddsPapi",
    )
    # Pase del sábado (ADR-032): instantáneas de cuotas y apuestas calculadas por el bot del usuario
    sm1_prematch_dir: str = Field(
        default="",
        description=(
            "Carpeta donde se guarda una instantánea JSON de las cuotas cada vez que una casa "
            "publica la jornada; vacío = no se guardan"
        ),
    )
    sm1_bot_dir: str = Field(
        default="",
        description=(
            "Repositorio del bot de apuestas de la SM1 (con su .venv): tras guardar una "
            "instantánea se ejecuta su `main.py --pase-sabado`; vacío = no se ejecuta"
        ),
    )

    # Cierre de la jornada de la SM1 (ADR-038): el lunes, resultado de las apuestas del bot
    sm1_close_enabled: bool = Field(
        default=False,
        description="Ejecuta el lunes `main.py --cierre-jornada` del bot de apuestas y envía el resumen",
    )
    sm1_close_hour: int = Field(
        default=9,
        ge=7,
        le=22,
        description="Hora del lunes a la que se ejecuta el cierre de la jornada de la SM1",
    )

    # Watchlist de Letterboxd en plataformas de streaming (TMDB, ADR-040)
    tmdb_api_token: Optional[SecretStr] = Field(
        default=None,
        description="Token de lectura de la API de TMDB (v4, Bearer); sin él no se consulta",
    )
    streaming_region: str = Field(
        default="ES",
        description="País (ISO 3166-1, dos letras) de las plataformas de streaming",
    )
    streaming_platforms: str = Field(
        default="",
        description=(
            "Plataformas que interesan, separadas por comas (netflix, prime, disney, hbo, appletv, "
            "skyshowtime, mubi, movistar, filmin); vacío = todas"
        ),
    )
    letterboxd_db_path: str = Field(
        default="99_Attachments/Cine/letterboxd.sqlite",
        description="SQLite de Letterboxd sincronizada por segundo-cerebro, relativa al vault",
    )

    # Datos del reloj (app «Alfred Salud» → receptor HTTPS en la red local, ADR-019)
    health_receiver_port: int = Field(
        default=0,
        ge=0,
        le=65535,
        description="Puerto del receptor HTTPS de datos de salud; 0 = desactivado",
    )
    health_receiver_host: str = Field(
        default="0.0.0.0",
        description="Dirección en la que escucha el receptor de salud",
    )
    health_allowed_networks: str = Field(
        default="",
        description=(
            "Redes (CIDR, separadas por comas) desde las que el receptor de salud acepta envíos, "
            "además del propio equipo; vacío = cualquier red privada"
        ),
    )
    health_webhook_token: Optional[SecretStr] = Field(
        default=None,
        description="Token que envía la app Alfred Salud (Authorization: Bearer), 32+ caracteres",
    )
    health_tls_dir: Optional[Path] = Field(
        default=None,
        description="Carpeta con cert.pem y key.pem del receptor de salud",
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
    whisper_idle_unload_seconds: int = Field(
        default=300,
        ge=0,
        description=(
            "Segundos de inactividad tras una transcripción para descargar Whisper de RAM "
            "(0 = desactivado)"
        ),
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Devuelve la instancia singleton de la configuración."""
    return Settings()  # type: ignore[call-arg]
