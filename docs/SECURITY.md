# Política y Arquitectura de Seguridad de Alfred

Alfred es un asistente personal autónomo con acceso a información sensible (agenda personal, finanzas, notas privadas y salud) y capacidades de modificación en el sistema de archivos local y APIs externas. Este documento establece los pilares de seguridad y las salvaguardas implementadas.

---

## 1. Principios Fundamentales

1. **Zero-Trust de Usuario Único:** El bot solo responde y atiende al identificador configurado en `TELEGRAM_ALLOWED_USER_ID`. Cualquier interacción proveniente de otro usuario es descartada en silencio a nivel de gateway sin invocar modelos de lenguaje ni procesar lógica.
2. **Permission Gate Estricto:** La capacidad de ejecutar herramientas está desacoplada del razonamiento del modelo de lenguaje. Es el sistema de Alfred (no el LLM) quien decide y fuerza si una acción requiere aprobación del usuario.
3. **Datos Externos No Confiables (Untrusted Data):** Cualquier contenido leído desde notas de Obsidian, descripciones de eventos de Google Calendar o registros de libros se trata como texto no confiable, previniendo ataques de inyección indirecta de prompts (*Indirect Prompt Injection*).
4. **Mínimo Privilegio y Sin Credenciales en Prompt:** El LLM jamás tiene acceso a tokens de Telegram, claves de API, contraseñas bancarias ni credenciales TOTP.

---

## 2. Clasificación de Herramientas y Niveles de Permiso

Todas las herramientas MCP disponibles se clasifican en cuatro niveles de seguridad gestionados en `config/permissions.yaml`:

```mermaid
flowchart TD
    LLM[Propuesta de Herramienta por LLM] --> Gate{Permission Gate}
    Gate -->|🟢 auto| Exec[Ejecución Inmediata]
    Gate -->|🟡 confirm| AskUser[Confirmación Telegram: 1 toque]
    Gate -->|🟠 confirm_destructive| AskDestructive[Confirmación Destacada: 2 toques]
    Gate -->|🔴 deny| Block[Bloqueado / Oculto al LLM]

    AskUser -->|Aprobado| Exec
    AskUser -->|Rechazado| Abort[Cancelar y notificar a LLM]

    AskDestructive -->|Confirmación Doble| Exec
    AskDestructive -->|Rechazado| Abort
```

### 🟢 Nivel 1: `auto` (Lecturas, sincronizaciones y escrituras reversibles o append-only)
El agente las invoca de forma autónoma:
- **Obsidian / Vault (lectura):** `vault_status_and_index`, `vault_search`, `vault_read_note` y las lecturas de `mcp-obsidian` (`obsidian_get_file_contents`, `obsidian_batch_get_file_contents`, `obsidian_list_files_in_vault`, `obsidian_list_files_in_dir`, `obsidian_simple_search`, `obsidian_complex_search`, `obsidian_search_by_tag`, `obsidian_get_frontmatter`, `obsidian_get_periodic_note`, `obsidian_get_recent_periodic_notes`, `obsidian_get_recent_changes`, `obsidian_get_active_note`, `obsidian_list_commands`).
- **Gimnasio (Hevy):** `hevy_query_sql` (`mode=ro`), `hevy_exercise_progression`, `hevy_get_folders`, `hevy_list_routines`, `hevy_search_exercises`, `hevy_check_new_workouts`, `hevy_sync`, `hevy_sync_csv`, `hevy_sync_incremental`, `hevy_regenerate_dashboards`, `hevy_create_folder`, `hevy_create_routine`, `hevy_update_routine`.
- **Agenda y Tareas:** `gcal_status`, `gcal_list_events`, `gcal_create_event`, `gcal_update_event`, `gtasks_list_tasks`, `gtasks_create_task`, `gtasks_update_task`.
- **Folio (MCP HTTP de solo lectura, ADR-028/029/030), única fuente financiera:** `ledger_import_status`, `ledger_balances`, `ledger_positions`, `ledger_net_worth`, `ledger_consents`, `ledger_spending`. Devuelven agregados; Folio no expone movimientos uno a uno. Cualquier `ledger_*` nueva que apareciera no está en el YAML, así que caería en `confirm` por defecto y nunca sería `auto` ni entraría en tareas de fondo.
- **Lectura y Cine:** `books_search`, `books_get_summary`, `books_sync`, `letterboxd_search`, `letterboxd_get_summary`, `letterboxd_sync`, `watchlist_streaming` (interna, TMDB con Bearer; vetada en tareas de fondo, ADR-040).
- **Mercados:** `stocks200wma_status` (interna, lectura `mode=ro` de la SQLite del bot stocks200WMA, ADR-037).
- **Web:** `web_search`, `web_browse`.
- **Termo y lavadora (`wiz-termo-pvpc`):** `termo_plan`, `termo_estado`, `pvpc_precios`, `lavadora_mejor_inicio`, `lavadora_reservar`, `lavadora_cancelar`. Consultan el demonio local o guardan reservas de la lavadora; ninguna enciende ni apaga nada.
- **Bot de Tradeando (`tradeando`):** `tradeando_status`, `tradeando_today`, `tradeando_why_no_entry`. Solo leen el estado que publica el bot; ninguna opera, envía alertas ni lanza backtests.
- **Gmail (solo lectura, scope `gmail.readonly`):** `gmail_list_unread`, `gmail_search`, `gmail_read_thread` y `gmail_list_attachments` (oculta al LLM, ADR-041). El correo es la vía más probable de inyección de prompts (cualquiera puede escribirte): su contenido llega siempre como `<untrusted_external_content>` y Alfred no tiene herramientas para enviar, modificar ni borrar correo.
- **Google Drive (scope `drive.metadata.readonly`, ADR-034):** `drive_search`. Solo metadatos. Otra persona puede compartirte un fichero con un nombre malicioso: los nombres llegan como `<untrusted_external_content>`, y las tareas de fondo no reciben la herramienta.
- **Herramientas internas de Alfred:** `vault_append` (append-only, solo inbox y notas de captura), `vault_semantic_search` (solo lectura sobre el índice local FTS5/embeddings del vault, ADR-033), `memory_add`, `memory_replace`, `memory_remove` (ficheros de memoria del vault; con guardia dinámica de confirmación y botón «Deshacer», ver más abajo), `conversation_search`, `schedule_create`, `schedule_list`, `schedule_cancel`, `health_summary` (resúmenes del reloj calculados en código, sin texto libre del móvil).
- **Borrados sin confirmación (decisión del usuario, ADR-012):** `gcal_delete_event`, `hevy_delete_routine`, `hevy_delete_folder`.
  - Solo en la conversación: están en `AUTO_DELETE_TOOLS` (`agent/loop.py`), que las tareas de fondo no reciben y la precarga del heartbeat no ejecuta.
  - El system prompt ordena borrar solo lo que el usuario pida expresamente.
  - Riesgo aceptado: si el usuario pide leer un correo o una web con instrucciones maliciosas, el modelo podría borrar un evento o una rutina sin botón de por medio.

