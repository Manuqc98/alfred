# Arquitectura de Alfred

Este documento describe la arquitectura de Alfred tal y como está implementada: un único proceso Python asíncrono que corre como servicio de usuario de systemd en tu PC Linux.

---

## 1. Principios de Diseño

1. **Desacoplamiento Canales-Lógica:** El bot de Telegram es la interfaz de I/O. El orquestador (`AgentOrchestrator`) no depende de Telegram y opera sobre tipos neutros.
2. **Capa LLM Agnóstica del Proveedor:** El núcleo trabaja con `Message`, `ToolSpec`, `ToolCall` y `LLMResponse`. Los modelos se conectan mediante adaptadores (`LLMProvider`); hoy solo existe `GeminiProvider`.
3. **MCP-First + herramientas internas:** Las integraciones externas (Hevy, Google Calendar/Tasks, finanzas, vault, web) llegan por MCP vía `stdio` (Folio, por Streamable HTTP local con token Bearer, ADR-028). Lo que depende del propio Alfred (recordatorios, memoria, búsqueda en conversaciones, captura en el vault) son **herramientas internas** registradas en `LocalToolRegistry` y expuestas al LLM igual que las MCP.
4. **Permission Gate en código:** Cada llamada a herramienta pasa por `PermissionGate` antes de ejecutarse; el LLM no decide si algo requiere confirmación.
5. **Proactivo pero acotado:** Las tareas de fondo (briefings, heartbeat, recordatorios con prompt) se ejecutan sin historial y **solo con herramientas `auto`**; su resultado se añade a la conversación principal para poder responderlo.
6. **Seguridad Zero-Trust y Long Polling:** Solo se atiende a `TELEGRAM_ALLOWED_USER_ID`, y Telegram va por long polling, sin puertos entrantes. La única excepción es el receptor de salud (ADR-019): HTTPS en la red local, con token y con el certificado fijado en la app del móvil.

---

## 2. Diagrama de Componentes

```mermaid
graph TD
    subgraph IO ["Gateway Telegram (src/alfred/gateway)"]
        Auth[auth_guard group=-100]
        Handlers[Handlers: texto, +captura, enlaces, voz, fotos, documentos, comandos, callbacks]
        Progress[Reacción 👀 + mensaje de progreso + typing]
    end

    subgraph Core ["Orquestador (src/alfred/agent)"]
        Loop[AgentOrchestrator: bucle tool-use]
        Prompt[build_system_prompt + memoria USER.md/MEMORY.md]
        BG[run_background_task: sin historial, solo auto]
    end

    subgraph LLM ["Capa LLM (src/alfred/llm)"]
        Gemini[GeminiProvider + modelo de respaldo]
        Light[Proveedor ligero opcional para heartbeat]
    end

    subgraph Sec ["Seguridad (src/alfred/security)"]
        Gate{PermissionGate: permissions.yaml}
        Registry[ActionRegistry: acciones pendientes en RAM, 10 min]
        Redact[redact_sensitive_data]
    end

    subgraph Tools ["Herramientas"]
        Local[LocalToolRegistry: schedule_*, memory_*, conversation_search, vault_append]
        MCP[MCPManager: segundo-cerebro, mcp-obsidian, markitdown]
    end

    subgraph Data ["Persistencia"]
        DB[(alfred.db: messages + FTS5, kv_state, scheduled_jobs, llm_usage, health_records)]
        Vault[(Vault Obsidian: USER.md, MEMORY.md, HEARTBEAT.md, VENCIMIENTOS.md, inbox)]
    end

    subgraph Pro ["Motor proactivo (src/alfred/proactivity)"]
        Sched[APScheduler: jobs de scheduled_jobs, heartbeat, vencimientos y vigilantes del termo, de Tradeando, del PC y de las cuotas de la SM1]
    end

    Auth --> Handlers --> Loop
    Handlers --> Progress
    Loop --> Prompt
    Loop <--> Gemini
    BG <--> Light
    Loop --> Gate
    Gate -->|auto| Local
    Gate -->|auto| MCP
    Gate -->|confirm / confirm_destructive| Registry --> Handlers
    Local --> Redact
    MCP --> Redact
    Loop <--> DB
    Local <--> DB
    Local <--> Vault
    Sched --> BG
    BG --> Loop
    Sched -->|recordatorio literal| Handlers
```

