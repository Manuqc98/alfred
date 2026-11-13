# Integraciones y Conexión con MCPs

Alfred no reinventa la rueda. Reutiliza al 100% las herramientas, APIs y bases de datos que ya tienes configuradas y validadas en tu entorno de trabajo mediante el **Model Context Protocol (MCP)**.

---

## 1. Servidores MCP Integrados

Alfred se conecta como cliente MCP mediante el protocolo oficial sobre transporte `stdio` a cuatro servidores locales:

```mermaid
graph LR
    Alfred[🧠 Alfred Core Client]
    
    subgraph MCPServers ["Servidores MCP Locales (stdio)"]
        SC["segundo-cerebro MCP (35 tools)"]
        OB["mcp-obsidian MCP (15 tools)"]
        MD["markitdown MCP (1 tool)"]
        TP["wiz-termo-pvpc MCP (7 tools)"]
        TR["tradeando MCP (3 tools)"]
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
    end
    
    Alfred <-->|stdio JSON-RPC| SC
    Alfred <-->|stdio JSON-RPC| OB
    Alfred <-->|stdio JSON-RPC| MD
    Alfred <-->|stdio JSON-RPC| TP
    Alfred <-->|stdio JSON-RPC| TR
    
    SC --> VaultDirect
    SC --> Hevy
    SC --> GCal
    SC --> Finance
    SC --> Books
    OB --> VaultREST
    TP -->|HTTP| Termo
    TR -->|lectura| TradeState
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
    }
  }
}
```

> **Nota de Seguridad:** Las variables de entorno con secretos (`OBSIDIAN_API_KEY`, tokens) se inyectan en tiempo de ejecución desde el archivo `.env` de Alfred, manteniendo `mcp_servers.json` libre de secretos estáticos.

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
- `vault_search(query, tag, folder)`: 🟢 Búsqueda de texto y etiquetas en el Vault.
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
- `hevy_exercise_progression(exercise_query, limit)`: 🟢 Historial de cargas y repeticiones de un ejercicio.
- `hevy_get_folders()` / `hevy_list_routines()` / `hevy_search_exercises(query, limit=15, custom_only=False)`: 🟢 Catálogo de carpetas, rutinas (con sus series planificadas) y ejercicios oficiales o personalizados.
- `hevy_check_new_workouts()`: 🟢 Comprueba en la API de Hevy si existen entrenos posteriores al último registrado en SQLite sin realizar escrituras. Ya no lo usa ninguna tarea automática.
- **Revisión de los viernes (sin LLM salvo el repaso)**: `hevy_sync_incremental`, `hevy_get_folders`, `hevy_list_routines` y `hevy_query_sql`. Después `hevy_delete_routine` y `hevy_delete_folder` sobre las rutinas y carpetas «Semana …» (ADR-017).
- `hevy_sync_incremental(limit=15)` *(Nueva)*: 🟢 Sincroniza entrenamientos e incrementa el contador `pending_dashboards_count` en la tabla `sync_metadata`. Solo regenera dashboards Markdown si el contador alcanza 10.
- `hevy_regenerate_dashboards()` *(Nueva)*: 🟢 Regeneración manual inmediata de dashboards Markdown en Obsidian y puesta a cero del contador.
- `hevy_sync(limit)` / `hevy_sync_csv(csv_path)`: 🟢 Sincronizaciones completas directas.
- `hevy_create_folder(title)`: 🟢 Crea una carpeta de rutinas en Hevy.
- `hevy_create_routine(...)` / `hevy_update_routine(...)`: 🟢 Crea o actualiza una plantilla de entrenamiento en Hevy.
- `hevy_delete_routine(routine_id)` / `hevy_delete_folder(folder_id)`: 🟢 Borra una rutina o carpeta sin confirmación, solo en la conversación (vetadas en tareas de fondo).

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
- Sin envío, borradores, etiquetado ni borrado (el scope no lo permite). Activación: habilitar la Gmail API en el proyecto de Google Cloud y reautorizar con `setup_gcal_oauth.py`.