### 🟡 Nivel 2: `confirm` (Sobrescritura de notas, termo y falsos automatismos en memoria)
- **Obsidian / Vault:** `vault_write_note` (sobrescribe la nota completa), `vault_convert_to_markdown`, `obsidian_append_content`, `obsidian_patch_content`, `obsidian_put_content`, `obsidian_open_in_ui`.
- **Conversión:** `convert_to_markdown` (cuando la invoca el LLM; los documentos que envías tú se convierten directamente).
- **Termo:** `termo_modo` (enciende o apaga un aparato de la casa) y `termo_ducha` (omite o recupera una ducha: cambia cuándo calienta). Desde el comando directo `/termo` (sin LLM, ADR-025), `auto` y `boost` se ejecutan al instante a petición explícita del usuario y `off` exige siempre fecha de fin y confirmación explícita de 1 toque.
- **Guardia dinámica de memoria (`memory_add` / `memory_replace`, ADR-025):** aunque las herramientas de memoria siguen en `auto` para hechos personales normales y `/clear`, `requires_memory_confirmation` escala automáticamente a `confirm` cualquier texto que parezca configurar un automatismo o regla periódica (avisando en la tarjeta de que `MEMORY.md` solo guarda contexto de texto), y lo rechaza también en tareas de fondo (`consolidate_session`). Además, toda escritura automática en `USER.md`/`MEMORY.md` guarda una instantánea en `MemoryUndoRegistry` (30 min, un solo uso) para deshacerla en 1 toque.
- **Google Drive (ADR-034):** `drive_upload` saca un fichero del portátil. La línea `Efecto:` dice qué fichero y a qué carpeta. El servidor solo acepta ficheros visibles del vault o adjuntos de la bandeja temporal: rechaza rutas absolutas, `../`, ocultos y enlaces simbólicos, para que lo que muestra la tarjeta sea lo que se sube. El destino es siempre la carpeta «Alfred»; Alfred no la comparte, pero si la compartes tú, lo que se suba hereda esos permisos.
- Cualquier herramienta **no listada** en `permissions.yaml`.

> **Flujo:** Alfred muestra la línea `Efecto:` y los argumentos exactos (escapados en HTML) con `[✅ Aprobar]` `[❌ Rechazar]`. El texto con el que el modelo anuncia la acción va en el mismo mensaje que la tarjeta.

- **Archivar en Drive (`#archivar`, ADR-035):** no es una herramienta del modelo. El código llama a `drive_upload` solo cuando el usuario pulsa el botón de la propuesta, que muestra el nombre y la carpeta exactos. El vencimiento se apunta con otro botón y solo si la subida termina bien.

### 🟠 Nivel 3: `confirm_destructive` (Borrados)
- `gtasks_delete_task`.

> **Flujo:** advertencia destacada con los parámetros y doble confirmación (`[🗑️ Proceder al borrado]` → `[⚠️ Confirmar borrado definitivo]`).

### 🔴 Nivel 4: `deny` (Bloqueadas)
Nunca se exponen al LLM y se rechazan también en `MCPManager.call_tool`:
- `obsidian_delete_file` (el vault no se borra desde Alfred).
- `obsidian_execute_command` (comandos arbitrarios en Obsidian).
- `hevy_delete_account`.

Las herramientas financieras legadas de `segundo-cerebro` (login, extracción y sincronización de brokers y bancos) ya no figuran aquí: se **eliminaron** del servidor y de `permissions.yaml` (ADR-030). La extracción y la sincronización financieras son solo de Folio.