---

## 3. Componentes Clave

### 3.1. Telegram Gateway (`src/alfred/gateway/`)
- `python-telegram-bot` 22 con **Long Polling**; las actualizaciones se procesan secuencialmente.
- `auth_guard` (grupo `-100`) descarta usuarios no autorizados y mensajes de más de 10 minutos tras un reinicio. Los **callbacks de botones no** se filtran por antigüedad: su caducidad la gestiona `ActionRegistry` / `MemoryUndoRegistry`.
- `_run_agent_turn` es el turno común de texto, voz, fotos, documentos y enlaces: recupera el mensaje citado de Telegram si el usuario respondió a uno (`_extract_reply_context`: texto, cita parcial y foto adjunta, enmascarados), reacciona con 👀, mantiene la acción "escribiendo", muestra un mensaje de estado editado con las herramientas en curso (`ProgressReporter`) y entrega la respuesta (con pie "📌 Anotado" y botón inline `↩️ Deshacer cambio en memoria` si se actualizó `USER.md`/`MEMORY.md` en automático; ADR-025). `/pensar` también incluye el mensaje citado.
- Entradas directas sin LLM: `+texto` y `/nota` (captura en el vault), `#extracto` (extractos financieros) y `/termo` (`gateway/termo.py`, estado en vivo y control del termo con teclado inline y confirmación para `off`, ADR-025).
- Otras entradas especiales: URL sola (resumen + guardado en "Leer después"), fotos (adjunto multimodal), documentos (conversión con `markitdown` o lectura directa de texto plano) y documentos con `#resumen` o un hashtag de `config/document_routes.yaml` (receta «documento → vault», ADR-031: original en `99_Attachments/`, JSON del LLM sin herramientas validado en código y nota nueva).
- Formateo: `split_long_message` (antes de convertir) + `markdown_to_telegram_html` + `send_safe_reply` con fallback a texto plano.
- Manejador de errores (`application.add_error_handler`): los fallos de red y el `409 Conflict` quedan como un aviso de una línea; cualquier otra excepción se registra con su tipo y su traza y, si el update venía del usuario autorizado, se le avisa de un error interno. Nunca se registra el contenido del update.

### 3.2. Orquestador (`src/alfred/agent/loop.py`)
- `process_user_message`: serializado por sesión con `session_lock(session_id)` (junto con `execute_approved_action`, `reject_action`, `record_exchange` y `/clear`) para que `/pensar`, `/rutinas` y avisos automáticos nunca intercalen turnos en mitad de una llamada a herramientas ni se descarten en silencio. Carga la ventana de historial (`MEMORY_WINDOW_SIZE`), la recorta para que empiece en un turno de usuario (`_trim_to_turn_boundary`), poda los intercambios proactivos antiguos (`_prune_proactive_noise`, conserva los 2 más recientes), cierra llamadas huérfanas del turno anterior e invalida sus botones, y ejecuta `_run_tool_loop`.
- `_run_tool_loop`: hasta `MAX_TOOL_ITERATIONS` iteraciones. `_execute_call` despacha a herramientas internas o MCP (propagando `MCPToolError` como `is_error=True` sin perder el mensaje real), enmascara (`redact_sensitive_data`), trunca (`MAX_TOOL_OUTPUT_CHARS`) y encapsula en `<untrusted_external_content>`. En conversación, si el modelo anuncia acciones inmediatas o afirma en pasado haber aplicado cambios sin haber ejecutado herramientas en ese turno, reintenta una vez sin persistir el recordatorio interno (ADR-023). Antes de ejecutar cambios automáticos de `memory_*`, captura el contenido previo en `MemoryUndoRegistry`, y escala dinámicamente a `confirm` cualquier `memory_add`/`memory_replace` con pinta de automatismo periódico (`requires_memory_confirmation`, ADR-025).
- `execute_approved_action`: ejecuta la herramienta aprobada y, en acciones acotadas de efecto conocido que terminan sin error y sin más llamadas (`security/actions.py`: `termo_modo`, `termo_ducha`, `memory_add`, `memory_replace`), responde directamente en Python sin re-invocar al LLM; ante error o cadenas multi-paso vuelve a `_run_tool_loop`.
- `run_background_task`: contexto efímero (system + prompt), solo herramientas `auto` (sin `schedule_*`, `memory_*` ni los borrados de `AUTO_DELETE_TOOLS`), admite `response_mime_type="application/json"` e `include_tools=frozenset()` para las tareas híbridas (ADR-024). Nada persistido salvo el resultado final, que `record_proactive_message` añade a la sesión principal como par usuario/asistente. `[SILENT]` = no enviar nada. En tareas ligeras (`light=True`, heartbeat) fija `thinking_level="minimal"`; en el resto usa `"low"`, y la conversación usa `LLM_THINKING_LEVEL` (por defecto `"medium"`).
- `collect_tool_results` / `collect_tool_context`: ejecutan herramientas `auto` sin LLM (con redacción y encapsulado) para entregar datos estructurados al código proactivo (briefing, heartbeat, revisión semanal y Hevy).
- Ahorro de tokens (ADR-014):
  - La hora se antepone al último mensaje del usuario (`current_time_note`), no al system prompt, para que instrucciones y herramientas sean idénticas entre peticiones y Gemini las sirva desde su caché implícita.
  - `_compact_old_tool_results` recorta los resultados de herramientas anteriores a los 2 últimos intercambios en lo que se envía al LLM.
