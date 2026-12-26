# Integraciones y Conexión con MCPs

Alfred no reinventa la rueda. Reutiliza al 100% las herramientas, APIs y bases de datos que ya tienes configuradas y validadas en tu entorno de trabajo mediante el **Model Context Protocol (MCP)**.

---

## 1. Servidores MCP Integrados

Alfred se conecta como cliente MCP mediante el protocolo oficial a cinco servidores locales por `stdio` y a uno, Folio, por **Streamable HTTP** en `127.0.0.1` (ADR-028):

```mermaid
graph LR
    Alfred[🧠 Alfred Core Client]
    
    subgraph MCPServers ["Servidores MCP Locales (stdio)"]
        SC["segundo-cerebro MCP (35 tools)"]
        OB["mcp-obsidian MCP (15 tools)"]
        MD["markitdown MCP (1 tool)"]
        TP["wiz-termo-pvpc MCP (8 tools)"]
        TR["tradeando MCP (3 tools)"]
    end

    subgraph HTTPServers ["Servidores MCP Locales (Streamable HTTP)"]
        FO["folio MCP (6 tools ledger_*)"]
    end
    
    subgraph DataSources ["Bases de Datos & Servicios"]
        Hevy[(Hevy Fitness SQLite)]
        GCal[(Google Calendar API)]
        Finance[(Finance SQLite / Inversiones)]
        Books[(Lectura y Biblioteca)]
        VaultDirect[(Vault Markdown Files: Disco)]
        VaultREST[(Obsidian Local REST API)]
        Termo[(Demonio del termo · API 127.0.0.1:8787)]
        TradeState[(Estado del bot de Tradeando · state/*.json)]
        Ledger[(Libro mayor de Folio · PostgreSQL)]
    end
    
    Alfred <-->|stdio JSON-RPC| SC
    Alfred <-->|stdio JSON-RPC| OB
    Alfred <-->|stdio JSON-RPC| MD
    Alfred <-->|stdio JSON-RPC| TP
    Alfred <-->|stdio JSON-RPC| TR
    Alfred <-->|HTTP + Bearer · 127.0.0.1:8791| FO
    
    SC --> VaultDirect
    SC --> Hevy
    SC --> GCal
    SC --> Finance
    SC --> Books
    OB --> VaultREST
    TP -->|HTTP| Termo
    TR -->|lectura| TradeState
    FO -->|rol de solo lectura| Ledger
```

---

## 2. Configuración de Servidores (`config/mcp_servers.json`)

Alfred utiliza los binarios, entornos virtuales y scripts existentes en tu sistema mediante variables de entorno dinámicas:

```json
{
  "mcpServers": {
    "segundo-cerebro": {
      "command": "${HOME}/.gemini/config/mcp-venv/bin/python",
      "args": ["${HOME}/.gemini/config/segundo_cerebro_mcp.py"],
      "env": {
        "VAULT_PATH": "${VAULT_PATH}",
        "OBSIDIAN_API_KEY": "${OBSIDIAN_API_KEY}",
        "OBSIDIAN_HOST": "127.0.0.1",
        "OBSIDIAN_PORT": "27124",
        "OBSIDIAN_PROTOCOL": "http"
      }
    },
    "mcp-obsidian": {
      "command": "${HOME}/.gemini/config/mcp-venv/bin/mcp-obsidian",
      "args": [],
      "env": {
        "OBSIDIAN_API_KEY": "${OBSIDIAN_API_KEY}",
        "OBSIDIAN_HOST": "127.0.0.1",
        "OBSIDIAN_PORT": "27124",
        "OBSIDIAN_PROTOCOL": "http"
      }
    },
    "markitdown": {
      "command": "${HOME}/.local/bin/uvx",
      "args": ["markitdown-mcp"],
      "env": {}
    },
    "wiz-termo-pvpc": {
      "command": "${HOME}/reposPersonales/wiz-termo-pvpc/.venv/bin/wiz-termo-pvpc-mcp",
      "args": [],
      "env": {"WIZ_TERMO_API_URL": "${WIZ_TERMO_API_URL}"}
    },
    "tradeando": {
      "command": "${HOME}/reposPersonales/tradeando-bot/.venv/bin/python",
      "args": ["${HOME}/reposPersonales/tradeando-bot/scripts/mcp_server.py"],
      "env": {}
    },
    "folio": {
      "url": "http://127.0.0.1:8791/mcp",
      "headers": {"Authorization": "Bearer ${FOLIO_TOKEN}"}
    }
  }
}
```

- **Entradas `command` (stdio):** Alfred lanza el proceso con `args` y `env` resueltos.
- **Entradas `url` (Streamable HTTP, ADR-028):** Alfred abre un `httpx2.AsyncClient` con las `headers` resueltas y el transporte `streamable_http_client` del SDK `mcp`; el resto (`ClientSession`, `initialize`, `list_tools`) es igual que en stdio.
  - `${FOLIO_TOKEN}` se lee, sin espacios finales, del fichero `FOLIO_TOKEN_PATH` (por defecto `~/.config/folio/token`, permisos `0600`). Nunca va en `.env`, en `mcp_servers.json` ni en los logs.
  - Si falta el fichero o una variable de las cabeceras queda vacía, el servidor se omite con un aviso que solo nombra la variable. Si Folio está caído o rechaza el token, el fallo queda contenido y Alfred arranca sin sus herramientas.
  - El vigilante de consentimientos (`folio_consents`) reintenta la conexión con `connect_server("folio")` a las 09:30 si Folio arrancó después que Alfred. En la conversación, las `ledger_*` vuelven tras `systemctl --user restart alfred`.