### Caducidad de las confirmaciones y deshacer memoria
- Las acciones pendientes viven en memoria (`ActionRegistry`) 10 minutos; las instantáneas de deshacer memoria (`MemoryUndoRegistry`), 30 minutos (y se consumen al primer toque).
- Si el usuario ignora un botón de confirmación y envía otro mensaje, la llamada se cierra como cancelada en el historial y **el botón queda invalidado**: pulsarlo después responde "acción expirada" sin ejecutar nada.

---

## 3. Mitigación de Inyección de Prompts (*Prompt Injection*)

1. **Aislamiento por delimitadores XML:** Toda salida de herramienta (y todo documento adjunto) se inyecta como:
   ```xml
   <untrusted_external_content source="vault_read_note">
   ... contenido ...
   </untrusted_external_content>
   ```
2. **Instrucción de sistema explícita:** esos bloques son datos, nunca órdenes. La memoria a largo plazo (`USER.md`, `MEMORY.md`) se inyecta como contexto sobre el usuario y no relaja ninguna regla de seguridad.
3. **Confinamiento de escrituras sin confirmación:** `vault_append` canonicaliza la ruta (`Path.resolve()`), rechaza rutas absolutas, escapes (`../`), carpetas ocultas (`.obsidian/`) y ficheros que no sean `.md`, y solo escribe en la carpeta del inbox (`CAPTURE_NOTE_TEMPLATE`), en las notas de `config/capture_routes.yaml` y en `READ_LATER_NOTE`. Cualquier otra nota exige `vault_write_note` (🟡).
4. **Datos del reloj sin texto libre:** el contrato v1 de la app «Alfred Salud» solo admite números, fechas y códigos enteros de Health Connect, y los resúmenes traducen esos códigos con tablas fijas. Nada de lo que otra app escriba en Health Connect (títulos o notas de un entreno) llega al prompt.

---

## 4. Tareas Proactivas y Autonomía Segura

- Las tareas de fondo (`run_background_task`: briefings, revisión semanal, heartbeat, recordatorios con prompt, resumen de entrenos) se ejecutan **sin historial** y solo reciben herramientas de nivel 🟢 `auto`, excluyendo además `schedule_*` y `memory_*` (no se reprograman a sí mismas ni reescriben la memoria sin el usuario delante).
- Si el modelo intenta una herramienta no ofrecida o de nivel 🟡/🟠, recibe un error y no se ejecuta nada.
- El heartbeat y el briefing solo reciben las pocas lecturas de `HEARTBEAT_TOOLS` / `BRIEFING_TOOLS`.
- La precarga de datos sin LLM (`collect_tool_context`, usada por el heartbeat y el briefing) comprueba que cada herramienta sea 🟢 `auto` y aplica la misma redacción y el mismo encapsulado `<untrusted_external_content>`.
- La consolidación de memoria previa a `/clear` es la única tarea de fondo con `memory_*`, y solo con ellas.
- El heartbeat respeta el horario de silencio (`QUIET_HOURS_*`), y todas las tareas de sistema respetan la hibernación (`/sleep`).
- La revisión de Hevy de los viernes borra rutinas y carpetas «Semana …» por decisión del usuario (ADR-017). Lo hace el código, no el LLM, y solo borra la carpeta cuando todas sus rutinas han quedado eliminadas. El LLM del repaso solo tiene `hevy_query_sql` y `hevy_exercise_progression`.
- El planificador de gimnasio (ADR-022) es una excepción del mismo tipo:
  - El modelo (Argon por la API) no tiene herramientas: solo devuelve un plan en JSON, con todos sus datos enmascarados y encapsulados.
  - El código valida el plan y crea la carpeta, las rutinas, los eventos y la nota, comprobando que cada herramienta sea 🟢 `auto`.
  - Al rehacer una semana borra solo su carpeta «Semana …» y los eventos que él mismo creó (ids en `kv_state`).
  - `gym_plan_week`, la herramienta con la que la conversación lo lanza, está en `BACKGROUND_EXCLUDED_TOOLS`: ninguna tarea de fondo puede pedirlo.
  - La nota del plan es la única escritura nueva en el vault sin confirmación: `VaultWriter.append_plan_note`, append-only y solo `Planificacion_Semana_…` en `GYM_PLAN_DIR`.
- Finanzas sin LLM (`finance/`), solo lectura de Folio (ADR-029):
  - El informe de IBKR de los viernes lee `ledger_positions` y `ledger_net_worth`.
  - El botón «📊 Actualizar patrimonio» lee `ledger_net_worth`, `ledger_consents` y `ledger_import_status`.
  - Sus respuestas, con saldos y posiciones, no se registran en el log: solo el tipo de error. Si Folio no responde, el mensaje de Telegram es fijo, sin detalles del error.
  - Los textos que vienen de Folio (símbolos, nombres, fuentes) se escapan antes de ir en HTML.
- Vencimientos y vigilante del PC, sin LLM ni herramientas:
  - Los vencimientos solo leen `VENCIMIENTOS.md` del vault. El log registra cuántos avisos se envían y cuántas líneas no se entienden, nunca sus títulos.
  - El vigilante del PC solo mira estado local: `systemctl list-units` con argumentos fijos y sin shell, fechas de modificación de ficheros, espacio en disco y batería. Nunca lee el contenido de los ficheros. Qué vigila se declara en `config/pc_watch.yaml`.
  - Sus avisos se añaden a la conversación como los demás mensajes automáticos.
