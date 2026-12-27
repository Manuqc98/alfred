# 🤖 Instrucciones para Agentes de IA en Alfred (`AGENTS.md`)

> **Fuente canónica única.** Este fichero sigue el estándar abierto [agents.md](https://agents.md/) y es el punto de entrada para **cualquier LLM y cualquier entorno** (Antigravity, Claude Code, OpenCode, Cursor, Codex o API).
> `CLAUDE.md` es un enlace simbólico a este fichero: **nunca mantengas dos copias separadas**.

**Alfred** 🎩 es el asistente personal de un único usuario. Es un bot de Telegram que razona con Gemini y actúa mediante herramientas MCP (vault de Obsidian, Google Calendar/Tasks/Gmail, Hevy, finanzas, web) y herramientas internas (recordatorios, memoria, captura). Corre como servicio `systemd --user` en el portátil Linux del usuario.

Léelo entero antes de actuar y después abre solo los documentos de [`docs/index.md`](docs/index.md) que pida tu tarea.

> **Gotchas críticos (fallos reales del historial — léelo primero):**
> - **Ruta del repo:** trabaja siempre en `reposPersonales/alfred` (nunca uses el nombre antiguo del proyecto ni lo menciones en código/docs).
> - **Sin CLI `sqlite3` ni secretos en consola:** inspecciona SQLite con `uv run python -c "import sqlite3; ..."` y jamás imprimas `.env` ni `.get_secret_value()`.
> - **Tipado `mypy`:** `MCPManager.call_json()`, `db.get_json()` y `context.bot_data` requieren *narrowing* (`isinstance(x, dict)`) antes de `.get()`; usa `rows = list(await cur.fetchall())` con `aiosqlite`.
> - **Tests sin `from tests.*`:** `tests/` no es paquete importable; define fakes autocontenidos y nunca leas `.env` real.
> - **Verificación rápida tras editar:** `python3 tools/verify.py --no-tests` (<1 s) y `python3 evals/check_invariants.py` (invariantes de imports, permisos y naming).

---

## 0. Equipo de subagentes, flujo multi-modelo y T3 Code (`t3.json`)

Este repositorio integra el kit modular de agentes (`agents/`, `skills/`, `specs/`, `tools/`, `.agents/`) y [`t3.json`](t3.json) para trabajar en **worktrees aislados** en T3 Code con distintos roles y modelos sin acoplar las instrucciones a un único proveedor.

### Equipo base (`agents/`) y política de modelos (`docs/LLM.md`)

| Agente | Rol | Nivel (`docs/LLM.md`) | ¿Escribe código de producción? |
|---|---|---|---|
| [`orchestrator`](agents/orchestrator.md) | **Coordinador**: clasifica, elige circuito, delega con contrato, controla las 3 vueltas y reporta desviación | `media` | No |
| [`architect`](agents/architect.md) | **Arquitecto**: traduce requisitos ambiguos, hace [replanteo](docs/glosario.md#replanteo), compara opciones y escribe [ADRs](docs/glosario.md#adr) | `complicada` | No |
| [`implementer`](agents/implementer.md) | **Implementador**: escribe código y migraciones respetando el proyecto y con [plan de reversión](docs/glosario.md#plan-de-reversion) | `media` | Sí |
| [`qa`](agents/qa.md) | **Verificador independiente**: comprueba criterios de aceptación con evidencia real, añade tests y emite dictamen | `media` | Solo tests |
| [`security-reviewer`](agents/security-reviewer.md) | **Revisor de seguridad**: revisa el diff en paralelo con `qa` cuando lo exige la [puerta de riesgo](docs/glosario.md#puerta-de-riesgo), con un proveedor distinto al de `implementer` | `complicada` | No |

- **Resolución de modelos ([`docs/LLM.md`](docs/LLM.md))**: `manual > agentes: en docs/LLM.md > nivel-modelo del agente > complejidad de la tarea > default`. `security-reviewer` siempre se resuelve a un proveedor distinto del de `implementer`.

### 2. Lo primero: clasifica la petición

- Carga [`skills/agent-routing/SKILL.md`](skills/agent-routing/SKILL.md) al recibir trabajo nuevo para cruzar `Tipo × Severidad` (`bloqueante` | `atencion` | `observacion`) y elegir el circuito más ligero (`quirurgico` | `conciso` | `completo`).
- **Contrato de traspaso (*handoff*)**: todo relevo entre agentes incluye `id`, `de`, `a`, `tipo`, `severidad`, `circuito`, `estado` (`BACKLOG` → `TODO` → `WIP` → `REVIEW` → `DONE`, más `INWAIT`/`CANCELLED`), `objetivo`, `entrada` (punteros `ruta:línea`, nunca bloques copiados), `aceptacion`, `supuestos` y `devuelve-si`. Un traspaso sin contrato se rechaza.

### 3. Reglas de oro (innegociables para cualquier LLM)

1. **Español siempre** para razonar, responder y documentar (solo identificadores literales en inglés y Conventional Commits según §11).
2. **Clasifica antes de actuar**: toda tarea nueva arranca con su bloque de clasificación (`Tipo × Severidad → circuito`).
3. **Portabilidad Multi-LLM**: usa niveles (`sencilla` | `media` | `complicada`) de [`docs/LLM.md`](docs/LLM.md) sin acoplar agentes ni *skills* a un modelo concreto.
4. **Handoff con contrato**: rechaza cualquier traspaso sin `aceptacion` y `devuelve-si`; nunca rellenes huecos inventando.
5. **Replanteo antes de tocar código**: contrasta el plan con los ficheros reales y las versiones del entorno; si la realidad lo contradice, para y avisa.
6. **Nadie valida su propio trabajo**: quien implementa no aprueba QA, y la [puerta de riesgo](docs/glosario.md#puerta-de-riesgo) (`python3 tools/risk-gate.py` + [`.agents/rutas-sensibles.txt`](.agents/rutas-sensibles.txt)) decide si entra `security-reviewer`.
7. **Límite de 3 iteraciones**: tras 3 vueltas sin resolver un mismo fallo, para y escala a la persona con evidencia y opciones.
8. **Simplicidad y patrones**: consulta [`skills/ponytail/SKILL.md`](skills/ponytail/SKILL.md) (escalera de simplicidad / YAGNI) y [`docs/patrones/diseno.md`](docs/patrones/diseno.md) ([`skills/design-patterns/SKILL.md`](skills/design-patterns/SKILL.md)) antes de introducir abstracciones.
9. **Fechas absolutas** (`2026-11-28`, nunca «hoy»/«ayer») y **fuente viva antes que memoria**.
- **T3 Code y worktrees ([`t3.json`](t3.json))**: los hilos nuevos arrancan por defecto en `worktree` y copian `.env` y `config/pc_watch.yaml` con `umask 077`. `.agents/memory.sqlite3` solo existe en el checkout principal y solo lo usa `orchestrator` (`python3 tools/project-memory.py --repo <ruta>`); el resto de roles recibe su contrato en el mensaje.

---

## 1. Comandos

| Para qué | Comando |
|---|---|
| Instalar / sincronizar dependencias | `uv sync --all-groups` |
| Ejecutar en primer plano (para depurar; para el servicio antes) | `uv run alfred` |
| Tests | `uv run pytest -v` |
| Linter | `uv run ruff check` |
| Formato | `uv run ruff format --check` (corregir: `uv run ruff format`) |
| Tipos | `uv run mypy src/` |
| Validar kit de agentes (enlaces, portabilidad, diversidad) | `python3 tools/check-repo.py` |
| Calcular puerta de riesgo del diff actual | `python3 tools/risk-gate.py --base develop` |
| **Verificación completa en paralelo (recomendada)** | `python3 tools/verify.py` (solo estáticos: `--no-tests`; tests concretos: `python3 tools/verify.py tests/test_foo.py`) |
| Verificación completa secuencial (equivalente con `uv`) | `uv run ruff check && uv run ruff format --check && uv run mypy src/ && uv run pytest -q && python3 tools/check-repo.py` |
| Aplicar cambios al bot en marcha | `systemctl --user restart alfred` |
| Logs en vivo | `journalctl --user -u alfred -f` |
| Probar agy como lo usa Alfred | `cd "$(mktemp -d)" && agy -p "hola" --output-format json --sandbox --disable-slash-commands` |
| Logs sin ruido | `journalctl --user -u alfred --since "1 hour ago" --no-pager \| grep -E "\[(INFO\|WARNING\|ERROR)\]" \| grep -v httpx` |
| Compilar la app Android (tests y APK firmado, `OPERATIONS.md` §5.N) | `cd android && umask 077 && ./gradlew test assembleRelease` |

- **Solo `uv`**: prohibido `pip`, `poetry` o `conda`. Las dependencias se añaden con `uv add <paquete>` (o `uv add --group dev <paquete>`), y se commitea `uv.lock`.
- El servicio usa `.venv/bin/alfred`, así que cualquier cambio de código exige `systemctl --user restart alfred` para entrar en vigor.
- No arranques `uv run alfred` con el servicio activo: dos procesos haciendo long polling con el mismo token provocan conflictos (`409 Conflict`).

---

## 2. Stack

- **Python 3.12**, asíncrono de principio a fin (`asyncio`).
- **python-telegram-bot 22** con long polling (sin webhooks). El único puerto que abre Alfred es el del receptor de salud (ver §6). Las actualizaciones se procesan una a una.
- **google-genai** con `gemini-3.5-flash-lite` como modelo principal y una cadena de modelos de respaldo (ver §7).
- **mcp ≥ 2.3**: cliente stdio contra cinco servidores (`segundo-cerebro`, `mcp-obsidian`, `markitdown`, `wiz-termo-pvpc`, `tradeando`) y Streamable HTTP (`httpx2`) contra `folio` en `127.0.0.1:8791` con token Bearer leído de `FOLIO_TOKEN_PATH` (ADR-028).
- **APScheduler 3.x** (`AsyncIOScheduler`) para recordatorios, briefings, heartbeat y las tareas semanales (Hevy, IBKR).
- **aiohttp** solo para el receptor HTTPS de datos del reloj (ADR-019).
- **aiosqlite** sobre `alfred.db`, con FTS5 para buscar en conversaciones.
- **faster-whisper** para la voz en local, con `av==14.2.0` fijado (ver ADR-002).
- **pydantic-settings**: toda la configuración entra por `.env` y se lee en `src/alfred/config.py`.

---

## 3. Mapa del repositorio

```
src/alfred/
├── main.py              # Arranque: settings, PermissionGate, MCPManager, LLM, herramientas internas, bot
├── config.py            # Settings (pydantic-settings). Toda variable nueva va aquí y en .env.example
├── agent/
│   ├── loop.py          # AgentOrchestrator: bucle tool-use, tareas de fondo, consolidación de memoria
│   ├── prompt.py        # build_system_prompt (+ USER.md/MEMORY.md), current_time_note y CONSOLIDATION_PROMPT
│   ├── budget.py        # BudgetMonitor: coste estimado por petición, avisos de presupuesto e informe /consumo
│   └── deep_think.py    # DeepThinker (/pensar): dossier con lecturas, Argon vía agy y respaldo por API
├── gateway/
│   ├── bot.py           # Construye la Application, registra handlers y DEFAULT_COMMANDS, post_init
│   ├── auth.py          # auth_guard (group=-100): whitelist de usuario y filtro de antigüedad
│   ├── handlers.py      # Fachada que reexporta turn, commands, media y callbacks
│   ├── turn.py          # Turno conversacional (_run_agent_turn), citas, progreso y entrega/aprobación
│   ├── commands.py      # Comandos de barra (/start, /status, /briefing, /pensar, /termo, /clear…)
│   ├── quick.py         # Comandos sin LLM ni historial: /patrimonio, /gastos, /vencimientos, /mercados y /salud
│   ├── media.py         # Texto libre, +captura, enlaces, voz, fotos, documentos y #extracto
│   ├── archive.py       # #archivar: propuesta con botones (carpeta, anual), subida confirmada a Drive, vencimiento e índice; adjuntos de Gmail (`gmatt:`, ADR-035/041)
│   ├── callbacks.py     # Botones inline (Permission Gate, termo, recordatorios, memoria) y error_handler
│   ├── termo.py         # Control directo del termo (/termo) sin LLM y teclados inline (ADR-025)
│   └── formatting.py    # split_long_message → markdown_to_telegram_html → send_safe_reply
├── llm/
│   ├── types.py         # Tipos neutros: Message, Attachment, ToolSpec, ToolCall, ToolResult, LLMResponse
│   ├── base.py          # Interfaz LLMProvider
│   ├── gemini.py        # GeminiProvider: conversión de tipos, cadena de respaldo y caché de cuota agotada
│   ├── errors.py        # Cuota diaria (PerDay), saldo agotado (402), hora de reinicio y mensajes legibles
│   ├── pricing.py       # Precios por modelo (USD por millón de tokens) y estimate_cost
│   ├── antigravity.py   # AntigravityClient: `agy -p` aislado (carpeta vacía, --sandbox, sin permisos)
│   └── factory.py       # get_llm_provider / get_light_llm_provider
├── mcp/client.py        # MCPManager: conexión stdio o HTTP, call_json/has_tool, connect_server y reconnect_server en caliente (ADR-042), fallbacks de Obsidian
├── tools/               # Herramientas internas (no MCP) expuestas al LLM
│   ├── registry.py      # LocalTool + LocalToolRegistry
│   ├── schedule.py      # schedule_create / schedule_list / schedule_cancel
│   ├── memory.py        # memory_add / memory_replace / memory_remove + conversation_search
│   ├── capture.py       # vault_append
│   ├── health.py        # health_summary: datos del reloj ya resumidos, para recomendaciones
│   ├── gym.py           # gym_plan_week: lanza el planificador de gimnasio en segundo plano
│   ├── markets.py       # stocks200wma_status: bot de 200 WMA en solo lectura (ADR-037)
│   ├── streaming.py     # watchlist_streaming: watchlist de Letterboxd en plataformas, con TMDB (ADR-040)
│   └── vault.py         # vault_semantic_search: búsqueda híbrida (FTS5 + embeddings) en el vault (ADR-033)
├── memory/
│   ├── db.py            # Esquema SQLite: messages (+ messages_fts), vault_files/chunks (+ vault_chunks_fts), kv_state; get/get_json/set_state, search_messages
│   ├── schedules.py     # Tabla scheduled_jobs
│   ├── usage.py         # Tabla llm_usage: tokens y coste por petición (sin contenido)
│   └── longterm.py      # USER.md, MEMORY.md, HEARTBEAT.md y VENCIMIENTOS.md del vault
├── proactivity/
│   ├── engine.py        # ProactivityEngine: SYSTEM_JOBS, recordatorios, ejecutor único de vigilantes y entrega segura
│   ├── watch.py         # Contrato común de vigilantes (Watcher, WatchOutcome, WatchAlert, WatchContext) y helpers de estado
│   ├── watchers.py      # Lógica pura (`evaluate_*`) y adaptadores de los trece vigilantes registrados en el motor
│   ├── briefing_data.py # Bloques factuales del briefing y revisión semanal (Open-Meteo, agenda, tareas, Tradeando, JSON)
│   ├── heartbeat.py     # Deduplicación determinista por ID de correo y evaluación pura del heartbeat (ADR-024)
│   ├── termo_showers.py # Duchas del termo que sobran tras un entreno del calendario (ADR-020)
│   ├── due_dates.py     # VENCIMIENTOS.md: formato de línea y umbral de aviso de cada fecha
│   ├── hevy_week.py     # Revisión del viernes: carpetas «Semana …», SQL, sesiones/récords en código y resumen del plan
│   ├── sm1_odds.py      # Cuotas de la SM1: calendario de la RFEVB, cuotas de OddsPapi, aviso e instantáneas (ADR-021/032)
│   ├── github_watch.py  # GitHub: CI fallido (con job y paso), CI recuperado, pull requests nuevos y parados, sin LLM (ADR-036)
│   ├── sm1_pass.py      # Pase del sábado: `run_bot` común, valida su JSON v1 y lo formatea (ADR-032)
│   ├── sm1_close.py     # Cierre de jornada de los lunes: `--cierre-jornada`, contrato v1, huella y formato (ADR-038)
│   └── prompts.py       # Prompts autocontenidos de las tareas proactivas
├── security/
│   ├── permissions.py   # PermissionGate (lee config/permissions.yaml, fail-closed)
│   ├── approval.py      # ActionRegistry (10 min) y MemoryUndoRegistry (30 min, un solo uso)
│   ├── actions.py       # Descripciones de confirmación, respuestas directas y filtro de memoria (ADR-023/025)
│   └── redaction.py     # redact_sensitive_data (IBAN, tarjetas, CCC, DNI/NIE)
├── vault/capture.py     # VaultWriter (append-only, .md) y ExtractStore (extractos #extracto)
├── vault/documents.py   # Receta «documento → vault» (#resumen, ADR-031): DocumentLibrary, rutas y validación
├── vault/drive_outbox.py # DriveOutbox: copia de 24 h de los adjuntos para `drive_upload` (ADR-034)
├── vault/archive.py     # Receta «documento → Drive» (#archivar, ADR-035): validación, nombre, carpeta y propuestas pendientes
├── vault/context.py     # VaultMapCache (mapa compacto para prompt) y prefetch efímero por turno (ADR-033)
├── vault/index.py       # HybridVaultIndex: índice local FTS5 + embeddings redactados con RRF (ADR-033)
├── finance/             # Sin LLM: informe de cartera, patrimonio y gastos del mes leídos de Folio (solo lectura)
│   └── stocks200wma.py  # Lectura `mode=ro` de la SQLite del bot stocks200WMA (esquema v2) y sus formatos (ADR-037)
├── health/              # Datos del reloj: contrato v1 (schema), health_records (store), resúmenes y receptor HTTPS
├── gym/                 # Planificador de gimnasio (ADR-022): plan (esquema y validate_plan), data, prompts y planner
├── voice/transcriber.py # Whisper local (CUDA → CPU) o Gemini
├── system/obsidian.py   # Lanzar Obsidian (Flatpak, DISPLAY=:0)
├── system/pc_watch.py   # Vigilante del PC: systemd, ficheros que deben renovarse, discos y batería
├── system/services.py   # Reinicio de servicios --user de la lista cerrada de pc_watch.yaml (ADR-039)
└── system/deadman.py    # Latido externo: GET vacío a una URL https secreta (ADR-036)

config/
├── permissions.yaml     # Nivel de permiso de CADA herramienta (MCP e internas)
├── mcp_servers.json     # Servidores MCP; ${VAR} se resuelve desde Settings/entorno
├── capture_routes.yaml  # Hashtag → nota de destino para las capturas (#idea, #gasto, #leer)
├── document_routes.example.yaml # Plantilla de los destinos de la receta de documentos (ADR-031)
├── document_routes.yaml # Hashtag → carpetas de la receta de documentos: local, sin versionar
├── pc_watch.example.yaml # Plantilla del vigilante del PC
└── pc_watch.yaml        # Qué comprueba el vigilante del PC: local, sin versionar (rutas y discos reales)

android/                 # App «Alfred Salud» (Kotlin, ADR-019): lee Health Connect y envía a Alfred
├── app/src/main/java/app/alfred/salud/  # Contract (v1), HealthReader, Uploader, Sync, SyncWorker, MainActivity
└── local-secrets.properties             # URL, token, certificado y firma, generados desde .env (fuera de git)

tests/                   # pytest + pytest-asyncio (asyncio_mode = auto)
└── fixtures/health_contract_v1.json      # Ejemplo del contrato v1 que comparten pytest y la app
docs/                    # Documentación viva (ver §10)
assets/                  # Avatar del bot
bin/                     # Scripts locales alfred-start/stop/status (en .gitignore, no se versionan)
alfred.db                # Base de datos en uso (gitignored)
```

---

## 4. Cómo fluye todo

### Mensaje del usuario
1. `auth_guard` descarta lo que no venga de `TELEGRAM_ALLOWED_USER_ID` y los mensajes de más de 10 minutos tras un reinicio. Los callbacks de botones no se filtran por antigüedad.
2. El handler decide el tipo de entrada:
   - Captura directa (`+texto`, `/nota`) → `VaultWriter`, sin pasar por el LLM.
   - Documento PDF o Word con `#resumen` (o un hashtag de `config/document_routes.yaml`) en el pie → receta «documento → vault» (ADR-031): el código guarda el original en `99_Attachments/`, lo convierte con markitdown, pide al LLM sin herramientas y con un system prompt mínimo (sin perfil ni memoria) un JSON (título, resumen, pepitas, ideas, etiquetas), lo valida y lo deja en texto plano (sin enlaces, imágenes ni URLs con esquema) y crea una nota nueva con el frontmatter del vault; responde con las pepitas y las rutas, sin vista previa de enlaces, y en el historial solo guarda las rutas. `#extracto` tiene prioridad.
   - Foto o documento con `#archivar` (o `#factura`) en el pie → receta «documento → Drive» (ADR-035): el LLM, sin herramientas ni perfil, extrae en JSON categoría, emisor, concepto, fecha, importe y vencimiento; el código valida, compone el nombre (`AAAA-MM-DD Emisor - Concepto.ext`), elige la subcarpeta de una lista cerrada y muestra una propuesta con botones. Solo al pulsar se llama a `drive_upload` y, si se pide, se añade la línea a `VENCIMIENTOS.md`. En el historial queda solo la carpeta. Si la conversión a texto falla, el fichero no se envía al LLM.
   - Documento con `#extracto` → se guarda en `FINANCE_EXTRACTS_DIR` y se pide a Folio que lo importe (`finance/folio_api.py`); Folio convierte, valida e inserta, y Alfred muestra su veredicto (`format_import_result`).
   - Control directo del termo (`/termo [estado|auto|boost [min|Xh]|off <hoy|Xh|Xd|ISO>]`, ADR-025) → `gateway/termo.py` + `MCPManager`, sin pasar por el LLM (0 tokens), con botones inline y confirmación explícita de 1 toque + `hasta` obligatorio para `off`.
   - Cualquier otra cosa → `_run_agent_turn`: si el usuario respondió a un mensaje en Telegram (`reply_to_message` / `quote`), recupera su texto, cita parcial y/o foto (`_extract_reply_context`, también en `/pensar`), reacciona 👀, mantiene "escribiendo…" y muestra el progreso editable.
3. `AgentOrchestrator.process_user_message`:
   - Carga la ventana de historial (`MEMORY_WINDOW_SIZE`) y la recorta para que empiece en un mensaje de usuario.
   - Recorta a 500 caracteres los resultados de herramientas anteriores a los 2 últimos intercambios (`_compact_old_tool_results`, solo en lo que se envía; la base de datos guarda el original).
   - Cierra las llamadas huérfanas e invalida sus botones.
   - Inyecta en el system prompt el mapa cacheado del vault (`VaultMapCache`, redactado y como `vault_map`) y, si el mensaje tiene señal, antepone al último mensaje de usuario pistas efímeras del índice híbrido (`HybridVaultIndex`, redactadas como `vault_context`, sin persistirlas en SQLite; ADR-033).
   - Antes, `MCPManager.ensure_http_servers` reconecta los MCP por HTTP caídos (Folio). Un fallo de transporte en un servidor HTTP reconecta y reintenta una vez, con 5 min entre reconexiones automáticas (ADR-042).
   - Ejecuta `_run_tool_loop`. Las herramientas de `LLM_HIDDEN_TOOLS` (`agent/loop.py`: las que solo usa el código, como el catálogo de Hevy, las sincronizaciones, la conversión de documentos, los adjuntos de Gmail y las de `mcp-obsidian` duplicadas por `vault_*`) no se envían al LLM; si las pide, recibe un error con su `ToolResult`.
4. En `_run_tool_loop`, cada iteración hace **una llamada a Gemini**:
   - Antes, la fecha y hora se anteponen al último mensaje del usuario (`current_time_note`), sin persistirlas. El system prompt no lleva hora para que Gemini lo sirva desde su caché.
   - Tras cada llamada, `BudgetMonitor.track` registra tokens y coste con el nombre de la tarea.
   - Por cada `ToolCall` se consulta el `PermissionGate` (y `requires_memory_confirmation` escala dinámicamente a `confirm` cualquier `memory_add`/`memory_replace` que parezca un automatismo periódico, rechazándolo también en tareas de fondo; ADR-025):
   - `auto` → `_execute_call`: primero herramienta interna y si no MCP, luego `redact_sensitive_data`, truncado y `<untrusted_external_content>`. Antes de editar `USER.md`/`MEMORY.md` en conversación se guarda una instantánea en `MemoryUndoRegistry`.
   - `confirm` / `confirm_destructive` → se guarda en `ActionRegistry` y se devuelve `ProcessResult.pending_action`, que el handler muestra con botones.
   - `deny` → error de seguridad, sin ejecutar.
5. La respuesta pasa por `split_long_message` → `markdown_to_telegram_html` → `send_safe_reply`. Si se tocó la memoria en automático, se añade el pie "📌 Anotado" y el botón inline `↩️ Deshacer cambio en memoria` (30 min, un solo uso).

### Datos del reloj (ADR-019)
- La app «Alfred Salud» del móvil envía por HTTPS (`POST /health/v1`) los días con sus agregados y registros. `HealthReceiver` valida el contrato v1 (`HealthPayload`), guarda en `health_records` (cada día sustituye al anterior) y apunta la hora en `kv_state`.
- El briefing añade `night_summary` y las revisiones del domingo y de Hevy añaden `week_summary`, ya resumidos en código, como bloque externo. Sirven para recomendar, no para listar cifras.
- En la conversación, el modelo los consulta con `health_summary` antes de recomendar sobre nutrición, sueño, descanso o entreno.

### `/pensar` (modo «piensa a fondo», ADR-015 / ADR-025)
- El handler responde al momento y lanza `DeepThinker.think` como tarea de la `Application`, así el chat no se bloquea. Solo se procesa una pregunta a la vez.
- `DeepThinker.think` trabaja en tres pasos:
  1. Busca con `run_research` a `temperature=0.0` y las lecturas de `DEEP_GATHER_TOOLS` (incluye termo, PVPC, reloj y Tradeando). El dossier son los resultados de las herramientas tal cual, no un resumen del modelo pequeño.
  2. Construye `DEEP_THINK_PROMPT` con el perfil, los 12 últimos mensajes y el dossier, todo enmascarado.
  3. Lo envía a `AntigravityClient.ask`. Ante cualquier fallo responde por API con su propio proveedor capaz (`DEEP_THINK_FALLBACK_MODEL` / `DEEP_THINK_FALLBACK_MODELS`, `thinking_level="high"`, nunca Flash-Lite) sin herramientas, indicando en el pie el modelo real que respondió.
- La pregunta y la respuesta se guardan en la conversación con `record_exchange`.

### Planificador de gimnasio (`/rutinas`, `gym_plan_week`, viernes; ADR-022)
- `GymPlanner.plan_week` reúne en código, sin LLM, el historial por series de 4 semanas, el catálogo de ejercicios (`hevy_exercise_catalog`), las rutinas de Hevy, el calendario de la semana, el resumen del reloj, `USER.md`/`MEMORY.md`, las notas de `GYM_PLANNER_NOTES` y las dos últimas notas de planificación.
- Argon por la API (`GYM_PLANNER_MODEL`, con su propia cadena de respaldo, nunca Flash-Lite) devuelve el plan en JSON. `validate_plan` lo comprueba (ids, tipos, ejercicios repetidos, foco, volumen, cargas, partidos, choques en el calendario y límite de rutinas) y le devuelve los errores una sola vez. Si sigue mal, no se crea nada.
- El código crea la carpeta «Semana …», las rutinas, los eventos (color 1) y añade la nota `Planificacion_Semana_…` en `GYM_PLAN_DIR`. Guarda los ids en `kv_state` (`gym_plan:<lunes>`) para que «Rehacer» (`gym_redo`) borre solo lo de esa semana.
- `/rutinas` y `gym_plan_week` lo lanzan como tarea de la `Application`, como `/pensar`; el viernes lo llama `_run_job` después de la revisión de Hevy. El modelo de la conversación no crea la semana por su cuenta.

### Tareas de fondo (briefings, heartbeat, recordatorios con prompt, Hevy; ADR-024)
- `ProactivityEngine` las dispara y llama a `AgentOrchestrator.run_background_task` (que admite `response_mime_type="application/json"` y `include_tools=frozenset()`):
  - Usa un contexto efímero, sin historial.
  - Solo tiene herramientas `auto`, sin `schedule_*`, `memory_*` ni borrados (`AUTO_DELETE_TOOLS`).
  - Si el LLM responde `[SILENT]`, no se envía nada.
- Las tareas periódicas precargan sus fuentes en código con `AgentOrchestrator.collect_tool_results` (herramientas `auto`, enmascaradas y encapsuladas) y siguen un enfoque **híbrido determinista** (ADR-024):
  - **Heartbeat** (`proactivity/heartbeat.py`): deduplica correos sin leer en código por su identificador en `kv_state` (`heartbeat_seen_email_ids`). Si la checklist solo mira correos y no hay correos nuevos, termina con **0 llamadas al LLM**. Si los hay, pide al LLM JSON estricto sin tools (`{"notificar": [{"id", "motivo"}]}`), valida cada `id` contra Gmail y formatea la alerta en Python. Las checklists personalizadas conservan `HEARTBEAT_TOOLS` y la deduplicación de correos.
  - **Morning Briefing** (`proactivity/briefing_data.py`): renderiza en código «Agenda del día» (eventos de hoy + tareas de hoy o vencidas) y «Casa y día» (Open-Meteo, aviso del termo solo si está en `off` o se omitió ducha, y Tradeando). Invoca al LLM una sola vez en JSON estricto sin tools para elegir correos importantes por `id` (validados y formateados en código) y redactar el «Enfoque del día». Si el LLM falla, entrega los bloques factuales igualmente.
  - **Revisión semanal de Hevy** (`proactivity/hevy_week.py`): regenera notas del vault (`hevy_regenerate_dashboards`), calcula en código los **Entrenos realizados** y los **Nuevos récords** (`mejor_1rm_semana > mejor_1rm_antes` con `mejor_1rm_antes > 0`), pide al LLM sin tools solo el análisis conciso y el «Plan frente a lo hecho», borra rutinas/carpetas «Semana …» y lanza el planificador.
  - **Revisión Semanal del domingo** (`proactivity/briefing_data.py`): precarga en código entrenos de 7 días, calendario (-7/+7 días), tareas completadas/pendientes e inbox de 7 días, renderiza los hechos en Python y pide al LLM sin tools solo los 3 focos para la próxima semana (con las recomendaciones del reloj integradas). Añade, renderizados en código y fuera del prompt, los **gastos del mes** de Folio (`finance/spending.py`, `ledger_spending` del 1 a hoy frente al mismo tramo del mes anterior y 5 categorías principales); si Folio no responde, sale sin ese bloque. Ese bloque no se guarda en el historial (`build_weekly_review` devuelve el texto para Telegram y el del historial), para que sus cifras no lleguen a Gemini en el turno siguiente.
- El texto final ensamblado (nunca JSON crudo) se guarda en la sesión principal con `record_proactive_message`, para que el usuario pueda responder con contexto.
- Los recordatorios literales (`message`) se envían **sin LLM**, con los botones `rem_done` / `rem_snooze`.
- El informe de IBKR de los viernes (`ibkr_weekly`) tampoco usa LLM: lee de Folio en solo lectura `ledger_positions` y `ledger_net_worth` y formatea la cartera en código (`finance/ibkr_report.py`). Alfred no sincroniza ni importa datos financieros: Folio es la única fuente (ADR-029) y las herramientas financieras legadas se retiraron de `segundo-cerebro` y de `config/permissions.yaml` (ADR-030).
- Los trece vigilantes periódicos (`WATCHERS`, ejecutados por `ProactivityEngine.run_watcher`, ADR-027):
  - **Termo** (`termo_watch`, cada 15 min, sin LLM): reenvía alertas nuevas de `termo_estado`, marcando «✅ Ya resuelto» las incidencias ya cerradas, avisa si el modo `off` bloquea la próxima ducha y avisa una vez si el demonio no responde.
  - **Tradeando** (`tradeando_watch`, cada 5 min, sin LLM): en horario de sesión, avisa una vez si `tradeando_status` marca `health.alert` dos revisiones seguidas, y otra vez cuando se recupera.
  - **Vencimientos** (`due_dates`, cada hora, sin LLM): lee `VENCIMIENTOS.md` del vault y avisa con antelación, con el botón `due_done`.
  - **PC** (`pc_watch`, cada 15 min, sin LLM): comprueba lo declarado en `config/pc_watch.yaml` y avisa de una incidencia vista en dos revisiones seguidas, una vez, y otra al resolverse.
  - **Cuotas de la SM1** (`sm1_odds_watch`, despierta cada 5 min, sin LLM): desde 18 h antes del primer partido de la jornada (calendario de la RFEVB) consulta en OddsPapi, cada hora y en las últimas 6 h cada 15 min, si Winamax y 1xBet tienen ya la cuota de ganador, y avisa una vez por casa y jornada (ADR-021). Con `SM1_PREMATCH_DIR` guarda una instantánea JSON de las cuotas de cada publicación y, con `SM1_BOT_DIR`, ejecuta el pase del sábado del bot de apuestas (`main.py --pase-sabado`, entorno mínimo, 180 s) y envía sus apuestas validadas detrás del aviso, solo si cambian (ADR-032).
  - **Duchas tras un entreno** (`termo_showers`, 07:45 y 11:45, sin LLM): si hoy hay un evento con hora cuyo título lleve una palabra de `TERMO_SKIP_SHOWER_KEYWORDS`, omite en el termo con `termo_ducha` todas las duchas del día menos la de la mañana, una vez al día (ADR-020).
  - **Consentimientos de Folio** (`folio_consents`, 09:30, sin LLM): con `ledger_consents` (reconecta Folio si hace falta) apunta en Google Calendar un evento de día completo para renovar cada consentimiento `active` con caducidad, `FOLIO_CONSENT_LEAD_DAYS` (7) días antes, idempotente por su marcador y sin borrar nunca; avisa por Telegram al entrar en ese plazo y, solo por Telegram y una vez, si pasa a `needs_reauth`/`expired` (ADR-028).
  - **Extractos mensuales de ING** (`ing_manual_extracts`, cada día a las `FOLIO_ING_MONTHLY_REMINDER_HOUR` (18:00), sin LLM): deja agendado en Google Calendar un evento de 30 minutos el próximo primer domingo de mes a esa hora (idempotente por el marcador `folio-ing-monthly:YYYY-MM` en línea completa, adopta el existente y nunca borra) y, el primer domingo de cada mes, avisa una vez por Telegram con el checklist de las 3 cuentas de ING fuera de PSD2 (Cuenta Naranja, Plan de Pensiones y Préstamo Personal) y el comando `tools/convert-bank-extracts.py` de Folio (ADR-029).
  - **GitHub** (`github_watch`, cada 30 min, sin LLM, ADR-036): con `GITHUB_TOKEN` lee de `api.github.com` la última ejecución de cada workflow y rama y los pull requests abiertos de los repos del usuario; avisa una vez de cada CI fallido (con el job y el paso que fallaron), de su recuperación, de cada pull request nuevo y de cada uno parado más de `GITHUB_STALE_PR_DAYS` días. Los títulos y ramas, que escribe un tercero, van escapados a Telegram y no entran en el historial (`record_text`).
  - **Latido externo** (`deadman_ping`, cada 5 min, ADR-036): GET vacío a `DEADMAN_PING_URL` (solo https, dominio público, sin redirecciones). No avisa ni guarda estado, y sale también de noche, hibernando y sin usuario.
  - **Señales de 200 WMA** (`stocks200wma_watch`, cada `STOCKS200WMA_WATCH_INTERVAL_MINUTES` (30), sin LLM, ADR-037): lee en `mode=ro` la SQLite del bot stocks200WMA y avisa una vez de cada señal BUY/SELL nueva (la primera revisión solo siembra). En el historial, solo los símbolos.
  - **Cierre de jornada de la SM1** (`sm1_close`, lunes a las `SM1_CLOSE_HOUR`, sin LLM, ADR-038): con `SM1_CLOSE_ENABLED` y `SM1_BOT_DIR` ejecuta `main.py --cierre-jornada` con `run_bot`, valida su contrato v1 y envía el resultado de las apuestas del pase y de las reales una vez por huella (`sm1_close_sent`); sin apuestas, silencio.
- El heartbeat añade a sus avisos de correo hasta 3 botones «🗂️ Archivar» (`gmatt:`) para los adjuntos archivables (`gmail_list_attachments`, solo en código); el botón abre la propuesta de `#archivar` y no sube nada sin confirmar (ADR-041).
- El informe de IBKR añade «200 WMA de la cartera» si `STOCKS200WMA_DB_PATH` está configurada.
- El precio de la luz y el horario del termo no van en el briefing: solo se dan si el usuario los pide.

---

## 5. Recetas

### Añadir una herramienta interna
1. Crea el builder en `src/alfred/tools/<area>.py`. Debe devolver `List[LocalTool]` con su `ToolSpec` (JSON Schema en `input_schema`) y un handler `async` que devuelva `str`.
2. Regístrala en `main.py` (`local_tools.register_many(...)`). Si depende de la `Application` o del motor, hazlo en el punto donde ya se registran las `schedule_*`.
3. **Añádela a `config/permissions.yaml`.** Si no está listada se trata como `confirm`, y en tareas de fondo no estará disponible.
4. Si el LLM tiene que saber cuándo usarla, añade una regla en `agent/prompt.py`.
5. Escribe tests (patrón en `tests/test_vault_and_memory.py` y `tests/test_agent_tools.py`) y documéntala en `docs/INTEGRATIONS.md` §4.7 y en `docs/SECURITY.md`.

### Añadir o cambiar una herramienta MCP
- El código de `segundo-cerebro` está **fuera del repo**, en `~/.gemini/config/segundo_cerebro_mcp.py`. **Solo se modifica con consentimiento explícito del usuario**, y antes se hace copia en `~/.gemini/config/backups/<fichero>.<AAAAMMDD_HHMMSS>.bak`.
- Las herramientas nuevas aparecen solas al reiniciar Alfred (`list_tools`), pero hay que clasificarlas en `config/permissions.yaml` y documentarlas en `docs/INTEGRATIONS.md`.
- Un servidor MCP nuevo se declara en `config/mcp_servers.json` usando `${VAR}` en vez de valores literales.

### Añadir un comando de Telegram
1. Handler en `gateway/handlers.py`. Responde siempre con `send_safe_reply` y HTML ya escapado.
2. Registro en `gateway/bot.py`: `CommandHandler` y entrada en `DEFAULT_COMMANDS`.
3. Añádelo al texto de `/start` y a `docs/TELEGRAM_SPEC.md`.
4. Si usa botones, añade el prefijo de `callback_data` a `callback_query_handler`.
5. Tests en `tests/test_handlers.py`.

### Añadir una tarea proactiva de sistema
1. Prompt autocontenido en `proactivity/prompts.py`.
2. Entrada en `SYSTEM_JOBS` de `proactivity/engine.py`, con `system_key` único y crontab de 5 campos.
3. Se siembra **una sola vez** en `scheduled_jobs` al arrancar. Un `system_key` nuevo se siembra en el siguiente reinicio, pero cambiar el crontab de uno existente **no** actualiza la fila ya guardada: hay que hacer una migración o editar la base de datos.
   - Para retirar una tarea basta con quitarla de `SYSTEM_JOBS`: al arrancar se desactiva su fila.
4. Documéntala en `docs/PROACTIVITY_ENGINE.md` §2.

### Añadir una variable de configuración
`Field` en `config.py`, luego `.env.example` comentado y con valores genéricos (se sube a git), el `.env` local, el doc que corresponda y `tests/test_config.py` si tiene validación.
- `.env` es la configuración buena: tiene siempre **todas** las variables de `.env.example`, en las mismas secciones. Una variable nueva se añade también ahí, con el valor real o el de por defecto.
- Los datos reales o sensibles (credenciales, coordenadas, rutas privadas) van solo en `.env`, nunca en `.env.example`.
- Los valores que ya tiene `.env` no se cambian sin pedirlo.

### Cambiar el system prompt
`agent/prompt.py` + `tests/test_prompt.py`. No metas datos personales (nombres, empresas, rutas privadas): esos van en `USER.md` del vault, que se inyecta en cada prompt.

---

## 6. Invariantes que no se pueden romper

1. **Zero-Trust**:
   - Nunca relajes `auth_guard` (`group=-100`). Todo update de otro usuario se descarta en silencio.
2. **Permission Gate fail-closed**:
   - Herramienta no listada → `confirm`.
   - `permissions.yaml` ausente o inválido → `deny` a todo.
   - `deny` se bloquea tanto en el orquestador como en `MCPManager.call_tool`.
3. **Tareas de fondo**: solo herramientas `auto`, nunca `schedule_*`, `memory_*` ni los borrados `auto` (`AUTO_DELETE_TOOLS`: eventos y rutinas de Hevy). Si piden una de nivel `confirm`, reciben un error en lugar de quedarse esperando.
   - Excepciones por decisión del usuario, siempre en código y nunca del LLM:
     - ADR-017: la revisión de Hevy de los viernes borra las rutinas de las carpetas «Semana …». Solo esas.
     - ADR-020: las duchas tras un entreno omiten con `termo_ducha` (`confirm`) las duchas de hoy, menos la de la mañana, si hay un vóley o gimnasio en el calendario. Nunca encienden el termo ni cambian su modo.
     - ADR-022: el planificador de gimnasio crea la carpeta, las rutinas y los eventos de la semana que planifica, y al rehacerla borra solo la carpeta «Semana …» de esa semana y los eventos que creó él. `gym_plan_week` no está al alcance de las tareas de fondo.
4. **Privacidad**:
   - Toda salida de herramienta, todo documento adjunto y todos los ficheros de memoria pasan por `redact_sensitive_data()` antes de llegar a Gemini, y se envuelven en `<untrusted_external_content>`.
   - Los logs registran nombres de herramientas y niveles de permiso, **nunca** contenido: ni transcripciones, ni correos, ni argumentos con datos personales.
5. **Correo y contenido externo no confiable**:
   - Gmail es de **solo lectura** (scope `gmail.readonly`). `gmail_stage_attachment` (`confirm`, oculta al LLM) solo copia un adjunto a `DRIVE_OUTBOX_DIR` cuando el usuario pulsa «🗂️ Archivar» (ADR-041).
   - No se añaden herramientas que envíen, modifiquen o borren correo sin decisión explícita del usuario, un ADR y confirmación `confirm`.
6. **Escrituras en el vault**:
   - Sin confirmación, solo a través de `VaultWriter`, que es append-only, rechaza rutas absolutas, `../`, carpetas ocultas y ficheros que no sean `.md`, y escribe únicamente en el inbox, las rutas de captura o `READ_LATER_NOTE`.
   - Excepciones:
     - `ExtractStore`. Guarda PDF, CSV o Excel enviados con `#extracto` solo en `FINANCE_EXTRACTS_DIR` y nunca sobrescribe.
     - `VaultWriter.append_plan_note` (ADR-022): el planificador de gimnasio añade, sin sobrescribir, a la nota `Planificacion_Semana_AAAA-MM-DD_a_AAAA-MM-DD.md` de `GYM_PLAN_DIR`. Ninguna otra nota de esa carpeta.
     - `DocumentLibrary` (ADR-031): solo con `#resumen` o un hashtag de `config/document_routes.yaml` en el pie de un PDF o Word. Crea el original en `99_Attachments/` (nunca sobrescribe) y una nota **nueva** en el inbox o en la carpeta de la ruta, y añade una línea a la `index_note` de la ruta si la tiene. Las carpetas salen del código o del YAML, nunca del LLM, y nunca `ALFRED_VAULT_DIR`.
     - `LongTermMemory.add_due_date` (ADR-035): solo tras pulsar «Subir y apuntar el vencimiento» en una propuesta de `#archivar`. Añade al final de `VENCIMIENTOS.md` una línea `- AAAA-MM-DD | título` (con `| anual` si se marcó) en texto plano compuesta por el código, sin duplicar la misma fecha y título, nunca a través de un enlace simbólico.
     - `VaultWriter.append_archive_index` (ADR-035): solo tras una subida confirmada de `#archivar` y con `ARCHIVE_INDEX_NOTE`. Añade una línea validada (fecha, carpeta, nombre y enlace de Drive) al final de esa nota, sin `..` ni enlaces simbólicos.
   - Borrar notas está en `deny`.
7. **Pares tool-call/tool-result**:
   - Cada `ToolCall` guardado en SQLite tiene su `ToolResult` en el mensaje siguiente.
   - Si se cancela o caduca una acción, se guarda un resultado de error para las llamadas omitidas.
   - Un historial roto provoca errores 400 en Gemini.
8. **Formato Telegram**:
   - Se usa HTML nativo (`<b>`, `<i>`, `<code>`, `<pre>`), no Markdown.
   - El corte de mensajes (`split_long_message`) va **antes** de convertir a HTML.
9. **Antigravity (`agy`)**:
   - Solo a petición del usuario (`/pensar`), nunca desde tareas programadas ni en bucle.
   - Nunca con `--dangerously-skip-permissions`; siempre con `--sandbox`, desde una carpeta temporal vacía y con el entorno mínimo de `AntigravityClient._env` (sin el `.env` de Alfred).
   - No se le dan herramientas de Alfred: solo texto ya enmascarado.
10. **Permisos de ficheros**: `os.umask(0o077)` al arrancar y `UMask=0077` en el servicio. `.env` y las bases de datos se quedan en `0600`.
11. **Receptor de salud** (único puerto en la red local, `SECURITY.md` §9):
   - Siempre HTTPS con el certificado de `HEALTH_TLS_DIR`, token de 32+ caracteres comparado en tiempo constante, solo IP de `HEALTH_ALLOWED_NETWORKS` (o privadas, si está vacía) y una sola ruta. La clave del certificado, 0600.
   - Lo recibido solo se guarda: nunca dispara herramientas, tareas ni mensajes, y al LLM solo le llegan resúmenes calculados en código, sin texto libre.
   - Sin puerto, token o certificado no se abre nada. Los valores de salud nunca van al log.
12. **Apuestas** (ADR-021/032): Alfred avisa de que hay cuotas, guarda sus instantáneas y muestra las apuestas que calcula el bot del usuario.
   - Nunca apuesta, deposita, inicia sesión en una casa ni maneja sus credenciales.
   - El bot se ejecuta sin shell, con un entorno mínimo (nada del `.env` de Alfred) y un límite de tiempo. Su salida se valida (contrato v1) y nunca va al log.
   - No se lee ninguna web que obligue a saltarse protecciones anti-bot, CAPTCHAs o límites, y no se usan servicios de pago sin permiso del usuario.
13. **GitHub y latido externo** (ADR-036):
   - GitHub es de solo lectura, contra `api.github.com` y sin redirecciones. El token nunca va al log ni a un mensaje.
   - Lo que escribe un tercero (títulos, ramas, autores) no entra en el historial de la conversación.
   - La URL del latido es un secreto: nunca va al log. Solo `https://` a un dominio público, con GET vacío.
   - La clave de OddsPapi va en la URL: `httpx` se queda en `WARNING` (`main.py`) y los errores solo registran su tipo.
14. **Integraciones de 2026-12-26** (ADR-037 a ADR-042):
   - stocks200WMA y `letterboxd.sqlite` se leen solo en `mode=ro`, sin enlaces simbólicos; stocks200WMA solo con su esquema v2.
   - `TMDB_API_TOKEN` va solo en la cabecera `Authorization` contra `api.themoviedb.org`, sin redirecciones ni proxies; nunca al log.
   - El reinicio de servicios es solo de unidades `--user` listadas en `restartable_units`, sin shell, con confirmación y nunca a petición del LLM.
   - Los comandos `/patrimonio`, `/gastos`, `/vencimientos`, `/mercados` y `/salud` no escriben en el historial.

---

## 7. LLM: modelos, cuotas y coste

- **Cada iteración del bucle es una petición a Gemini.** Un mensaje que usa 3 herramientas cuesta unas 4 peticiones; un briefing, de 3 a 6. Cada petición incluye el esquema de 60–70 herramientas.
- **Consumo medido** (noviembre de 2026): unas 30–40 peticiones al día de ~33.000 tokens cada una (herramientas, perfil e historial). Unos 32 M de tokens de entrada al mes.
- **Facturación (ADR-013)**:
  - La API pasa al nivel de pago, cubierto en gran parte por los 10 $/mes de créditos de Google Cloud que incluye Google AI Pro. En el free tier el límite era de 20 peticiones al día por modelo, menos de lo que usa Alfred.
  - Modelos: `gemini-3.5-flash-lite` (principal, 0,30/2,50 $ por millón de tokens de entrada/salida) y `gemini-3.1-flash-lite` (respaldo y heartbeat, 0,25/1,50 $).
  - Cambiar a un Flash completo multiplica el coste: compruébalo en `docs/DECISIONS.md` (ADR-013) antes de tocar `LLM_MODEL`.
  - Las cuotas diarias se reinician a medianoche del Pacífico, las **09:00 en Madrid**.
- **Cadena de respaldo** (`GeminiProvider._get_candidate_models`): `LLM_MODEL` → `LLM_FALLBACK_MODEL` → `gemini-3.5-flash-lite` → `gemini-3.1-flash-lite` → `gemini-flash-lite-latest` → `gemini-3.8-flash` (último recurso, más caro), sin duplicados.
  - Cualquier 429/503 pasa en el acto al siguiente modelo de la cadena. Solo se espera (backoff) cuando no quedan modelos distintos que probar.
  - Un 429 de cuota diaria (`quotaId` con `PerDay`, ver `llm/errors.py`) aparta el modelo hasta el próximo reinicio de cuota (`_exhausted_until`, en memoria y con reloj de pared), y las peticiones siguientes empiezan por otro modelo. Un 429 por minuto no lo aparta.
  - Los reintentos internos del SDK están desactivados (`HttpRetryOptions(attempts=1)`).
  - Cada modelo tiene su propia cuota.
- **Modelos por tarea**:
  - `LLM_LIGHT_MODEL` (proveedor ligero) solo lo usa el heartbeat.
  - El resto de tareas de fondo, y la conversación, usan el proveedor principal.
  - `GYM_PLANNER_MODEL` (`gemini-4-argon`, 4/20 $ por millón desde el 1/12/2026) solo lo usa el planificador de gimnasio: unos 0,3–0,6 $ por plan (ADR-022).
- **Ahorro de tokens (ADR-014)**: no reintroduzcas datos que cambien en cada petición al principio del system prompt (rompe la caché implícita), no amplíes las herramientas del heartbeat o del briefing sin medir y mantén el recorte de resultados antiguos.
- **Gasto**: `/consumo` y los avisos al 50/80/100 % de `LLM_MONTHLY_BUDGET_USD` salen de `llm_usage`. Si cambian las tarifas, actualiza `llm/pricing.py`.
- **Al probar a mano**, cada mensaje de prueba gasta cuota y dinero reales. Los tests nunca deben llamar a Gemini.
- Si aparece `429 RESOURCE_EXHAUSTED` con `PerDay` en los logs, es la cuota diaria, no un fallo del código.
- Si aparece `402 ... prepayment credits are depleted`, el saldo de prepago de AI Studio está a cero: todas las peticiones fallan hasta recargarlo (`OPERATIONS.md` §5.F). No es transitorio ni se arregla cambiando de modelo.
- Cuando fallan todos los modelos, el usuario recibe un mensaje legible de `describe_llm_error` (con la hora de reinicio), nunca el JSON del error.

---

## 8. Tests

- `pytest` + `pytest-asyncio` con `asyncio_mode = "auto"`: los tests `async def` no necesitan decorador.
- **Nada de red**: ni Gemini, ni Telegram, ni MCP reales. Se usan dobles:
  - LLM: `FakeProvider` de `tests/test_agent.py`, que devuelve `LLMResponse` encadenadas.
  - MCP y Telegram: `AsyncMock` / `MagicMock`, con `update.callback_query = None` cuando el update es un mensaje.
  - Base de datos y vault: `tmp_path` (`init_db(tmp_path / "t.db")`, vault falso en un directorio temporal).
  - APScheduler: `engine.scheduler.start(paused=True)` para que los jobs tengan `next_run_time` sin ejecutarse.
- `tests/conftest.py` impide que `Settings` lea el `.env` local: un test solo ve los valores por defecto y los que se le pasan. Sin eso, los datos reales de `.env` (por ejemplo, las coordenadas) cambian el resultado de los tests.
- Un cambio de comportamiento lleva su test. Un bug arreglado lleva un test que lo reproduzca.

---

## 9. Operación y entorno fuera del repo

| Elemento | Dónde | Notas |
|---|---|---|
| Servicio | `~/.config/systemd/user/alfred.service` | `ExecStart=.venv/bin/alfred`, `EnvironmentFile=.env`, `Restart=always` con `RestartPreventExitStatus=3` (ADR-026), `PrivateTmp=yes`, linger activado |
| Configuración | `.env` en la raíz (gitignored, `0600`) | Todas las variables de la plantilla `.env.example`, con los valores reales (ver §5) |
| Base de datos | `alfred.db` | Tablas `messages`, `messages_fts`, `kv_state`, `scheduled_jobs` y `llm_usage`. La CLI `sqlite3` no está instalada: inspecciona con `uv run python -c "import sqlite3; …"` |
| Vault | `VAULT_PATH` (`~/SegundoCerebro`) | Memoria de Alfred en `02_Areas/Alfred/{USER,MEMORY,HEARTBEAT,VENCIMIENTOS}.md`, editable por el usuario |
| MCP `segundo-cerebro` | `~/.gemini/config/` (venv en `mcp-venv/`) | **Fuera de git y privado: solo con consentimiento** |
| Token Google (Calendar, Tasks, Gmail) | `~/.gemini/config/gcal_token.json` | Ver "Reautorizar Google" abajo |
| Obsidian | Flatpak + plugin Local REST API (`127.0.0.1:27124`) | `mcp-obsidian` solo conecta si Obsidian está abierto; si no, las lecturas caen a `vault_*` |
| markitdown | `~/.local/bin/uvx markitdown-mcp` | Conversión de documentos enviados por Telegram |
| MCP `wiz-termo-pvpc` | `~/reposPersonales/wiz-termo-pvpc` (su propio servicio `wiz-termo-pvpc`) | Termo y lavadora. El servidor MCP llama a la API del demonio en `127.0.0.1:8787` |
| MCP `tradeando` | `~/reposPersonales/tradeando-bot` (`scripts/mcp_server.py` con su `.venv`) | Solo lectura del bot de alertas de Tradeando (`state/`). El bot lo lanza un cron, no Alfred |
| Receptor de salud | `HEALTH_TLS_DIR` (`~/.config/alfred/health-tls`, fuera del repo) | Certificado y clave (0600) para la IP fija del portátil. Puerto 8790, abierto en ufw solo para la subred de casa (`OPERATIONS.md` §5.L) |
| Bot de apuestas de la SM1 | `SM1_BOT_DIR` (`~/reposPersonales/sportsBettingVolleyInfo`, su propio `.venv`) | Pase del sábado (ADR-032): Alfred ejecuta `main.py --pase-sabado`, que lee las instantáneas de `SM1_PREMATCH_DIR` (`~/.local/share/sm1/cuotas_prepartido`) |
| Cuenta de OddsPapi | oddspapi.io, plan gratuito del usuario; clave en `ODDSPAPI_API_KEY` | 250 peticiones al mes (se renuevan el día 1). Consulta la cuota sin gastarla (`OPERATIONS.md` §5.O); cada prueba a mano de `odds-by-tournaments` gasta una |
| Antigravity CLI (`agy`) | `~/.local/bin/agy`, sesión en `~/.gemini/antigravity-cli/` | Modo `/pensar`. Ajustes del usuario: no los modifiques; si añade `permissions.allow`, Alfred deja de usarlo |

**Reautorizar Google** (síntoma: `invalid_grant: Token has been expired or revoked`; con la app OAuth en modo "Testing" el token caduca a los 7 días):

```bash
~/.gemini/config/mcp-venv/bin/python ~/.gemini/config/setup_gcal_oauth.py
```

El script abre un servidor local en `:8080` y una URL de consentimiento. **El agente no introduce credenciales de Google**: abre la URL en el navegador del usuario (Brave: `brave-browser "<url>"`) y es el usuario quien inicia sesión y acepta. Después: `systemctl --user restart alfred`.

**Control desde Telegram**:
- `/sleep`: descarga Whisper de memoria y omite las tareas de sistema (también la revisión de Hevy y su borrado de rutinas) y el heartbeat. Los recordatorios se entregan igualmente, y cualquier mensaje del usuario lo despierta.
- `/wake`: lo reactiva.
- `/shutdown`: con doble confirmación, para el proceso con el código 3, que la unidad declara en `RestartPreventExitStatus`: systemd no lo relanza. Cualquier otro cierre (un fallo, earlyoom por falta de memoria) sí se relanza (ADR-026).

---

## 10. Documentación viva

Cualquier cambio de arquitectura, comando, herramienta, configuración o política de seguridad se refleja **en el mismo commit** en `docs/`:

| Si cambias… | Actualiza |
|---|---|
| Flujo, módulos, persistencia | `docs/ARCHITECTURE.md` |
| Permisos, redacción, superficie de ataque | `docs/SECURITY.md` + `config/permissions.yaml` |
| Herramientas (MCP o internas) | `docs/INTEGRATIONS.md` |
| Comandos, botones, tipos de mensaje | `docs/TELEGRAM_SPEC.md` |
| Jobs, heartbeat, recordatorios | `docs/PROACTIVITY_ENGINE.md` |
| Servicio, logs, troubleshooting | `docs/OPERATIONS.md` |
| Decisión de diseño con alternativas | Nuevo ADR en `docs/DECISIONS.md` |
| Límites o gotchas descubiertos | `docs/LIMITATIONS.md` |
| Fase o funcionalidad terminada | `docs/ROADMAP.md` |
| Variables de entorno | `.env.example` (y el doc de la sección) |

Si añades o renombras un documento, actualiza `docs/index.md` y este fichero.

---

## 11. Git

- **Conventional Commits en inglés**: `feat(scope): …`, `fix(scope): …`, `docs: …`, `refactor(scope): …`.
- Autor: la identidad git del usuario. **Sin trailers `Co-Authored-By` de asistentes de IA.**
- Se trabaja en `develop`. Cuando los cambios están probados, se abre un PR a `main`, que guarda la última versión estable. Commit y push solo cuando el usuario lo pida.
- Antes de commitear: la verificación completa de §1 en verde y la documentación sincronizada.
- Nunca se versionan `.env`, `*.db`, tokens, credenciales, `bin/`, `config/pc_watch.yaml`, `android/local-secrets.properties`, el keystore ni los APK (todo cubierto por `.gitignore`). Los tests y la documentación usan valores de ejemplo distintos de los reales: redes `192.168.50.x`, IDs y coordenadas inventados, y nada del perfil del usuario (empresas, gimnasio, lugares, personas).

---

## 12. Gotchas conocidos

- **`av==14.2.0`**: `av>=19` rompe `faster-whisper` (`metadata_errors`). No lo actualices.
- **Obsidian necesita sesión gráfica** (`DISPLAY=:0`). El botón "Iniciar Obsidian" de `/status` lo lanza y reconecta `mcp-obsidian` en caliente con `MCPManager.connect_server`.
- **Las acciones pendientes viven en RAM** (10 min). Un reinicio, el paso del tiempo o un mensaje nuevo las invalida, y el botón responde "acción expirada".
- **`PrivateTmp=yes`**: el `/tmp` del servicio no es el del usuario. No pases rutas de `/tmp` entre Alfred y procesos externos.
- **Telegram**: 4096 caracteres por mensaje (se parte en bloques de 3500). Las actualizaciones son secuenciales, así que un turno largo bloquea los siguientes.
- **Los datos privados del usuario no van en el código**: perfil, empresas y rutas del vault viven en `USER.md`, no en `prompt.py` ni en los tests.
- **Fotos**: se envían a Gemini sin redacción y no se guardan en el historial (solo el texto del turno).