> **Nota de Seguridad:** Las variables de entorno con secretos (`OBSIDIAN_API_KEY`, tokens) se inyectan en tiempo de ejecución desde el archivo `.env` de Alfred (o, para `FOLIO_TOKEN`, desde su fichero local), manteniendo `mcp_servers.json` libre de secretos estáticos.

---

## 3. Acceso al Vault: `vault_*` (Directo) frente a `mcp-obsidian` (REST API)

Alfred dispone de dos vías complementarias para interactuar con tu Segundo Cerebro:

| Característica | `vault_*` (`segundo-cerebro`) | `mcp-obsidian` |
|---|---|---|
| **Mecanismo** | Lectura/Escritura directa en disco (`Path(VAULT_PATH)`) | Llamadas HTTP al plugin Local REST API (`127.0.0.1:27124`) |
| **Dependencia** | Ninguna. Funciona 100% con Obsidian cerrado | Requiere que la aplicación Obsidian esté abierta |
| **Capacidades** | Búsqueda global de archivos, lectura completa, guardado de notas, indexación | Modificación quirúrgica bajo encabezados (`patch`), inserción al final (`append`), frontmatter estructurado, notas periódicas |
| **Estrategia Alfred** | **Ruta primaria por defecto** para lecturas y tareas desatendidas (Morning Briefing) | **Ruta avanzada habilitada dinámicamente** cuando Obsidian está abierto o tras auto-levantarlo con `ensure_obsidian_running()` |

---

## 4. Catálogo Detallado de Herramientas y Niveles de Permiso

### 4.1. Obsidian y Segundo Cerebro
- `vault_status_and_index()`: 🟢 Consulta la estructura completa de carpetas e índice.
- `vault_search(query, tag, folder)`: 🟢 Búsqueda de texto y etiquetas en el Vault. No distingue tildes ni mayúsculas y exige todas las palabras de la consulta o su raíz aproximada («carnet de conducir» encuentra «Carné» en una nota que habla del «Conductor»). Las palabras y raíces solo coinciden al principio de una palabra («nómina» no encuentra «economía»), y en las rutas `_` y las mayúsculas separan palabras. Admite alternativas con `OR` o comas («carnet, permiso»); si ninguna nota tiene todas las palabras, devuelve las que tienen alguna con `"partial": true`. Devuelve hasta 15 notas, ordenadas de más a menos exactas, cada una con su título y hasta 3 líneas que coinciden, con su número (de una línea larga, el trozo con la coincidencia). Si hay más, añade sus rutas en `more_paths` (hasta 50 en total). La respuesta se construye por debajo de 11.000 caracteres para que `MAX_TOOL_OUTPUT_CHARS` (12.000) no la corte. Sus tests están junto al servidor, en `~/.gemini/config/tests/` (`mcp-venv/bin/python -m unittest discover -s tests`).
- `vault_read_note(relative_path)`: 🟢 Lectura íntegra de un documento Markdown.
- `vault_write_note(relative_path, content)`: 🟡 Crea o sobrescribe una nota (requiere confirmación).
- `vault_convert_to_markdown(source_path, target_relative_path)`: 🟡 Convierte documentos externos e inserta en el Vault.
- `obsidian_get_file_contents(filepath)`: 🟢 Lectura vía REST API.
- `obsidian_batch_get_file_contents(filepaths)`: 🟢 Lectura en lote de múltiples notas.
- `obsidian_list_files_in_vault()` / `obsidian_list_files_in_dir(dirpath)`: 🟢 Exploración de ficheros.
- `obsidian_simple_search(query)` / `obsidian_complex_search(query_json)`: 🟢 Búsquedas semánticas y complejas.
- `obsidian_search_by_tag(tag)`: 🟢 Búsqueda por etiquetas Obsidian.
- `obsidian_get_frontmatter(filepath)`: 🟢 Lectura de metadatos YAML.
- `obsidian_get_periodic_note(period)` / `obsidian_get_recent_periodic_notes(period, limit)`: 🟢 Lectura de notas diarias/semanales.
- `obsidian_get_recent_changes(limit)`: 🟢 Registro de notas editadas recientemente.
- `obsidian_append_content(filepath, content)`: 🟡 Inserta contenido al final de una nota existente.
- `obsidian_patch_content(filepath, operation, target_type, target, content)`: 🟡 Edición precisa relativa a un encabezado o bloque.
- `obsidian_put_content(filepath, content)`: 🟡 Sobrescribe el fichero vía REST.
- `obsidian_delete_file(filepath)`: 🔴 **Bloqueado** (el vault no se borra desde Alfred).
- `obsidian_open_in_ui(filename, new_leaf)`: 🟡 Abre una nota en la interfaz visual de Obsidian.
- `obsidian_get_active_note()` / `obsidian_list_commands()`: 🟢 Consulta de contexto UI activo.
- `obsidian_execute_command(command_id)`: 🔴 **Bloqueado** (ejecución de comandos arbitrarios en UI).