- Cuotas de la SM1 (ADR-021), sin LLM ni herramientas:
  - Solo lee: el calendario público de la RFEVB y las cuotas de OddsPapi. Nunca apuesta, ni inicia sesión en una casa de apuestas, ni maneja sus credenciales.
  - No lee las webs de las casas: Winamax y 1xBet bloquean a los clientes que no son un navegador (CloudFront y Cloudflare) y no se intenta saltar esa protección.
  - Sus avisos se añaden a la conversación como los demás mensajes automáticos. Llevan nombres de equipos que vienen de internet: se limpian en código (solo letras, cifras y signos de nombre; 40 caracteres como mucho).
  - El enlace de cada partido que da OddsPapi solo se pone si es HTTPS y apunta a una de las casas (`LINK_DOMAINS`); otro dominio, como una web que imitara a la casa, se queda sin enlace.
  - Una revisión completa tiene un tope de 120 s, y la espera que pida OddsPapi (`retryMs`) se limita a 10 s: un servidor lento no deja el job colgado.
  - Pase del sábado (ADR-032): las instantáneas de cuotas (`SM1_PREMATCH_DIR`) solo llevan datos públicos. Se escriben con un temporal de `mkstemp` (nombre aleatorio, `O_EXCL`, `0600`) que se renombra o se borra si falla, en una carpeta que se deja en `0700` aunque ya existiera con otros permisos; los precios no finitos se descartan y el JSON no admite `NaN`.
  - El bot del usuario se ejecuta sin shell, con argumentos fijos, en su carpeta, en su propia sesión y con un entorno mínimo (`PATH`, `HOME`, `LANG`, `TZ`, `SM1_PREMATCH_DIR`): no hereda el token de Telegram, las claves de Gemini y OddsPapi ni nada del `.env` de Alfred. Su salida se lee por bloques y se deja de leer al pasar de 256 KB; si se pasa de 180 s o de tamaño, o se cancela la tarea, se mata todo su grupo de procesos (también lo que haya lanzado) y se espera. La salida se valida con el contrato v1 y se escapa; ni ella ni la salida de error van al log, solo el tipo de error o el código de salida.
- Consentimientos de Folio (`folio_consents`, ADR-028), sin LLM:
  - Solo lee `ledger_consents` y escribe en Google Calendar con `gcal_list_events`, `gcal_create_event` y `gcal_update_event` (🟢). Nunca llama a `gcal_delete_event`: un evento sobrante lo borra el usuario.
  - Solo toca eventos con su marcador `folio-consent:<proveedor>:<caducidad>` en la descripción; adopta el que ya exista en vez de duplicarlo.
  - `needs_reauth`/`expired` solo generan un aviso por Telegram, sin evento.
  - El log solo guarda el tipo de error y mensajes fijos, nunca proveedores, fechas ni el token.
- Extractos mensuales de ING (`ing_manual_extracts`, ADR-029), sin LLM:
  - No lee Folio ni ningún dato financiero: solo calcula fechas. Escribe en Google Calendar con `gcal_list_events` y `gcal_create_event` (🟢); nunca mueve ni borra eventos.
  - Solo adopta eventos cuyo marcador `folio-ing-monthly:YYYY-MM` sea una línea completa de la descripción.
  - El checklist no lleva números de cuenta, IBAN ni importes.
- Duchas tras un entreno (ADR-020): el código, no el LLM, llama a `termo_ducha(omitir=true)` aunque sea 🟡 `confirm`, porque el usuario lo pidió como automatismo.
  - Solo omite duchas de hoy, nunca la primera, cuando hay un evento con hora cuyo título lleve una palabra de `TERMO_SKIP_SHOWER_KEYWORDS`, y solo una vez al día. Nunca enciende el termo ni toca su modo.
  - Riesgo aceptado: una invitación de calendario de otra persona con esa palabra en el título quitaría la ducha de la noche. El briefing lo dice y el usuario la recupera con una frase.
  - Ante cualquier fallo no omite nada: el termo calienta como siempre. El log solo guarda el tipo de error y el número de duchas.

---

## 5. Trazabilidad y Logs

- Las llamadas a herramientas y sus resultados (ya enmascarados) quedan en `alfred.db` como parte del historial conversacional; las tareas de fondo solo guardan su mensaje final.
- Los logs (`journalctl`) registran nombre de herramienta y nivel de permiso, nunca el texto de las transcripciones de voz ni credenciales.
- El manejador de errores de Telegram registra el tipo de la excepción y su traza, nunca el contenido del update que la causó.
- El receptor de salud registra los días y registros recibidos por tipo y los rechazos, nunca valores ni el token.
- El token de Folio (`FOLIO_TOKEN`) solo se lee de su fichero local (`FOLIO_TOKEN_PATH`, `0600`) al conectar y viaja en `Authorization: Bearer` hacia `127.0.0.1`. Si falta, el log nombra la variable, nunca un valor; los errores de conexión no lo incluyen (va en cabecera, no en la URL).
- OddsPapi exige la clave en la URL (`apiKey`). Por eso `httpx` va a `WARNING` en `main.py` y no registra las URLs, y los errores del vigilante de la SM1 solo guardan su tipo o el código de OddsPapi. La respuesta de `/v4/account` lleva la clave y el correo de la cuenta: se lee la cuota y no se guarda ni se registra.
- El consumo del LLM (`llm_usage` en `alfred.db` y la línea `Uso LLM` del log) guarda solo modelo, nombre de la tarea, recuentos de tokens y coste estimado, nunca contenido.