- Consumo: tras cada llamada, `BudgetMonitor` (`agent/budget.py`) registra tokens y coste estimado en `llm_usage`, avisa al cruzar el 50/80/100 % del presupuesto y genera el informe de `/consumo`.
- `consolidate_session`: antes de `/clear`, pasa la conversación al LLM con solo `memory_*` disponibles (y bloquea también escrituras tipo automatismo).
- `DeepThinker` (`agent/deep_think.py`), para `/pensar` (ADR-015 / ADR-025): reúne el dossier con lecturas de Alfred (`DEEP_GATHER_TOOLS`, incluyendo termo, PVPC, salud y Tradeando) a `temperature=0.0`, envía el dossier a Gemini 4 Argon vía el CLI de Antigravity (`llm/antigravity.py`) y, si falla, recurre a un proveedor API capaz propio (`DEEP_THINK_FALLBACK_MODEL` / `DEEP_THINK_FALLBACK_MODELS`, `thinking_level="high"`, nunca Flash-Lite), informando el modelo real que respondió. Se ejecuta en una tarea de fondo de la `Application`, sin bloquear el chat. Ver `INTEGRATIONS.md` §5.
- `GymPlanner` (`gym/planner.py`, ADR-022), para `/rutinas`, `gym_plan_week` y el viernes: reúne en código los datos de Hevy, Calendar, el reloj y el vault (`gym/data.py`); Gemini 4 Argon por la API (proveedor propio, con una cadena de respaldo sin Flash-Lite y respuesta solo JSON) diseña la semana; `validate_plan` (`gym/plan.py`) la comprueba con una ronda de corrección, y el código crea la carpeta, las rutinas, los eventos y la nota del vault. Los ids creados quedan en `kv_state` (`gym_plan:<lunes>`) para «Rehacer». Se ejecuta en una tarea de la `Application`, un plan a la vez.

### 3.3. Capa LLM (`src/alfred/llm/`)
- Tipos neutros; `Message.attachments` lleva imágenes del turno actual (no se persisten).
- `GeminiProvider`: SDK `google-genai` (sin reintentos internos y con tiempo límite explícito en `HttpOptions` + `asyncio.wait_for`: 90 s por defecto y 180 s en `/pensar` y `GymPlanner`). Ante un 429/503 recorre una cadena de modelos (`LLM_MODEL`, `LLM_FALLBACK_MODEL` y la cadena fija `_DEFAULT_FALLBACK_CHAIN`). Los modelos con cuota diaria agotada quedan al final de la cadena hasta el reinicio de la cuota (medianoche del Pacífico). Mapea `GenerateOptions.thinking_level` al parámetro nativo de cada familia Gemini y conserva `thought_signature` solo en el turno activo (evitando que firmas antiguas bloqueen el razonamiento en 0 tokens, ADR-023).
- `errors.py`: distingue la cuota diaria (`PerDay`), el límite por minuto, el saldo de prepago agotado (402) y los timeouts, y traduce los errores del proveedor a mensajes legibles (`describe_llm_error`) para el chat.
- `pricing.py`: precios por modelo para estimar el coste de cada petición (entrada, entrada en caché y salida, con el pensamiento incluido).
- `get_light_llm_provider`: instancia opcional con `LLM_LIGHT_MODEL` para el heartbeat.