### 4.2. Entrenamiento y Salud (`hevy_*`)
- `hevy_query_sql(sql_query)`: 🟢 Consultas analíticas SQL en modo solo lectura (`mode=ro`) sobre `hevy_workouts.sqlite`.
- `hevy_exercise_progression(exercise_query, limit)`: 🟢 Historial de cargas y repeticiones de un ejercicio. Acepta el nombre en español: lo traduce al título inglés con el que la base de datos guarda los entrenos.
- `hevy_get_folders()` / `hevy_list_routines()` / `hevy_search_exercises(query, limit=15, custom_only=False)`: 🟢 Catálogo de carpetas, rutinas (con sus series planificadas) y ejercicios oficiales o personalizados. La búsqueda ordena primero las coincidencias exactas y las de inicio de palabra, en español o en inglés.
- `hevy_exercise_catalog(muscle_group?, custom_only?)`: 🟢 Catálogo completo (unos 450 ejercicios oficiales sin archivar más los personalizados, en vivo): id, título en inglés y en español, grupo muscular, tipo y equipo. Lo lee el planificador de gimnasio para validar cada `template_id`; en la conversación es mejor `hevy_search_exercises`.
- `hevy_check_new_workouts()`: 🟢 Comprueba en la API de Hevy si existen entrenos posteriores al último registrado en SQLite sin realizar escrituras. Ya no lo usa ninguna tarea automática.
- **Revisión de los viernes (sin LLM salvo el repaso)**: `hevy_sync_incremental`, `hevy_regenerate_dashboards` (las notas de entrenos del vault, cada viernes), `hevy_get_folders`, `hevy_list_routines` y `hevy_query_sql`. Después `hevy_delete_routine` y `hevy_delete_folder` sobre las rutinas y carpetas «Semana …» (ADR-017).
- `hevy_sync_incremental(limit=15)` *(Nueva)*: 🟢 Sincroniza entrenamientos e incrementa el contador `pending_dashboards_count` en la tabla `sync_metadata`. Solo regenera dashboards Markdown si el contador alcanza 10.
- `hevy_regenerate_dashboards()` *(Nueva)*: 🟢 Regeneración manual inmediata de dashboards Markdown en Obsidian y puesta a cero del contador.
- `hevy_sync(limit)` / `hevy_sync_csv(csv_path)`: 🟢 Sincronizaciones completas directas.
- `hevy_create_folder(title)`: 🟢 Crea una carpeta de rutinas en Hevy.
- `hevy_create_routine(...)` / `hevy_update_routine(...)`: 🟢 Crea o actualiza una plantilla de entrenamiento en Hevy.
- `hevy_delete_routine(routine_id)` / `hevy_delete_folder(folder_id)`: 🟢 Borra una rutina o carpeta sin confirmación, solo en la conversación (vetadas en tareas de fondo).
- **Planificador de gimnasio (ADR-022)**: `hevy_sync_incremental`, `hevy_exercise_catalog`, `hevy_query_sql`, `hevy_get_folders`, `hevy_list_routines` y `gcal_list_events` para los datos; `hevy_create_folder`, `hevy_create_routine` y `gcal_create_event` para crear la semana, y `hevy_delete_routine`, `hevy_delete_folder` y `gcal_delete_event` solo al rehacerla. Todas desde el código: el modelo solo devuelve el plan.

### 4.3. Agenda y Tareas (`gcal_*`, `gtasks_*`)
- `gcal_status()`: 🟢 Comprueba la validez del token OAuth2 de Google Calendar y Tasks.
- `gcal_list_events(days_ahead=7, days_behind=1, query=None)`: 🟢 Obtiene eventos del calendario en formato estructurado (incluyendo `color_id`).
- `gcal_create_event(summary, start_time, end_time, description="", location="", color_id=None)`: 🟢 Crea un evento en el calendario de forma autónoma.
- `gcal_update_event(event_id, summary=None, start_time=None, end_time=None, description=None, location=None, color_id=None)`: 🟢 Modifica o edita un evento existente en el calendario de forma autónoma.
- `gtasks_list_tasks(tasklist_id='@default', show_completed=False, max_results=20)`: 🟢 Lista tareas activas o completadas en Google Tasks (visibles en Google Calendar).
- `gtasks_create_task(title, notes=None, due=None, tasklist_id='@default')`: 🟢 Crea una nueva tarea en Google Tasks con fecha límite opcional.
- `gtasks_update_task(task_id, title=None, notes=None, status=None, due=None, tasklist_id='@default')`: 🟢 Actualiza o completa una tarea en Google Tasks.
- `gcal_delete_event(event_id)`: 🟢 Borra un evento sin confirmación, solo en la conversación (vetada en tareas de fondo).
- `gtasks_delete_task(task_id)`: 🟠 **Borrado** (doble confirmación).

### 4.3b. Correo (Gmail, solo lectura)
Implementado en `segundo-cerebro` (`gmail_client.py`), reutilizando el token OAuth de Google Calendar con el scope `gmail.readonly`.
- `gmail_list_unread(max_results=15, only_primary=True)`: 🟢 Correos sin leer de la bandeja de entrada (pestaña Principal por defecto).
- `gmail_search(query, max_results=10)`: 🟢 Búsqueda con la sintaxis de Gmail (`from:`, `subject:`, `newer_than:7d`, `is:important`, `has:attachment`…).
- `gmail_read_thread(thread_id, max_chars=8000)`: 🟢 Hilo completo en texto plano, sin citas de mensajes anteriores.
- `gmail_list_attachments(message_id)`: 🟢 Adjuntos de un mensaje (parte, nombre saneado, tipo y tamaño; hasta 20). Oculta al LLM (`LLM_HIDDEN_TOOLS`): la usa el heartbeat para ofrecer los botones «🗂️ Archivar» (ADR-041).
- `gmail_stage_attachment(message_id, part_id)`: 🟡 Descarga un adjunto (≤ 20 MB) a `DRIVE_OUTBOX_DIR` con nombre saneado, `O_EXCL|O_NOFOLLOW` y 0600, y devuelve una referencia `adjunto:<hex>/<nombre>`. Oculta al LLM; solo la llama el botón `gmatt:` antes de abrir la propuesta de `#archivar`, que sigue necesitando «☁️ Subir».
- Sin envío, borradores, etiquetado ni borrado (el scope no lo permite). Activación: habilitar la Gmail API en el proyecto de Google Cloud y reautorizar con `setup_gcal_oauth.py`.