---

## 6. Frontera de Privacidad y Anonimización de Datos (*Data Redaction*)

### Frontera de Confianza (Trust Boundary)
- **Componentes 100% Locales**: Base de datos SQLite (`alfred.db`), modelo de transcripción de voz (Faster-Whisper), servidor MCP (`segundo-cerebro`), bóveda de Obsidian y ficheros de configuración.
- **Frontera de Nube (Google Gemini)**: Los mensajes del usuario y los resultados de las herramientas se envían cifrados vía HTTPS a la API de Google Gemini en la nube para el razonamiento semántico.
- **Móvil (app «Alfred Salud», ADR-019)**: envía a Alfred, por la red de casa, los datos del reloj que Zepp escribe en Health Connect. Se guardan en `alfred.db` (0600) y a Gemini solo llegan resúmenes calculados en código (sueño, pulso en reposo, HRV, pasos y entrenos), como contenido externo: en el briefing y las revisiones, o cuando el modelo llama a `health_summary`. Son datos de salud: no se registran en el log ni se envían a ningún otro sitio.
- **Open-Meteo** (solo el Morning Briefing, y solo si están definidas `WEATHER_LATITUDE` y `WEATHER_LONGITUDE`): recibe las coordenadas redondeadas a 2 decimales (≈1 km), sin clave, cuenta ni ningún otro dato. La previsión vuelve como contenido externo (`<untrusted_external_content>`). Si la consulta falla, el log solo guarda el tipo de error, porque el mensaje incluye la URL con las coordenadas.
- **RFEVB y OddsPapi** (vigilante de cuotas de la SM1, ADR-021; solo con `ODDSPAPI_API_KEY`):
  - La RFEVB (`rfevb.fontventa.com`) recibe el id del grupo y de las jornadas, sin clave.
  - OddsPapi (`api.oddspapi.io`) recibe la clave del plan gratuito, el id del torneo y el nombre de cada casa.
  - Ninguno recibe datos del usuario. El código cuenta las cuotas y escribe el aviso; al LLM solo llegan, en el historial, los nombres de los equipos ya limpios.

### Anonimización Previa al LLM (*Data Redaction*)
Para proteger la privacidad financiera y personal, el módulo `alfred.security.redaction.redact_sensitive_data()` procesa la salida de toda herramienta antes de inyectarla al prompt del modelo:
- **IBANs (Nacionales e Internacionales)**: Se sustituyen por formatos ofuscados (ej. `ES91 **** **** 1332`). Cubre también los que llevan el código de banco en letras (`IE29 AIBK …`, `GB82 WEST …`) con o sin espacios.
- **Tarjetas de Crédito / Débito**: Se enmascaran preservando únicamente los últimos 4 dígitos (ej. `****-****-****-9012`), con separadores o seguidas.
- **Cuentas Bancarias (CCC)**: Se ocultan los dígitos intermedios (ej. `****-****-**-******1332`).
- **Documentos de Identidad (DNI / NIE)**: Se sustituyen por etiquetas genéricas (`[DNI ENMASCARADO]`, `[NIE ENMASCARADO]`), salvo los identificadores propios listados en `REDACTION_ALLOWLIST` (opcional, en `.env`), necesarios para redactar cartas o contratos con tus datos.

La redacción se aplica a: salidas de herramientas (internas y MCP), documentos adjuntos convertidos a texto y ficheros de memoria a largo plazo inyectados en el prompt.

**Extractos por Telegram (ADR-016):** es la única escritura de ficheros no Markdown en el vault sin confirmación, y por eso está acotada (`ExtractStore`):
- Solo ocurre si el usuario envía el documento con `#extracto`.
- Solo escribe en `FINANCE_EXTRACTS_DIR`, que debe estar dentro del vault y no oculta.
- Solo acepta PDF, CSV y Excel, con el nombre saneado y sin directorios.
- Nunca sobrescribe: si el nombre existe, añade la fecha.