### 3.4. Memoria (`src/alfred/memory/`)
- `db.py` — `alfred.db` (modo WAL y espera de 15 s ante bloqueos, mediante `connect_db`, que usan también `schedules.py`, `usage.py` y `health/store.py`; las lecturas JSON de `kv_state` usan `get_json_state` con protección frente a valores corruptos o cambios de tipo):
  - `messages`: historial de todas las sesiones (`/clear` renombra la sesión a `archived_*`, no borra).
  - `messages_fts`: índice FTS5 sobre el contenido, alimentado por trigger; base de `conversation_search`.
  - `vault_files`, `vault_chunks` y `vault_chunks_fts`: índice híbrido incremental del Segundo Cerebro (SQLite FTS5 + embeddings float32 opcionales, ADR-033).
  - `kv_state`: estado persistente (tono, avisos recientes e IDs de correo ya evaluados del heartbeat `heartbeat_seen_email_ids`, entrenos de Hevy ya notificados, umbral de presupuesto avisado, último aviso del termo, aviso diario de termo en `off`, caída del bot de Tradeando, vencimientos ya avisados, incidencias del PC, vigilante de cuotas de la SM1, última recepción de datos del reloj y lo que creó el planificador de gimnasio en cada semana).
  - `health_records`: datos del reloj enviados por la app «Alfred Salud» (ver §3.10).
  - `llm_usage` (`usage.py`): modelo, tarea, tokens y coste estimado de cada petición, sin contenido.
- `schedules.py` — tabla `scheduled_jobs` (recordatorios y tareas; las de sistema llevan `system_key`).
- `longterm.py` — `USER.md`, `MEMORY.md` y `HEARTBEAT.md` en `ALFRED_VAULT_DIR` del vault: editables por el usuario, inyectados en el prompt, con límite de tamaño para forzar la consolidación y `restore()` para deshacer cambios en un toque. También `VENCIMIENTOS.md`, que no va al prompt: solo lo lee el aviso de vencimientos.

### 3.5. Herramientas internas (`src/alfred/tools/`)
| Herramienta | Módulo | Función |
|---|---|---|
| `schedule_create` / `schedule_list` / `schedule_cancel` | `schedule.py` | Recordatorios y tareas programadas (ISO 8601 o crontab) |
| `memory_add` / `memory_replace` / `memory_remove` | `memory.py` | Memoria a largo plazo en el vault |
| `conversation_search` | `memory.py` | Búsqueda FTS5 en todas las conversaciones |
| `vault_semantic_search` | `vault.py` | Búsqueda híbrida (FTS5 + embeddings con RRF) en el vault (ADR-033) |
| `vault_append` | `capture.py` | Añadir al inbox o a notas de captura (append-only) |
| `health_summary` | `health.py` | Datos del reloj ya resumidos en código, para recomendaciones |

### 3.6. Permission Gate (`src/alfred/security/`)
- `config/permissions.yaml`: `auto`, `confirm` (1 toque), `confirm_destructive` (2 toques), `deny` (oculta). No listada → `confirm`; fichero ausente/inválido → `deny` a todo.
- `ActionRegistry`: acciones pendientes en memoria con caducidad de 10 minutos.
- `MemoryUndoRegistry`: instantáneas previas de `USER.md`/`MEMORY.md` en memoria (30 minutos, un solo uso) para el botón «Deshacer cambio en memoria» (ADR-025).
- `actions.py`: descripciones humanas de tarjetas de confirmación, respuestas deterministas para `termo_modo`/`termo_ducha`/`memory_*` y filtro `requires_memory_confirmation` contra falsos automatismos en memoria.
- Ver [`SECURITY.md`](SECURITY.md).