### 4.3c. Google Drive (listar y subir, ADR-034)
Implementado en `segundo-cerebro` (`drive_client.py`) con el mismo token OAuth y dos scopes: `drive.metadata.readonly` y `drive.file`.
- `drive_search(query="", folder_id="", file_type="", max_results=20)`: 🟢 Lista o busca por nombre en todo Drive, lo más reciente primero. Solo metadatos (nombre, tipo, tamaño, fecha, enlace): no lee el contenido. Vetada en tareas de fondo.
- `drive_upload(source, folder="", allow_duplicate=False)`: 🟡 Sube un fichero (máx. 20 MB) a la carpeta «Alfred» de Drive o a una subcarpeta suya, que crea si falta. `source` es una ruta relativa del vault o la referencia `adjunto:…` de un fichero o foto enviado por Telegram, que se conserva 24 h en `DRIVE_OUTBOX_DIR`. Si ya hay uno con ese nombre no sube nada y Alfred pregunta.
- Sin borrar, mover, compartir, sobrescribir ni descargar. Activación: habilitar la Google Drive API en el proyecto de Google Cloud y reautorizar con `setup_gcal_oauth.py`, marcando todos los permisos.

- **Receta `#archivar`** (ADR-035): una foto o un documento con `#archivar` en el pie se propone para Drive con el nombre `AAAA-MM-DD Emisor - Concepto.ext` y una subcarpeta de la lista cerrada (Facturas, Recibos, Contratos, Seguros, Impuestos, Nominas, Garantias, Salud, Vehiculo, Otros). El LLM, sin herramientas, solo extrae los datos; el código llama a `drive_upload` tras el botón y, si se pide, apunta el vencimiento en `VENCIMIENTOS.md`. La propuesta permite cambiar la carpeta («🗂️ Cambiar carpeta») y marcar el vencimiento como anual (`| anual`, por defecto en Seguros e Impuestos). Con `ARCHIVE_INDEX_NOTE`, cada subida añade una línea con el enlace de Drive a esa nota del vault.

### 4.4. Finanzas e Inversiones
Desde ADR-029, **Folio es la única fuente financiera** de Alfred (§4.4b): Folio extrae y sincroniza; Alfred solo lee sus vistas. Las herramientas financieras legadas de `segundo-cerebro` (extracción, sincronización y login de brokers y bancos) **se eliminaron** de su servidor y de `config/permissions.yaml` (ADR-030); sus módulos y credenciales quedan archivados fuera de uso en `~/.gemini/config/backups/`.
- **Llamadas automáticas, sin LLM** (solo lectura de Folio):
  - `ledger_positions` y `ledger_net_worth` cada viernes a las 15:00 (`ibkr_weekly`, `engine.py:run_ibkr_report`).
  - `ledger_net_worth`, `ledger_consents` y `ledger_import_status` desde el botón «📊 Actualizar patrimonio» (`finance/update.py`).

### 4.4b. Folio: libro mayor financiero local (`ledger_*`, ADR-028)
Seis lecturas agregadas, todas 🟢 `auto` y de solo lectura (Folio las sirve con un rol de PostgreSQL sin escritura):
- `ledger_import_status()`: 🟢 Estado de las últimas importaciones por fuente.
- `ledger_balances()`: 🟢 Saldos de las cuentas bancarias (ING, Kutxabank).
- `ledger_positions()`: 🟢 Posiciones y valor de mercado (IBKR).
- `ledger_net_worth(from, to)`: 🟢 Serie diaria del patrimonio que cubre Folio.
- `ledger_consents()`: 🟢 Consentimientos bancarios por proveedor (`status`, `validUntil`, `daysRemaining`, `lastSyncedAt`). Lo usa también el vigilante `folio_consents`.
- `ledger_spending(from, to)`: 🟢 Gastos por categoría y divisa, sin traspasos internos.
- Folio no expone ninguna herramienta de movimientos uno a uno: solo estas seis lecturas agregadas están en `permissions.yaml` (ADR-030).
- **Regla de fuentes** (prompt, `/pensar`, ADR-029): toda consulta financiera (patrimonio neto consolidado y por proveedor, posiciones, saldos, gastos y consentimientos) sale **solo** de las `ledger_*`.
- **Extractos de ING fuera de PSD2** (Cuenta Naranja, Plan de Pensiones y Préstamo Personal): Folio no puede sincronizarlos; el vigilante `ing_manual_extracts` recuerda cargarlos el primer domingo de cada mes (`PROACTIVITY_ENGINE.md` §16).
- **Extractos por Telegram, con Folio como único escritor** (`#extracto`, `finance/folio_api.py`): Alfred guarda el fichero en `FINANCE_EXTRACTS_DIR` y pide a la API local de Folio (`POST /api/v1/imports`, solo loopback, con el token de `FOLIO_TOKEN_PATH`) que lo importe, pasándole solo el nombre. Folio lo convierte (PDF de ING, XLS), lo valida y lo inserta. Alfred muestra su veredicto con `format_import_result`: líneas nuevas, repetidas e ignoradas, hasta tres avisos de Folio, o el motivo del rechazo. Un rechazo nunca se presenta como importado, y el fichero sigue en la carpeta.