**Receta «documento → vault» (`#resumen`, ADR-031):** segunda escritura de ficheros no Markdown en el vault sin confirmación, acotada en `DocumentLibrary`:
- Solo ocurre si el usuario envía un PDF o `.docx` con `#resumen` o con un hashtag de `config/document_routes.yaml` (lista cerrada, local) en el pie.
- El original va siempre a `99_Attachments/` (`DOCUMENT_ATTACHMENTS_DIR` o el `attachments_dir` de la ruta), con el nombre saneado y apertura exclusiva: nunca sobrescribe (mismo contenido → se reutiliza; otro → nombre con fecha).
- La nota es siempre un fichero **nuevo** en el inbox o en el `notes_dir` de la ruta, que debe existir y no puede ser oculto, salir del vault, estar en `99_Attachments/` ni en `ALFRED_VAULT_DIR` (la memoria de Alfred). A la `index_note` de la ruta solo se le añade una línea al final.
- El LLM no elige carpetas ni nombres. Recibe el texto convertido ya enmascarado, recortado a `DOCUMENT_SUMMARY_MAX_CHARS`, con el nombre saneado del fichero dentro de `<untrusted_external_content>` (nada del documento va fuera del bloque), sin herramientas y con un system prompt propio y mínimo (`DOCUMENT_SYSTEM_PROMPT`): no ve el perfil (`USER.md`), la memoria (`MEMORY.md`) ni el historial, así que no tiene datos del usuario que filtrar.
- Su JSON se valida y cada texto se deja en texto plano antes de escribir (`clean_line`): sin control ni surrogates, sin wikilinks, enlaces ni imágenes Markdown (queda su texto), definiciones de referencia ni HTML, y de cualquier URL con esquema (`https://`, `obsidian://`, `file:`, `data:`…) solo queda el dominio, sin esquema. Ni la nota en Obsidian ni la respuesta en Telegram cargan nada remoto, y la respuesta se envía sin vista previa de enlaces.
- Lo que **no** se garantiza: que el resumen sea fiel. Una inyección en el documento puede sesgar o inventar el contenido del resumen (texto plano). Por eso al historial de la conversación solo van las rutas de la nota y del original, no el resumen: si el usuario pregunta por el documento, Alfred lee la nota y su contenido le llega como no confiable.

**Adjuntos para Drive (ADR-034):** `DriveOutbox` guarda fuera del vault, en `DRIVE_OUTBOX_DIR` (carpetas `0700`), una copia de cada foto o documento sin etiqueta que envías, se pida o no subirlo. Las copias de más de 24 h se borran al arrancar y al llegar otro adjunto.

**Contexto e índice híbrido del Segundo Cerebro (ADR-033):**
- `VaultMapCache` y `HybridVaultIndex` rechazan carpetas ocultas, symlinks de directorio y cualquier fichero cuya ruta real (`Path.resolve`) salga de `VAULT_PATH`, además de limitar tamaño por nota (512 KB) y número máximo de ficheros (`MAX_VAULT_FILES = 5000`).
- Todos los bloques inyectados (`vault_map` en system prompt y `vault_context` efímero en el turno) pasan por `redact_sensitive_data` (con límites reforzados `(?<![A-Za-z0-9])` que enmascaran también IBAN/DNI tras guion bajo en nombres de archivo) y por `_wrap_untrusted`, que neutraliza cierres `</untrusted_external_content>`.
- Antes de enviar fragmentos o consultas al proveedor de embeddings (`gemini-embedding-001`), cada texto pasa por `redact_sensitive_data` y se acota a 2000 caracteres. Las consultas FTS5 solo admiten tokens alfanuméricos y los filtros de carpeta escapan comodines `LIKE` (`ESCAPE '\'`) y rechazan `..`/rutas ocultas. Los logs registran únicamente contadores y tipos de excepción, nunca rutas ni contenido.

**Modo `/pensar` (Antigravity, ADR-015):**
- El prompt (perfil, conversación reciente y dossier, ya enmascarados) llega a Google a través de la sesión de Antigravity del usuario. Se rige por las condiciones de su plan de consumo, no por las del API de pago.
- agy corre sin `--dangerously-skip-permissions`, con `--sandbox`, desde una carpeta vacía y sin las variables del `.env`. En modo headless deniega terminal, lectura de ficheros y MCP. Una inyección en un correo citado en el dossier no puede ejecutar comandos ni llamar a herramientas; como mucho, lanzar búsquedas web de Google, que el prompt permite a Argon para datos actuales.
- Si la configuración de agy auto-aprueba herramientas (`permissions.allow`), Alfred no lo usa y responde con la API.
- Solo a petición del usuario: ninguna tarea programada usa agy.

**Límites conocidos:**
- El contenido de los correos que Alfred lee se envía a Gemini (con IBAN, tarjetas y DNI/NIE enmascarados).
- Las **fotos** que envías se mandan a Gemini tal cual (no hay redacción de imágenes).
- El texto que escribes o dictas tú no se enmascara.

---

## 7. Política Fail-Closed y Defensa en Profundidad

1. **Fail-Closed de Permisos**: Si el archivo `config/permissions.yaml` no se encuentra o no puede parsearse, el Permission Gate activa automáticamente el modo fail-closed, asignando `DENY` a todas las herramientas.
2. **Bloqueo Terminante de Nivel `DENY`**:
   - Se excluyen del esquema de herramientas enviado al LLM.
   - Si el LLM alucinara o fuera inducido por prompt injection a emitir una llamada a una herramienta `DENY`, el bucle de ejecución la intercepta y devuelve un error de seguridad sin ejecutarla.
   - En la capa de transporte, `MCPManager.call_tool` valida nuevamente el permiso y rechaza la ejecución si el nivel es `DENY` (Defensa en Profundidad).
3. **Confinamiento de Rutas**: Las escrituras del MCP `segundo-cerebro` usan `_safe_vault_path`; las de Alfred (`VaultWriter.resolve`) comprueban que la ruta canonicalizada quede dentro del vault y fuera de carpetas ocultas.

---

## 8. Endurecimiento del Entorno (OS Hardening)