### 3.7. Motor Proactivo (`src/alfred/proactivity/`)
- `ProactivityEngine` (`engine.py`, sobre APScheduler `AsyncIOScheduler`): al arrancar siembra las tareas de sistema en `scheduled_jobs` (una vez), registra las activas (entre ellas la revisión de Hevy y el informe de IBKR de los viernes) y recorre la tabla declarativa `WATCHERS` para programar los trece vigilantes. Los comandos de consulta sin LLM (`gateway/quick.py`) no escriben en el historial; las herramientas de `LLM_HIDDEN_TOOLS` no se envían al modelo y los MCP por HTTP se reconectan solos (ADR-042). Centraliza en `_deliver` y `run_watcher` el prólogo, la carga segura de `kv_state`, el envío a Telegram y la regla «guardar estado y registrar en historial solo tras entregar» (ADR-027).
- `watch.py`: contrato común de vigilantes (`Watcher`, `WatchContext`, `WatchOutcome`, `WatchAlert`) y deserialización tolerante a corrupción en `kv_state`.
- `watchers.py`: evaluadores puros (`evaluate_*` / `build_sm1_outcome`) y los once adaptadores (`heartbeat`, `termo_watch`, `termo_showers`, `tradeando_watch`, `due_dates`, `pc_watch`, `sm1_odds_watch`, `folio_consents`, `ing_manual_extracts`, `github_watch`, `deadman_ping`).
- `github_watch.py`: lectura de la API de GitHub y evaluación pura de CI y pull requests (ADR-036).
- `briefing_data.py`: previsión de Open-Meteo y construcción determinista de los bloques factuales del Morning Briefing y la Revisión Semanal, más parseo/validación de correos y JSON (ADR-024).
- `heartbeat.py`: deduplicación de correos por identificador en `kv_state` (`heartbeat_seen_email_ids`) y evaluación pura de alertas JSON del heartbeat (ADR-024).
- `hevy_week.py`: carpetas/rutinas «Semana …», consultas SQL, y renderizado determinista de entrenos realizados y nuevos récords de 1RM (ADR-024).
- `termo_showers.py`: duchas del termo que sobran tras un entreno del calendario (ADR-020), aviso de modo `off` y su línea del briefing.
- `due_dates.py`: lectura de `VENCIMIENTOS.md` y cálculo del umbral de aviso de cada fecha.
- `sm1_odds.py`: vigilante de cuotas de la SM1 (ADR-021). Calendario de la RFEVB, cuotas de OddsPapi, ventana de revisión, texto del aviso e instantáneas JSON de cada publicación (ADR-032).
- `sm1_pass.py`: pase del sábado (ADR-032). Ejecuta el bot de apuestas del usuario (`main.py --pase-sabado`, entorno mínimo y 180 s), valida su JSON v1 y lo formatea en HTML; `watchers.py` lo envía detrás del aviso de cuotas solo si cambia lo apostado.
- Ver [`PROACTIVITY_ENGINE.md`](PROACTIVITY_ENGINE.md).

### 3.8. Vault, Obsidian y PC (`src/alfred/vault/`, `src/alfred/system/`)
- `VaultWriter`: escritura append-only con rutas canonicalizadas, sin carpetas ocultas, limitada al inbox y a las notas de captura (`config/capture_routes.yaml` + nota de lectura).
- `documents.py` (`DocumentLibrary`, ADR-031): receta `#resumen`. Guarda el original en `99_Attachments/` sin sobrescribir, valida el JSON del resumen y crea una nota nueva (inbox o carpeta de `config/document_routes.yaml`), con una línea opcional en la nota índice de la ruta.
- `context.py` e `index.py` (ADR-033): `VaultMapCache` genera el mapa compacto cacheado para el system prompt; `HybridVaultIndex` mantiene el índice incremental FTS5 + embeddings redactados en `alfred.db`, alimenta el prefetch efímero por turno y respalda `vault_semantic_search`.
- `start_obsidian` lanza Obsidian (Flatpak, `DISPLAY=:0`); tras arrancarlo desde `/status`, `MCPManager.connect_server("mcp-obsidian")` lo conecta en caliente.
- `pc_watch.py`: comprobaciones del vigilante del PC (servicios de systemd fallidos, ficheros que deben renovarse, discos y batería), declaradas en `config/pc_watch.yaml`.

