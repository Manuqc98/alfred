# 🤖 Instrucciones para Agentes de IA en Alfred

Bienvenido al repositorio de **Alfred** 🎩🤖 — Asistente Personal Autónomo y Proactivo integrado con Telegram, Obsidian, Hevy y servidores MCP sobre Linux (inspirado en Alfred Pennyworth, mayordomo de Batman).

---

## 1. Stack Técnico y Herramientas Canónicas

- **Runtime**: Python 3.12+ en Linux (x86_64).
- **Gestor de Paquetes Exclusivo**: `uv` (¡**Prohibido** usar `pip`, `poetry` o `conda` directamente!).
  - Instalación / Sincronización: `uv sync --all-groups`
  - Ejecutar CLI: `uv run alfred`
- **Comandos de Verificación Canónicos** (ejecutar antes de cualquier commit):
  - **Tests**: `uv run pytest -v`
  - **Linter**: `uv run ruff check`
  - **Formateador**: `uv run ruff format --check` (corregir con `uv run ruff format`)
  - **Tipado estático**: `uv run mypy src/`
- **Componentes Clave**:
  - `python-telegram-bot` v21+ (Long Polling, async).
  - `google-genai` SDK v2+ con modelo `gemini-2.5-flash` para razonamiento y Tool Calling.
  - `mcp` SDK v2.3+ (cliente stdio contra `segundo-cerebro`).
  - `faster-whisper` (transcripción local CPU/CUDA) fijado con `av==14.2.0`.
  - `aiosqlite` para persistencia en base de datos SQLite local (`alfred.db`).

---

## 2. Contexto Obligatorio y Consulta Progresiva

Antes de inspeccionar ficheros al azar o proponer refactorizaciones, **consulta siempre el índice de documentación**:
- **Catálogo Director**: [`docs/index.md`](docs/index.md)
- Lee únicamente los documentos relevantes según la tarea asignada.

---

## 3. Mapa Rápido de Contexto

- [`docs/index.md`](docs/index.md): Índice maestro con lectura progresiva.
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md): Arquitectura de capas, orquestador, gateway y ciclo de vida.
- [`docs/SECURITY.md`](docs/SECURITY.md): Modelo Zero-Trust, Permission Gate (AUTO, CONFIRM, CONFIRM_DESTRUCTIVE, DENY), frontera de confianza de Gemini y anonimización de datos sensibles (*data redaction*).
- [`docs/OPERATIONS.md`](docs/OPERATIONS.md): Operación como servicio systemd de usuario, logs con journald, comandos `/sleep`, `/wake`, `/shutdown` y scripts auxiliares.
- [`docs/DECISIONS.md`](docs/DECISIONS.md): Registro de decisiones de arquitectura (ADRs: Gemini 2.5 Flash, av pin, Whisper en CPU, HTML nativo de Telegram, fail-closed).
- [`docs/LIMITATIONS.md`](docs/LIMITATIONS.md): "A lo que no se llega", gotchas, dependencias externas y restricciones conocidas.
- [`docs/ROADMAP.md`](docs/ROADMAP.md): Estado de fases del proyecto.
- [`docs/PROACTIVITY_ENGINE.md`](docs/PROACTIVITY_ENGINE.md): Recordatorios, tareas programadas, heartbeat y vigilante de Hevy.
- [`docs/INTEGRATIONS.md`](docs/INTEGRATIONS.md): Catálogo de las 54 herramientas MCP integradas.
- [`docs/TELEGRAM_SPEC.md`](docs/TELEGRAM_SPEC.md): Especificación de comandos y callbacks de Telegram.

---

## 4. Convenciones Críticas y Reglas de Desarrollo

1. **Seguridad Zero-Trust estricta**:
   - Jamás relajar `auth_guard` (`group=-100`). Todo update que no proceda de `telegram_allowed_user_id` se descarta silenciosamente.
   - Si una herramienta no está listada en `config/permissions.yaml`, el Permission Gate aplica `CONFIRM` por defecto. Las herramientas internas (`src/alfred/tools/`) también deben listarse ahí.
   - Las tareas de fondo (`run_background_task`) solo usan herramientas `AUTO` y nunca `schedule_*`/`memory_*`.
   - Las escrituras sin confirmación al vault pasan por `VaultWriter` (append-only, limitado al inbox y notas de captura). Si el archivo no existe o falla, aplica `DENY` a todo (**fail-closed**).
   - Las herramientas con nivel `DENY` están estrictamente bloqueadas en el orquestador y en `MCPManager.call_tool`.
2. **Privacidad de Datos**:
   - Todo resultado de herramienta que viaje hacia Gemini pasa obligatoriamente por `redact_sensitive_data()` para enmascarar IBANs, números de cuenta y tarjetas.
   - No registrar información personal identificable (PII) en los logs (como el texto completo de audios transcritos).
3. **Formateo para Telegram**:
   - Toda respuesta enviada al usuario usa `markdown_to_telegram_html()` y `send_safe_reply()`. Telegram no soporta Markdown estándar en entity parsing moderno; convertimos a HTML nativo (`<b>`, `<i>`, `<code>`, `<pre>`).
   - El corte de mensajes largos (`split_long_message`) se ejecuta **antes** de convertir a HTML para evitar etiquetas huérfanas.
4. **Persistencia e Invariantes de Tool Calling**:
   - Cada llamada emitida por el LLM (`ToolCall`) **debe** tener su correspondiente `ToolResult` en el mensaje de respuesta subsiguiente guardado en SQLite. Si se cancela una acción interactiva, se guardan resultados de error para las llamadas omitidas, asegurando que el LLM nunca reciba mensajes de herramienta incompletos.
5. **No tocar configuración local privada**:
   - `~/.gemini/config/` es un directorio local del usuario que no forma parte del git de este repo. Solo modificarlo con consentimiento explícito.

---

## 5. Mantenimiento de la Documentación Viva

Cualquier cambio que modifique la arquitectura, añada comandos o herramientas, o altere políticas de seguridad debe reflejarse inmediatamente en `docs/` y sincronizarse en `docs/index.md`.