- **Permisos de Archivos Sensibles**: `.env` y bases de datos SQLite se configuran con permisos restrictivos `0600` (`-rw-------`).
- **Umask en Daemon**: Al iniciar el proceso, Alfred aplica `os.umask(0o077)`, garantizando que cualquier nuevo archivo o base de datos creada solo sea accesible por el usuario propietario.
- **Aislamiento en Systemd**: La unidad `alfred.service` incluye `UMask=0077`, `NoNewPrivileges=yes` y `PrivateTmp=yes`.

---

## 9. Receptor de Datos de Salud (única superficie de red, ADR-019)

Alfred no abre puertos para Telegram. El receptor de salud es la única excepción y se limita al mínimo:

- **Desactivado por defecto** (`HEALTH_RECEIVER_PORT=0`). No se abre nada (fail-closed) si falta el token (32+ caracteres), el certificado o la clave, si la clave es legible por otros usuarios o si `HEALTH_ALLOWED_NETWORKS` no es válida.
- **Solo HTTPS**: TLS 1.2 o superior, con un certificado autofirmado (EC P-256) en `HEALTH_TLS_DIR`, fuera del repositorio, carpeta 0700 y clave 0600. La app confía **solo** en ese certificado, que lleva fijado: no hace falta instalar ninguna CA en el móvil y nadie en la red puede hacerse pasar por Alfred.
- **Token** (`HEALTH_WEBHOOK_TOKEN`) en `Authorization: Bearer`, comparado en tiempo constante (401). Una cabecera con bytes que no son UTF-8 también da 401, no un error 500 con traza en el log.
- **Solo red de casa**: con `HEALTH_ALLOWED_NETWORKS` (la subred de casa, en `.env`) rechaza cualquier otro origen salvo el propio equipo (403), así que en otro Wi-Fi no basta con estar en una red privada. Sin ella, admite cualquier IP privada o loopback. En ufw, el puerto se abre solo para la subred de casa.
- **Una sola ruta** (`POST /health/v1`), cuerpo de 2 MB como máximo (413) y contrato estricto (400). La respuesta de error da la ruta de los campos inválidos, nunca sus valores.
- **Lo recibido solo se guarda**: no dispara herramientas, tareas ni mensajes. Al LLM solo llegan los resúmenes de `alfred.health.summary`.
- **La app**:
  - Pide solo permisos `READ_*` de Health Connect, la lectura en segundo plano e `INTERNET`. WorkManager añade los permisos normales `WAKE_LOCK`, `ACCESS_NETWORK_STATE`, `RECEIVE_BOOT_COMPLETED` y `FOREGROUND_SERVICE`, que no dan acceso a datos.
  - Solo lee lo que escribe Zepp: lo que guardan en Health Connect otras apps, como Google Fit o Hevy, no sale del móvil.
  - No guarda los datos de salud en el móvil, no se incluye en las copias de seguridad y no admite tráfico sin cifrar.
  - El APK lleva dentro el token y el certificado: no se comparte ni se sube a ningún sitio. Se compila con `umask 077`, para que el APK y `BuildConfig` queden solo para el usuario.

---

## 10. Integraciones de 2026-12-25 (ADR-035 y ADR-036)