### 4.5. Lectura, Cine y Conversión
- `books_search(query, limit)` / `books_get_summary()`: 🟢 Consulta de biblioteca personal y listas de lectura.
- `books_sync()`: 🟢 Sincronización de lecturas y regeneración de `Biblioteca.md`.
- `letterboxd_search(query)` / `letterboxd_get_summary()`: 🟢 Consulta de películas vistas y valoraciones.
- `letterboxd_sync()`: 🟢 Sincronización de historial cinematográfico.
- `watchlist_streaming()` (interna, `tools/streaming.py`, ADR-040): 🟢 En qué plataformas de `STREAMING_REGION` está cada película de la watchlist de `letterboxd.sqlite` (`LETTERBOXD_DB_PATH`), con TMDB (`TMDB_API_TOKEN`, Bearer). Caché de 7 días en `kv_state`, pie «Datos: TMDB / JustWatch». Vetada en tareas de fondo y fuera de `/pensar`.
- `markitdown.convert_to_markdown(source)`: 🟡 Conversión de documentos (PDF, DOCX, XLSX, audio) a Markdown limpio. También la usa en código la receta `#resumen` (ADR-031) sobre el original ya guardado en `99_Attachments/`.

### 4.6. Búsqueda y Navegación Web en Internet (`web_search`, `web_browse`)
- `web_search(query, max_results=5)`: 🟢 Búsqueda en tiempo real en la web mediante DuckDuckGo / DDGS. Obtiene títulos, snippets y enlaces de fuentes públicas (GitHub, documentación de APIs, especificaciones técnicas, noticias, tiendas), sin requerir API keys de pago ni consumir cuotas externas.
- `web_browse(url, selector=None, max_chars=4000)`: 🟢 Navegación real con Chromium headless mediante Playwright. Renderiza JavaScript y aplicaciones SPA, elimina etiquetas superfluas (scripts, estilos, SVG, nav, footer) y convierte el bloque principal (o el selector CSS indicado) en Markdown limpio y estructurado. Permite a Alfred leer y analizar el contenido completo de cualquier página web.


### 4.7. Herramientas internas de Alfred (no MCP)
- `schedule_create(title, when, message?, prompt?)` / `schedule_list()` / `schedule_cancel(id)`: 🟢 Recordatorios y tareas programadas (ver `PROACTIVITY_ENGINE.md`).
- `memory_add` / `memory_replace` / `memory_remove(file, …)`: 🟢 Memoria a largo plazo en `USER.md` / `MEMORY.md` del vault.
- `conversation_search(query, limit)`: 🟢 Búsqueda FTS5 en todas las conversaciones (incluidas las archivadas).
- `vault_semantic_search(query, folder?, limit?)`: 🟢 Búsqueda híbrida (SQLite FTS5 + embeddings `gemini-embedding-001` redactados con RRF) en el Segundo Cerebro (ADR-033); degrada a FTS5 local si no hay API o falla la red.
- `vault_append(text, note?)`: 🟢 Añade al inbox o a notas de captura sin sobrescribir.
- `health_summary(fecha?)`: 🟢 Datos del reloj ya resumidos en código (`night_summary` y `week_summary`, §7): el día y los 7 últimos frente a los 7 anteriores. El prompt pide consultarlo antes de recomendar sobre nutrición, sueño, descanso o entreno.
- `stocks200wma_status(simbolo?, vista?)` (`tools/markets.py`, ADR-037): 🟢 Estado del bot stocks200WMA leído en solo lectura de su SQLite (`STOCKS200WMA_DB_PATH`): resumen, un símbolo o la cartera, con señales BUY/SELL, distancia a la SMA200, RSI y VIX. Solo existe con la ruta configurada; también entra en `/pensar`.
- `gym_plan_week(semana?, indicaciones?)`: 🟢 Lanza en segundo plano el planificador de gimnasio (ADR-022) para la semana siguiente («actual» para esta) y responde al momento; el plan llega en un mensaje aparte. El prompt pide usarla siempre que el usuario quiera las rutinas de la semana, en vez de crearlas con `hevy_create_routine`. Vetada en tareas de fondo (`BACKGROUND_EXCLUDED_TOOLS`).

### 4.8. Termo y lavadora (`wiz-termo-pvpc`)
Proyecto aparte, en `~/reposPersonales/wiz-termo-pvpc` (ver su `README.md` y `SPEC.md`):
- Un demonio `systemd --user` enciende el termo, con un enchufe WiZ, en las horas más baratas del PVPC.
- El servidor MCP solo traduce sus herramientas a la API HTTP local del demonio (`WIZ_TERMO_API_URL`, por defecto `http://127.0.0.1:8787`).
- El termo funciona igual con Alfred parado.