### 3.8b. Finanzas sin LLM (`src/alfred/finance/`)
- Folio es la única fuente financiera (ADR-029): este paquete solo lee sus herramientas `ledger_*` de solo lectura; nunca sincroniza ni importa.
- `ibkr_report.py`: formatea el informe HTML de los viernes (`ibkr_weekly`) con `ledger_positions` (valor y peso por activo) y `ledger_net_worth` (IBKR y Trade Republic: posiciones, efectivo o margen, neto y variación semanal). Folio no guarda coste de compra, así que no hay P&L latente.
- `update.py`: resume para el botón «📊 Actualizar patrimonio» el patrimonio neto de `ledger_net_worth` (último día, desglose por proveedor), los consentimientos (`ledger_consents`) y la última importación (`ledger_import_status`); reconecta Folio si arrancó después que Alfred.
- `spending.py`: gastos del mes para la Revisión Semanal del domingo con `ledger_spending` (del día 1 a hoy frente al mismo tramo del mes anterior, 5 categorías principales), renderizados en código, fuera del prompt de los focos y fuera del historial (allí queda `SPENDING_HISTORY_NOTE`).
- `vault/capture.py` → `ExtractStore`: guarda los documentos enviados con `#extracto` en la carpeta de extractos.

### 3.9. Integración MCP (`src/alfred/mcp/client.py`)
- `segundo-cerebro`, `mcp-obsidian` (solo si Obsidian está abierto), `markitdown`, `wiz-termo-pvpc` (termo y lavadora) y `tradeando` (bot de alertas de bolsa, solo lectura), configurados en `config/mcp_servers.json` con variables `${VAR}` resueltas desde `Settings`.
- Aplica tiempos límite (`30 s` en arranque/listado, `60 s` por llamada), limpia el subproceso si falla la conexión y propaga `CallToolResult.isError=True` mediante `MCPToolError`. Expone `has_tool(name)` y `call_json(name, args)` (vía `parse_mcp_json`, ADR-027) para centralizar el parseo JSON y convertir respuestas inválidas o con `"error"` / `status="ERROR"` en `MCPToolError`.
- `vault_search` busca sin tildes y por raíz, admite alternativas (`OR`, comas), devuelve resultados parciales si ninguna nota tiene todas las palabras y trae las líneas que coinciden (`INTEGRATIONS.md` §4.1). `MCPManager` se la pasa tal cual a segundo-cerebro, que ordena y limita el tamaño de la respuesta; las lecturas y búsquedas de `mcp-obsidian` caen a `vault_*` únicamente cuando `mcp-obsidian` falla por conexión o timeout.

### 3.10. Datos del reloj (`src/alfred/health/`, ADR-019)
- `schema.py`: contrato v1 con la app «Alfred Salud» del móvil (pydantic estricto). Solo números, fechas y códigos enteros de Health Connect; cualquier otro campo se rechaza.
- `store.py`: tabla `health_records`. Cada día recibido sustituye por completo al guardado, así que los reenvíos no duplican y las correcciones del móvil se recogen.
- `summary.py`: `night_summary` (briefing) y `week_summary` (revisiones del domingo y de Hevy), calculados en código, con tablas fijas para las fases de sueño y los tipos de ejercicio. Separa las noches (3 h o más) de las siestas y cuenta una vez las sesiones que Zepp repite.
- `receiver.py`: `HealthReceiver` (aiohttp, `POST /health/v1`), arrancado en `post_init` y parado en `post_shutdown`. Ver `SECURITY.md` §9 e `INTEGRATIONS.md` §7.

---

## 4. Despliegue y Ciclo de Vida (`systemd`)

- **Unidad de servicio:** `~/.config/systemd/user/alfred.service` (ver [`OPERATIONS.md`](OPERATIONS.md)).
- **Persistencia sin sesión activa:** `loginctl enable-linger $USER`.
- **Reinicio:** `Restart=always`, `RestartSec=10`, salvo tras `/shutdown`, que sale con el código 3 (`RestartPreventExitStatus=3`, ADR-026).
- **Logs:** `journalctl --user -u alfred -f`.