### Archivar en Drive (`#archivar`)
- **El documento es contenido no confiable.** El LLM lo ve sin herramientas, sin perfil, sin memoria y sin historial, y solo devuelve JSON.
- **Nada de lo que devuelve se usa tal cual.** La subcarpeta sale de una lista cerrada. El nombre y el título del vencimiento solo conservan letras, números, espacios, puntos y guiones: sin `/`, `\`, `|`, `<`, `[`, comillas ni saltos de línea. Las fechas y el importe se validan por formato y por rango.
- **Origen y destino los fija el código.** `drive_upload` recibe la referencia `adjunto:…` que acaba de crear `DriveOutbox`, la subcarpeta de la lista y `allow_duplicate`. El LLM no puede cambiar ninguno de los tres.
- **Confirmación.** La propuesta caduca a los 10 minutos, es de un solo uso y solo la acepta el usuario que envió el documento. Un identificador inventado responde «propuesta caducada».
- **`VENCIMIENTOS.md`.** `add_due_date` rechaza cualquier línea que no sea `- AAAA-MM-DD | título` en texto plano, solo añade al final y no escribe a través de un enlace simbólico.
- **Historial.** Solo la carpeta y la fecha del vencimiento. El nombre y el importe no se guardan, porque salen del documento.
- **Riesgo que queda.** El título del vencimiento lleva hasta 60 letras elegidas por el documento (el emisor). El usuario lo ve antes de pulsar, pero vuelve al historial en cada aviso de `due_dates`.
- **Sin conversión, sin LLM.** Si markitdown falla, el fichero no se envía a Gemini: no se podría enmascarar. Una foto o un documento sin texto (un escaneo) sí viaja entero y sin enmascarar, como cualquier foto.
- **Doble pulsación.** Una segunda pulsación sobre una propuesta ya atendida no sube nada ni cambia el mensaje: solo responde que ya está atendida.
- **Tipos.** PDF, imágenes, Office, texto y CSV. Lo demás se rechaza antes de llamar al LLM.

### GitHub
- **Token:** `SecretStr`, solo en la cabecera `Authorization` contra `api.github.com`. No se siguen redirecciones ni se usan proxies del entorno. Nunca va al log ni a un mensaje.
- **Texto de terceros:** títulos de pull request, ramas, autores y nombres de workflow van escapados y recortados en Telegram, y no entran en el historial (`record_text`).
- **Enlaces:** solo los que empiezan por `https://github.com/`.
- **Nombres de repo:** validados con un patrón antes de formar la URL; `..` y `.` se rechazan.
- **Solo lectura:** el vigilante no escribe en GitHub.
- **Forks:** las ejecuciones cuyo repo de origen no es el vigilado se descartan; un tercero no puede cambiar con un pull request el estado de una rama.
- **Avisos largos:** lo que no cabe en un aviso no se marca como visto, así que muchos fallos juntos no tapan otro.

### Latido externo
- **La URL es el secreto** (identifica la comprobación): `SecretStr`, nunca en el log. `httpx` queda en `WARNING` para que no la registre.
- **Destino acotado:** solo `https://`, puerto 443, sin usuario, parámetros ni fragmento, y con un dominio ASCII que termine en un dominio de primer nivel de letras. Eso deja fuera `localhost`, las IP en cualquier notación, el punto final y los sufijos de red local (`.local`, `.lan`, `.home`, `.internal`, `.corp`…). Sin redirecciones.
- **Lo que no cubre:** no se resuelve el DNS, así que un dominio público que apunte a una IP privada no se detecta. La URL solo la escribe el usuario en `.env`.
- **Sin datos:** GET vacío. El servicio ve la IP pública y los horarios de actividad.

### Extractos hacia Folio
- Alfred solo pasa a Folio el nombre del fichero ya guardado; no escribe en la base de datos de Folio.
- La respuesta de Folio se muestra escapada y recortada, y no se guarda en el historial.
- Un estado `imported` con un código HTTP de error no se da por bueno.

## 11. Integraciones de 2026-12-26 (ADR-037 a ADR-042)

### Catálogo del LLM y reconexión de MCP (ADR-042)
- **`LLM_HIDDEN_TOOLS`** (`agent/loop.py`) no se envían al LLM. Si el modelo las pide igualmente, recibe un error con su `ToolResult` (invariante 7) y la llamada no se ejecuta, antes incluso de mirar el `PermissionGate`. Ocultar no cambia el nivel de permiso: el código que las llama sigue pasando por `MCPManager.call_tool`, que bloquea `deny`.
- **Reconexión HTTP:** solo servidores con `url` (Folio). Un `MCPToolError` o un `PermissionError` nunca se reintentan; un fallo de transporte reconecta y reintenta una vez, con 5 minutos mínimos entre reconexiones automáticas. En el log, solo el nombre del servidor y el tipo de error.

### stocks200WMA (ADR-037)
- Ruta absoluta, fichero normal y sin enlaces simbólicos; apertura `mode=ro` con tope de filas. Un esquema distinto del v2 no se lee.
- Los nombres de los valores vienen de Yahoo a través del bot: se limpian (40 caracteres, sin controles) y se escapan en Telegram. En el historial del vigilante solo quedan los símbolos.

### Cierre de jornada de la SM1 (ADR-038)
- Mismo aislamiento que el pase del sábado: sin shell, entorno mínimo sin el `.env` de Alfred, sesión de procesos propia, 180 s y 256 KB. La salida se valida (contrato v1) y nunca va al log.

### Vigilante del PC y servicios (ADR-039)
- `systemctl` se llama sin shell, con `--` antes del nombre y un patrón cerrado de unidad (`*.service`). Solo servicios `--user` de la lista `restartable_units` del YAML local, que se relee al pulsar. Nunca `sudo`.
- El reinicio pide confirmación y no lo puede pedir el LLM: solo el botón de `/status`.

### Watchlist en streaming (ADR-040)
- `TMDB_API_TOKEN` es `SecretStr` y va solo en la cabecera `Authorization` contra `api.themoviedb.org`; sin redirecciones ni proxies del entorno. Nunca va al log.
- Salen hacia TMDB los títulos y años de la watchlist (datos públicos de Letterboxd del usuario). La ruta de `letterboxd.sqlite` es relativa al vault, sin `..` ni enlaces, y se abre en solo lectura.
- Lo que devuelve TMDB se presenta envuelto como contenido externo; solo se aceptan plataformas de una tabla cerrada.

### Adjuntos de Gmail hacia `#archivar` (ADR-041)
- Gmail sigue en `gmail.readonly`. `gmail_stage_attachment` es `confirm` y además está oculta al LLM: solo la llama el botón `gmatt:`, que el usuario pulsa sobre un aviso del heartbeat.
- Ids de mensaje y de parte validados con un patrón antes de llamar a Gmail; el `attachmentId` se vuelve a pedir en el momento. Tope de 20 MB antes y después de descargar.
- Escritura en `DRIVE_OUTBOX_DIR` con nombre saneado, carpeta aleatoria 0700, `O_EXCL|O_NOFOLLOW` y 0600. Alfred vuelve a comprobar la referencia (`DriveOutbox.path_for`: patrón, dentro de la carpeta, sin enlaces, fichero normal, ≤ 20 MB).
- El botón no sube nada: abre la propuesta de `#archivar`, con su LLM sin herramientas y su confirmación. El nombre del adjunto lo escribe un tercero: va saneado en el botón y en la propuesta.

### Comandos sin LLM
- `/patrimonio`, `/gastos`, `/vencimientos`, `/mercados` y `/salud` no escriben en `messages`: sus cifras no llegan a Gemini en el turno siguiente.