### 4.4. Finanzas e Inversiones
- `finance_get_summary()`: 🟢 Resumen patrimonial consolidado (posiciones de inversión, cuentas bancarias y efectivo).
- `finance_list_positions()`: 🟢 Desglose de posiciones actuales con ticker, ISIN, títulos y valor de mercado.
- `finance_sync(force=False)`: 🟢 Procesa extractos y documentos financieros locales en la carpeta configurada y actualiza `finance.sqlite`.
- `broker_live_sync()`: 🟢 Sincroniza la cartera en directo y efectivo de la plataforma de inversión asociada.
- `broker_sync()`: 🟢 Descarga el último extracto de actividad oficial del broker configurado.
- `openbanking_sync()`: 🟢 Sincroniza cuentas bancarias corrientes mediante PSD2 / Open Banking.
- `broker_live_login(code, phone_no, pin)`: 🔴 **Bloqueado** (flujo de autenticación 2FA fuera de prompts).
- `broker_configure(token, query_id)`: 🔴 **Bloqueado** (gestión de credenciales de broker fuera de prompts).
- **Llamadas automáticas, sin LLM** (`finance/update.py`):
  - `broker_sync` cada viernes a las 15:00 (`ibkr_weekly`). El informe se calcula leyendo `IBKR_FlexStatement_Live.csv` de `FINANCE_EXTRACTS_DIR`: `CostBasisMoney` y `FifoPnlUnrealized`, que `finance.sqlite` no guarda.
  - `finance_sync`, `broker_sync`, `openbanking_sync` y `finance_get_summary` desde el botón «📊 Actualizar patrimonio».

### 4.5. Lectura, Cine y Conversión
- `books_search(query, limit)` / `books_get_summary()`: 🟢 Consulta de biblioteca personal y listas de lectura.
- `books_sync()`: 🟢 Sincronización de lecturas y regeneración de `Biblioteca.md`.
- `letterboxd_search(query)` / `letterboxd_get_summary()`: 🟢 Consulta de películas vistas y valoraciones.
- `letterboxd_sync()`: 🟢 Sincronización de historial cinematográfico.
- `markitdown.convert_to_markdown(source)`: 🟡 Conversión de documentos (PDF, DOCX, XLSX, audio) a Markdown limpio.

### 4.6. Búsqueda y Navegación Web en Internet (`web_search`, `web_browse`)
- `web_search(query, max_results=5)`: 🟢 Búsqueda en tiempo real en la web mediante DuckDuckGo / DDGS. Obtiene títulos, snippets y enlaces de fuentes públicas (GitHub, documentación de APIs, especificaciones técnicas, noticias, tiendas), sin requerir API keys de pago ni consumir cuotas externas.
- `web_browse(url, selector=None, max_chars=4000)`: 🟢 Navegación real con Chromium headless mediante Playwright. Renderiza JavaScript y aplicaciones SPA, elimina etiquetas superfluas (scripts, estilos, SVG, nav, footer) y convierte el bloque principal (o el selector CSS indicado) en Markdown limpio y estructurado. Permite a Alfred leer y analizar el contenido completo de cualquier página web.


### 4.7. Herramientas internas de Alfred (no MCP)
- `schedule_create(title, when, message?, prompt?)` / `schedule_list()` / `schedule_cancel(id)`: 🟢 Recordatorios y tareas programadas (ver `PROACTIVITY_ENGINE.md`).
- `memory_add` / `memory_replace` / `memory_remove(file, …)`: 🟢 Memoria a largo plazo en `USER.md` / `MEMORY.md` del vault.
- `conversation_search(query, limit)`: 🟢 Búsqueda FTS5 en todas las conversaciones (incluidas las archivadas).
- `vault_append(text, note?)`: 🟢 Añade al inbox o a notas de captura sin sobrescribir.

### 4.8. Termo y lavadora (`wiz-termo-pvpc`)
Proyecto aparte, en `~/reposPersonales/wiz-termo-pvpc` (ver su `README.md` y `SPEC.md`):
- Un demonio `systemd --user` enciende el termo, con un enchufe WiZ, en las horas más baratas del PVPC.
- El servidor MCP solo traduce sus herramientas a la API HTTP local del demonio (`WIZ_TERMO_API_URL`, por defecto `http://127.0.0.1:8787`).
- El termo funciona igual con Alfred parado.