- `termo_plan(fecha?)`: 🟢 Ventanas de hoy y mañana, coste frente al horario fijo, ahorro de 30 días y reservas de lavadora. Cada ducha lleva `omitida`. Lo usan las duchas tras un entreno (`PROACTIVITY_ENGINE.md` §8); el briefing ya no lo precarga.
- `termo_estado(desde_alerta?)`: 🟢 Enchufe, modo, incidencias y alertas. Lo usa también el vigilante del termo (`PROACTIVITY_ENGINE.md` §8).
- `pvpc_precios(fecha?)`: 🟢 Precios por hora de hoy y de mañana (se publican hacia las 20:15). Solo cuando el usuario pregunta: el briefing ya no lo precarga.
- `lavadora_mejor_inicio(duracion_min, temperatura_c, fin_max?, fin_min?)`: 🟢 Horas de inicio diferido que hay que programar en la lavadora, sin que salte el ICP con el termo. Devuelve una `instruccion` lista para el usuario y avisos (p. ej. no usar el horno mientras coinciden).
- `lavadora_reservar(inicio, duracion_min, temperatura_c?)` / `lavadora_cancelar(id)`: 🟢 Guardan o anulan la franja de la lavadora una vez programada.
- `termo_modo(modo, hasta?, minutos?)`: 🟡 `auto` (vuelve al plan y apaga fuera de ventana), `on`, `off` (vacaciones; exige `hasta` para no dejarlo indefinido) o `boost` (inmediato, sin inicio diferido). Actúa sobre un aparato de la casa, así que pide confirmación. También se puede controlar sin LLM (0 tokens) mediante `/termo` (ADR-025).
- `termo_ducha(fecha, hora, omitir)`: 🟡 Omite o recupera una ducha concreta de un día: sin ella, el termo no calienta para esa ducha. El modelo la usa para recuperar la que Alfred quitó por un entreno (ADR-020), con confirmación; quitarla la hace el código, sin LLM (`PROACTIVITY_ENGINE.md` §8).

### 4.9. Bot de alertas de Tradeando (`tradeando`)
Proyecto aparte, en `~/reposPersonales/tradeando-bot` (ver su `AGENTS.md`):
- El bot vigila TSLA y NVDA de lunes a viernes de 15:30 a 22:00 (Madrid) y envía sus alertas por su propio bot de Telegram. **No envía órdenes a ningún broker.**
- Mientras corre publica su estado en `tradeando-bot/state/`: latido e indicadores (`live_state.json`), avisos (`events.jsonl`) y las condiciones de entrada de cada vela (`checks/AAAA-MM-DD.jsonl`).
- El servidor MCP (`scripts/mcp_server.py`, solo biblioteca estándar) solo lee esos ficheros: no descarga datos, no lanza backtests y no envía nada. Funciona igual con el bot parado (dice que está caído).

- `tradeando_status()`: 🟢 Si el bot está funcionando (`health`), posición abierta, indicadores de la última vela, qué condiciones fallan ahora y operaciones del día. Lo usa también el vigilante de Tradeando (`PROACTIVITY_ENGINE.md` §9).
- `tradeando_today(fecha?)`: 🟢 Avisos de la sesión (entradas, paquete 2, breakeven, salidas) con P&L neto y si llegaron a Telegram. El Morning Briefing lo precarga con la sesión del día anterior, si fue laborable.
- `tradeando_why_no_entry(symbol?, hora?, zona?, fecha?)`: 🟢 Por qué no hubo aviso, condición a condición. Con `hora` (Madrid por defecto) analiza esa vela y las de alrededor; sin ella, la última vela y las que más cerca estuvieron de entrar.

---

## 5. Antigravity CLI (`agy`) para el modo «piensa a fondo»

No es un servidor MCP ni una herramienta del LLM: es un segundo modelo al que Alfred consulta cuando el usuario escribe `/pensar <pregunta>` (`agent/deep_think.py`, ADR-015 / ADR-025).

1. **Dossier**: Flash-Lite, a `temperature=0.0` y con las lecturas de `DEEP_GATHER_TOOLS` (vault, Hevy, agenda, tareas, Gmail, finanzas, libros, cine, web, conversaciones, termo, PVPC, salud del reloj y Tradeando), busca lo que pide la pregunta.
   - Si alude a algo anterior, lo busca a la vez en conversaciones pasadas, el vault y el correo.
   - Alfred lee **completos** (hasta 30.000 caracteres, `max_chars` y límite de salida ampliados) los 2 hilos de correo más relevantes: los que abrió el modelo, cortados a 8.000 por la herramienta, o si no, los primeros que encontró `gmail_search`. Lo hace sin LLM (`collect_tool_context`) y los pone al principio del dossier.
   - Pasa por el Permission Gate y la redacción de siempre.
   - El dossier son los **resultados de las herramientas tal cual** (`AgentOrchestrator.run_research`), hasta 60.000 caracteres; si el prompt no cabe en el argumento de agy (120 KB), el dossier se recorta en vez de pasar a la API. No se pide un resumen al modelo pequeño: pierde detalles y, en noviembre de 2026, cerró con `[SILENT]` tras leer el correo correcto y el dossier se perdió.
2. **Respuesta**: `AntigravityClient` (`llm/antigravity.py`) lanza `agy -p <prompt> --model DEEP_THINK_MODEL --output-format json --sandbox --disable-slash-commands`:
   - Desde una carpeta temporal vacía que se borra al terminar.
   - Con un entorno mínimo (`HOME`, `PATH`, idioma y XDG): sin las variables del `.env` de Alfred.
   - **Nunca** con `--dangerously-skip-permissions`. En modo headless agy deniega la terminal, la lectura de ficheros fuera de la carpeta y las herramientas MCP (incluidos `segundo-cerebro`, `mcp-obsidian` y `markitdown`, que el usuario tiene configurados en agy). Solo queda la búsqueda web de Google, que el prompt permite a Argon para datos actuales (estadísticas, resultados, precios).
   - Si `~/.gemini/antigravity-cli/settings.json` tiene reglas `permissions.allow` (o no se puede leer), no se usa agy.
3. **Respaldo**: si agy no está, falla, se pasa de `DEEP_THINK_TIMEOUT_SECONDS`, devuelve una respuesta vacía o el prompt supera 120 KB, responde un proveedor API capaz propio (`DEEP_THINK_FALLBACK_MODEL` con cadena `DEEP_THINK_FALLBACK_MODELS`, `thinking_level="high"`, nunca Flash-Lite) con el mismo prompt y sin herramientas, informando en el pie del modelo real que respondió.

El prompt lleva el perfil y la memoria del vault, los 12 últimos mensajes y el dossier, todo enmascarado. La respuesta se añade a la conversación para poder seguir hablando de ella.

---

## 6. Open-Meteo (tiempo del Morning Briefing)

No es una herramienta del LLM: `proactivity/briefing_data.py` consulta `api.open-meteo.com` con `httpx` al preparar el briefing (ver `PROACTIVITY_ENGINE.md` §10).

- Sin clave ni cuenta. Solo se consulta si están definidas `WEATHER_LATITUDE` y `WEATHER_LONGITUDE`, que se envían redondeadas a 2 decimales.
- Pide 2 días de previsión, con un límite de 10 s. Alfred lo convierte en una línea por día con las horas de lluvia probable (≥ 50 %).
- El resultado entra en el prompt enmascarado y encapsulado como contenido externo. Si falla, el briefing sale sin el tiempo.

---

## 7. Datos del reloj: app «Alfred Salud» (Health Connect, ADR-019)

Tampoco es una herramienta del LLM. Zepp escribe los datos del reloj en Health Connect, que solo vive en el móvil. Una app Android propia, «Alfred Salud» (`android/`), los lee con permisos de solo lectura y los envía a Alfred por el Wi-Fi de casa, a las 07:30 y a las 22:00 hora local. Cada sincronización fija la siguiente a esa hora exacta (`setNextScheduleTimeOverride`), así los cambios de hora no la desplazan, y un error de Health Connect se reintenta en lugar de cerrar la app.

**Qué lee:**
- Todo, **solo lo que escribe Zepp** (`HealthReader.WATCH_APP`). Google Fit y Hevy también escriben pasos, pulso, sueño y entrenos, con otros cálculos y con la misma sesión repetida.
- Pasos, calorías activas y pulso (mínimo, medio y máximo), con los agregados por día de Health Connect filtrados por Zepp. Sin filtro, Health Connect suma los pasos del móvil en los tramos en que el reloj no registra nada, y el total supera al de las dos apps (el 14 de noviembre de 2026, 5.457 frente a los 4.189 de Zepp). Zepp solo apunta calorías activas durante los entrenos, así que `active_kcal` son las de los entrenos del día.
- Sueño, pulso en reposo, HRV y entrenos, como registros.
- Si cambia lo que lee, se sube `READ_VERSION` en `Sync.kt` y el siguiente envío repite los 30 días.

**Envío:** `POST https://<IP fija del portátil>:8790/health/v1`, con `Authorization: Bearer <HEALTH_WEBHOOK_TOKEN>` y el certificado de Alfred fijado en la app (ver `SECURITY.md` §9). Contrato v1:

```json
{
  "version": 1,
  "days": [
    {
      "date": "2026-11-14",
      "steps": 9840,
      "active_kcal": 412.4,
      "heart_rate": {"min": 48, "avg": 71.5, "max": 152},
      "resting_hr": [{"time": "2026-11-14T07:30:00+01:00", "bpm": 54}],
      "hrv": [{"time": "2026-11-14T03:00:00+01:00", "rmssd_ms": 46.2}],
      "sleep": [{"start": "2026-11-13T23:30:00+01:00", "end": "2026-11-14T07:00:00+01:00",
                 "stages": [{"stage": 5, "start": "…", "end": "…"}]}],
      "exercise": [{"type": 70, "start": "…", "end": "…"}]
    }
  ]
}
```

- Cada día es un día local del móvil: los agregados (`steps`, `active_kcal`, `heart_rate`) son los de Zepp en ese día. `resting_hr` y `hrv` van por la hora de cada registro, `sleep` por el día en que **termina** la sesión y `exercise` por el día en que empieza.
- `stage` es `SleepSessionRecord.STAGE_TYPE_*` y `type`, `ExerciseSessionRecord.EXERCISE_TYPE_*`. Nunca se envían títulos ni notas.
- Fechas con zona horaria, hasta 31 días por envío y sin días repetidos. Cualquier campo de más se rechaza.
- Cada día recibido sustituye al guardado: la app reenvía siempre desde dos días antes del último que llegó bien. Así, estar fuera de casa no hace perder datos y entra lo que Zepp pase a Health Connect con retraso.
- Respuestas: 200 `{"ok": true, "days": N, "records": {...}}`; 400 con `fields` (sin valores); 401, 403 y 413.

**Uso:** sirven para recomendaciones y para complementar los entrenos, no para listar cifras. El Morning Briefing da con ellas una recomendación breve para el día (`night_summary`); la revisión del domingo, recomendaciones para la semana, y la de Hevy cruza la semana con la carga del gimnasio (`week_summary`). En la conversación, el modelo las consulta con `health_summary` (§4.7). Ver `PROACTIVITY_ENGINE.md` §13.

---

## 8. RFEVB y OddsPapi (cuotas de la SM1, ADR-021)