- `termo_plan(fecha?)`: 🟢 Ventanas de hoy y mañana, coste frente al horario fijo, ahorro de 30 días y reservas de lavadora. El Morning Briefing lo precarga con el plan de hoy.
- `termo_estado(desde_alerta?)`: 🟢 Enchufe, modo, incidencias y alertas. Lo usa también el vigilante del termo (`PROACTIVITY_ENGINE.md` §8).
- `pvpc_precios(fecha?)`: 🟢 Precios por hora de hoy y de mañana (se publican hacia las 20:15). El Morning Briefing lo precarga y lo resume en código: media, 6 horas más baratas y 4 más caras.
- `lavadora_mejor_inicio(duracion_min, temperatura_c, fin_max?, fin_min?)`: 🟢 Horas de inicio diferido que hay que programar en la lavadora, sin que salte el ICP con el termo. Devuelve una `instruccion` lista para el usuario y avisos (p. ej. no usar el horno mientras coinciden).
- `lavadora_reservar(inicio, duracion_min, temperatura_c?)` / `lavadora_cancelar(id)`: 🟢 Guardan o anulan la franja de la lavadora una vez programada.
- `termo_modo(modo, hasta?, minutos?)`: 🟡 `auto`, `on`, `off` (vacaciones) o `boost`. Actúa sobre un aparato de la casa, así que pide confirmación.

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

No es un servidor MCP ni una herramienta del LLM: es un segundo modelo al que Alfred consulta cuando el usuario escribe `/pensar <pregunta>` (`agent/deep_think.py`, ADR-015).

1. **Dossier**: Flash-Lite, con las lecturas de `DEEP_GATHER_TOOLS` (vault, Hevy, agenda, tareas, Gmail, finanzas, libros, cine, web y conversaciones), busca lo que pide la pregunta.
   - Si alude a algo anterior, lo busca a la vez en conversaciones pasadas, el vault y el correo.
   - Alfred lee **completos** (hasta 30.000 caracteres, `max_chars` y límite de salida ampliados) los 2 hilos de correo más relevantes: los que abrió el modelo, cortados a 8.000 por la herramienta, o si no, los primeros que encontró `gmail_search`. Lo hace sin LLM (`collect_tool_context`) y los pone al principio del dossier.
   - Pasa por el Permission Gate y la redacción de siempre.
   - El dossier son los **resultados de las herramientas tal cual** (`AgentOrchestrator.run_research`), hasta 60.000 caracteres; si el prompt no cabe en el argumento de agy (120 KB), el dossier se recorta en vez de pasar a la API. No se pide un resumen al modelo pequeño: pierde detalles y, en noviembre de 2026, cerró con `[SILENT]` tras leer el correo correcto y el dossier se perdió.
2. **Respuesta**: `AntigravityClient` (`llm/antigravity.py`) lanza `agy -p <prompt> --model DEEP_THINK_MODEL --output-format json --sandbox --disable-slash-commands`:
   - Desde una carpeta temporal vacía que se borra al terminar.
   - Con un entorno mínimo (`HOME`, `PATH`, idioma y XDG): sin las variables del `.env` de Alfred.
   - **Nunca** con `--dangerously-skip-permissions`. En modo headless agy deniega la terminal, la lectura de ficheros fuera de la carpeta y las herramientas MCP (incluidos `segundo-cerebro`, `mcp-obsidian` y `markitdown`, que el usuario tiene configurados en agy). Solo queda la búsqueda web de Google, que el prompt permite a Argon para datos actuales (estadísticas, resultados, precios).
   - Si `~/.gemini/antigravity-cli/settings.json` tiene reglas `permissions.allow` (o no se puede leer), no se usa agy.
3. **Respaldo**: si agy no está, falla, se pasa de `DEEP_THINK_TIMEOUT_SECONDS`, devuelve una respuesta vacía o el prompt supera 120 KB, responde la API de Gemini (`LLM_MODEL`) con el mismo prompt y sin herramientas.

El prompt lleva el perfil y la memoria del vault, los 12 últimos mensajes y el dossier, todo enmascarado. La respuesta se añade a la conversación para poder seguir hablando de ella.

---

## 6. Open-Meteo (tiempo del Morning Briefing)

No es una herramienta del LLM: `proactivity/briefing_data.py` consulta `api.open-meteo.com` con `httpx` al preparar el briefing (ver `PROACTIVITY_ENGINE.md` §10).

- Sin clave ni cuenta. Solo se consulta si están definidas `WEATHER_LATITUDE` y `WEATHER_LONGITUDE`, que se envían redondeadas a 2 decimales.
- Pide 2 días de previsión, con un límite de 10 s. Alfred lo convierte en una línea por día con las horas de lluvia probable (≥ 50 %).
- El resultado entra en el prompt enmascarado y encapsulado como contenido externo. Si falla, el briefing sale sin el tiempo.