Tampoco son herramientas del LLM: `proactivity/sm1_odds.py` los consulta con `httpx` desde el vigilante de cuotas de la SM1 (ver `PROACTIVITY_ENGINE.md` §14). Solo funciona con `ODDSPAPI_API_KEY`.

| Servicio | Endpoints | Para qué |
|---|---|---|
| API público de la RFEVB (`rfevb.fontventa.com/api/competiciones`) | `getJornadaActualGrupo`, `getJornadaProximaGrupo` y `getPartidosByJornada` del grupo `SM1_RFEVB_GROUP_ID` | Fecha y hora de los partidos de la jornada (peninsulares; en Canarias, la hora «en la Península») |
| OddsPapi v4 (`api.oddspapi.io`), plan gratuito | `account` (no gasta cuota), `odds-by-tournaments?bookmaker=…&tournamentIds=1480` y `fixtures` | Cuota restante, cuotas de cada casa en la SM1 y nombres de los partidos |

- Sin clave ni cuenta en la RFEVB. En OddsPapi la clave va como parámetro `apiKey`, que es la única forma que admite.
- OddsPapi exige una pausa de ~1 s entre dos peticiones seguidas al mismo endpoint (`RATE_LIMITED`, con `retryMs`): el vigilante espera 1,5 s entre casas y repite una vez si se lo pide.
- Una casa sin partidos en el torneo responde 404 `FIXTURE_NOT_FOUND` o una lista vacía, y cuenta como petición.
- La cuota de ganador del voleibol es el mercado `231` («Winner»), con los resultados `231` (local) y `232` (visitante). La ruta es `bookmakerOdds[casa].markets["231"].outcomes[...].players["0"].price`.
- `fixturePath` trae el enlace del partido en 1xBet (`1xbet.com/line/…`); en Winamax llega vacío.
- Nada de lo que devuelven llega al LLM: el código cuenta las cuotas y escribe el aviso.
- Pase del sábado (ADR-032): con `SM1_PREMATCH_DIR`, cada publicación deja una instantánea JSON (contrato v1) con las cuotas y los equipos; con `SM1_BOT_DIR`, Alfred ejecuta `main.py --pase-sabado` del bot del usuario y muestra su JSON validado. No gasta peticiones de más: usa lo que ya ha consultado el vigilante.

---

## 9. GitHub (CI y pull requests, ADR-036)

`proactivity/github_watch.py`, sin LLM y de solo lectura. No es una herramienta del modelo: solo la usa el vigilante `github_watch`.

- **Activación:** `GITHUB_TOKEN` en `.env`. Mejor un token «fine-grained» con Actions, Metadata y Pull requests en lectura sobre los repos que se quieran vigilar.
- **Repos:** los de `GITHUB_WATCH_REPOS` (`usuario/repo` separados por comas) o, si está vacío, los propios no archivados ni bifurcados con actividad en los últimos 30 días (máximo 30).
- **Peticiones:** por repo y revisión, `GET /repos/{repo}/actions/runs` y `GET /repos/{repo}/pulls`. Con 9 repos cada 30 minutos son unas 900 al día, lejos del límite de 5000 por hora.
- **Avisos:** CI fallido, CI recuperado y pull requests nuevos, con enlace a `github.com`. Un CI fallido añade el job y el paso que fallaron (`GET /repos/{repo}/actions/runs/{id}/jobs`, hasta 12 fallos por revisión). Un pull request abierto sin cambios en `GITHUB_STALE_PR_DAYS` días (7; 0 lo apaga, los borradores no cuentan) se avisa una vez por actualización.

## 10. Latido externo (ADR-036)

`system/deadman.py`. Un GET vacío a `DEADMAN_PING_URL` cada `DEADMAN_PING_INTERVAL_MINUTES` (5). Sirve cualquier servicio que avise cuando deja de recibir peticiones (Healthchecks.io, por ejemplo). Alfred no envía ningún dato: el servicio solo ve la IP pública y la hora.

## 11. stocks200WMA (medias de 200 semanas, ADR-037)

`finance/stocks200wma.py`. Lectura local y sin red de la base SQLite del bot del usuario (`STOCKS200WMA_DB_PATH`, ruta absoluta, sin enlaces simbólicos), abierta con `mode=ro`. Solo acepta el esquema v2 (`PRAGMA user_version = 2`): tablas `alertas`, `instantaneas` y `meta` (`vix_ultimo`, `yahoo_ok`, `cartera_ok`). La usan `stocks200wma_status`, el vigilante `stocks200wma_watch`, el informe de IBKR de los viernes y `/mercados`.

## 12. TMDB (watchlist en streaming, ADR-040)

`tools/streaming.py`. `GET /search/movie` y `GET /movie/{id}/watch/providers` contra `https://api.themoviedb.org/3`, con `Authorization: Bearer <TMDB_API_TOKEN>` (token de lectura de la API v4), sin redirecciones ni proxies del entorno, 8 s por petición, 6 en paralelo y 25 s en total. Los datos de plataformas son de JustWatch a través de TMDB; el pie lo indica.

## 13. Bot de apuestas: cierre de jornada (ADR-038)

`proactivity/sm1_close.py`. Los lunes a las `SM1_CLOSE_HOUR`, con `SM1_CLOSE_ENABLED`, Alfred ejecuta `main.py --cierre-jornada` del bot de `SM1_BOT_DIR` con el mismo entorno mínimo y límites que el pase del sábado, y valida su JSON (contrato v1 compartido con el bot). El bot solo consulta la RFEVB y BetExplorer; Alfred no hace red.
