# 🏛️ Registro de Decisiones de Arquitectura (ADRs)

Este documento recopila las decisiones de diseño fundamentales tomadas durante el desarrollo de Alfred, su contexto, alternativas evaluadas y consecuencias.

---

## ADR-001: Adopción de Gemini 2.5 Flash como Motor LLM Primario

- **Estado**: Aceptado.
- **Contexto**: Se necesitaba un modelo con baja latencia, soporte nativo de Tool Calling estructurado, ventana de contexto amplia y coste nulo o mínimo en capa gratuita.
- **Decisión**: Usar `gemini-2.5-flash` mediante el SDK oficial `google-genai` (v2+). La capa se encapsula tras la interfaz neutra `LLMProvider` para permitir alternar a otros proveedores en el futuro si fuera necesario.
- **Consecuencias**: Respuesta casi instantánea (<1.5s), soporte para 54 herramientas simultáneas en schema, dependencia externa de la API de Google en la nube.

---

## ADR-002: Fijación Estricta de Dependencia `av==14.2.0`

- **Estado**: Aceptado.
- **Contexto**: El lanzamiento reciente de PyAV 19 (`av==19.0.0`) eliminó el argumento `metadata_errors` en la llamada interna a `av.open()`, provocando un fallo catastrófico e irrecuperable en `faster-whisper`.
- **Decisión**: Fijar explícitamente `av==14.2.0` en `pyproject.toml`.
- **Consecuencias**: Transcripción de notas de voz 100% estable; requiere revisar la dependencia cuando `faster-whisper` lance un parche upstream compatible con PyAV 19+.

---

## ADR-003: Faster-Whisper con Fallback Resiliente a CPU (`int8`)

- **Estado**: Aceptado.
- **Contexto**: Inicializar Whisper con `device="auto"` o `device="cuda"` en portátiles con drivers CUDA heterogéneos o sin `libcublas.so.12` puede provocar un crash en tiempo de ejecución durante la llamada a `transcribe()`.
- **Decisión**:
  1. Durante la inicialización, ejecutar una verificación rápida de inferencia CUDA.
  2. Si CUDA no está completamente disponible en runtime, degradar automáticamente a `cpu` con cuantización `int8`.
  3. Si la GPU falla durante una transcripción real, capturar la excepción y reintentar inmediatamente en CPU sin interrumpir al usuario.
- **Consecuencias**: Máxima robustez en cualquier máquina Linux con o sin drivers propietarios de NVIDIA.

---

## ADR-004: Conversión de Markdown a HTML Nativo y Partición Previa

- **Estado**: Aceptado.
- **Contexto**: Telegram rechaza el formato Markdown estándar de los LLMs (como encabezados `###`, viñetas `* **...**`, o código anidado). Además, partir un mensaje HTML ya generado puede cortar a mitad de una etiqueta abierta (`<b>`, `<pre>`), provocando que Telegram rechace el envío (`BadRequest: Can't parse entities`).
- **Decisión**:
  1. Implementar `markdown_to_telegram_html()` para transformar cabeceras a `<b>`, viñetas a `•`, enlaces a `<a href="...">` y bloques a `<pre><code>`.
  2. Dividir mensajes largos (`split_long_message`) sobre el texto en Markdown (respetando saltos de párrafo) **antes** de convertir a HTML, garantizando que cada fragmento tenga etiquetas HTML válidas y balanceadas.
  3. Mantener un fallback a texto plano con `strip_html_tags()` si Telegram emitiera algún error de parseo.
- **Consecuencias**: Visualización impecable, estética elegante y cero fallos por mensajes largos.

---

## ADR-005: Permission Gate con Política Fail-Closed y Rutas Canónicas

- **Estado**: Aceptado.
- **Contexto**: Si el daemon se arranca desde un directorio distinto a la raíz del repositorio o si `config/permissions.yaml` no se encuentra, asumir permisos abiertos o laxos expondría herramientas críticas (`broker_live_login`, `obsidian_execute_command`).
- **Decisión**:
  1. Resolver rutas de configuración anclándolas al directorio del paquete (`get_project_root() / "config"`), garantizando total independencia del CWD.
  2. Si el archivo de permisos falta o no puede parsearse, el sistema entra en modo **Fail-Closed**: todas las herramientas se clasifican como `DENY`.
  3. El orquestador y `MCPManager.call_tool` bloquean terminantemente cualquier herramienta con nivel `DENY`, incluso si el LLM intentara invocarla directamente.
- **Consecuencias**: Máxima garantía de seguridad, impidiendo fugas o bypasses accidentales.

---

## ADR-006: Anonimización de Datos Sensibles (*Data Redaction*)

- **Estado**: Aceptado.
- **Contexto**: Los datos devueltos por herramientas locales (finanzas, notas personales) se envían como contexto a la API de Google Gemini en la nube.
- **Decisión**: Implementar un filtro regex (`redact_sensitive_data`) en la salida de toda herramienta antes de inyectarla al prompt. Este filtro enmascara números de cuenta (CCC), IBANs (nacionales e internacionales), tarjetas de crédito y documentos de identidad (DNI/NIE).
- **Consecuencias**: El LLM comprende la intención semántica de la consulta ("tienes saldo positivo en tu cuenta corriente") sin que los números identificativos bancarios viajen por internet ni queden almacenados en servidores de terceros.

---

## ADR-007: Control de Salida Limpia en Systemd (`SuccessExitStatus`)

- **Estado**: Aceptado.
- **Contexto**: Al invocar `/shutdown` desde Telegram, el bot emite una señal `SIGINT` para detener el bucle de eventos. Por defecto, las salidas por interrupción retornan códigos `1` o `130`, lo cual provocaba que systemd (con `Restart=on-failure`) relanzara el servicio creyendo que era una caída inesperada.
- **Decisión**: Declarar `SuccessExitStatus=1 130 143` en `alfred.service`.
- **Consecuencias**: El bot se apaga limpiamente al pedirlo desde Telegram y permanece detenido hasta que el usuario decida iniciarlo nuevamente.

---

## ADR-008: Transcripción Dual (Whisper con Domain Priming vs. Gemini Multimodal) y Consulta Proactiva del Vault

- **Estado**: Aceptado.
- **Contexto**:
  1. El modelo Whisper `base` (~74M) cometía errores fonéticos en nombres propios españoles y términos clave (ej. "vault" transcrito como "baut").
  2. Al enviar una nota de voz, el bot respondía con un mensaje intermedio con la transcripción antes de procesar el turno, generando ruido visual innecesario en Telegram.
  3. El System Prompt carecía de una directriz explícita para obligar a consultar proactivamente el Obsidian Vault antes de responder a consultas sobre el contexto personal, profesional o proyectos del usuario.
- **Decisión**:
  1. Eliminar el mensaje de transcripción intermedia en `voice_message_handler`: el asistente responde directamente con la contestación elaborada.
  2. Implementar `DEFAULT_INITIAL_PROMPT` en `WhisperTranscriber` con vocabulario específico del dominio y subir el modelo base por defecto a `small` (~244M), admitiendo palabras clave personalizadas vía `.env`.
  3. Añadir `GeminiTranscriber` para permitir transcripción cloud directa y ultrarrápida mediante Gemini 2.5 Flash (gratuito en la cuota de API, cero consumo de CPU local) configurable vía `VOICE_TRANSCRIBER`.
  4. Enriquecer el System Prompt con la **Regla de Oro de Consulta Proactiva**: búsqueda obligatoria en el Segundo Cerebro ante menciones de personas, empresas, acuerdos o notas, y resiliencia ante pequeñas discrepancias fonéticas de voz.
- **Consecuencias**: Respuestas directas sin duplicar mensajes en Telegram, transcripciones con alta precisión en nombres propios y contextualización profunda inmediata consultando el vault antes de responder.


---

## ADR-009: Modelo de Permisos "Capturar sin Fricción, Borrar con Doble Confirmación"

- **Estado**: Aceptado (sustituye la clasificación anterior de `permissions.yaml`). Los borrados de eventos y rutinas los modifica ADR-012.
- **Contexto**: El YAML real dejaba en `auto` borrados de eventos, tareas y rutinas, mientras que guardar una idea en el vault exigía un botón. La acción más frecuente tenía más fricción que la más peligrosa, y el flujo `confirm_destructive` no lo usaba ninguna herramienta.
- **Decisión**: `gcal_delete_event`, `gtasks_delete_task` y `hevy_delete_routine` pasan a `confirm_destructive`. Crear/editar eventos y tareas sigue `auto`. Se añade `vault_append` (`auto`, append-only, limitado al inbox y a las notas de captura); `vault_write_note` (sobrescribe) sigue en `confirm`.
- **Consecuencias**: Captura en ~2 s sin botones; los borrados vuelven a requerir dos toques; la documentación de seguridad refleja el YAML real.

---

## ADR-010: Tareas Programadas Persistentes y Ejecución en Segundo Plano sin Historial

- **Estado**: Aceptado.
- **Contexto**: Los cuatro crons estaban fijados en código, sin posibilidad de crear recordatorios por chat. Cada rutina escribía en su propia sesión SQLite (el LLM releía briefings de días anteriores) y sus mensajes no formaban parte de la conversación principal, por lo que no se podían responder.
- **Decisión**: Tabla `scheduled_jobs` (fecha ISO o crontab) cargada por `ProactivityEngine`; las rutinas de sistema se siembran una vez como filas cancelables. Herramientas internas `schedule_*`. Toda tarea de fondo usa `AgentOrchestrator.run_background_task`: sin historial, solo herramientas `auto` (sin `schedule_*`/`memory_*`), supresión con `[SILENT]` y entrega del resultado en la sesión principal. Heartbeat con checklist editable y vigilante de Hevy determinista (sin LLM salvo entreno nuevo).
- **Consecuencias**: Proactividad configurable hablando, sin ruido y sin coste de LLM innecesario; los mensajes proactivos tienen contexto conversacional.

---

## ADR-011: Memoria a Largo Plazo en Ficheros Markdown del Vault

- **Estado**: Aceptado.
- **Contexto**: Alfred solo recordaba una ventana de 50 mensajes y `/clear` lo olvidaba todo. Datos del perfil del usuario estaban codificados en el system prompt del repositorio.
- **Decisión**: `USER.md` y `MEMORY.md` (y `HEARTBEAT.md`) en `ALFRED_VAULT_DIR`, editables desde Obsidian, inyectados (redactados) en cada prompt, con límite de tamaño que obliga a consolidar. Herramientas `memory_add/replace/remove`, consolidación automática antes de `/clear` y búsqueda FTS5 sobre todo el historial (`conversation_search`). Se descartó una base vectorial/Mem0 por complejidad frente al tamaño del caso de uso.
- **Consecuencias**: Memoria transparente y auditable por el usuario; los datos personales salen del repositorio.

---

## ADR-012: Borrar Eventos y Rutinas sin Confirmación, solo en la Conversación

- **Estado**: Aceptado (modifica ADR-009).
- **Contexto**: Reorganizar la semana (borrar entrenos del calendario, sustituir rutinas de Hevy) pedía dos toques por cada borrado. Si el modelo pedía varios borrados a la vez, solo se confirmaba el primero y el resto fallaban con "requiere confirmación independiente". Además, el texto con el que anunciaba la acción ("Eliminaré estos eventos:") llegaba suelto y parecía una respuesta cortada.
- **Decisión**:
  - `gcal_delete_event` y `hevy_delete_routine` pasan a `auto` por decisión del usuario. `gtasks_delete_task` sigue en `confirm_destructive`.
  - Las tareas de fondo no las reciben (`AUTO_DELETE_TOOLS` dentro de `BACKGROUND_EXCLUDED_TOOLS`), porque el heartbeat lee correo no confiable y nadie revisaría lo borrado.
  - El system prompt limita los borrados a peticiones expresas del usuario.
  - El anuncio previo a una confirmación se envía en el mismo mensaje que la tarjeta.
- **Alternativas descartadas**: Confirmar una sola vez varios borrados agrupados: más código para un caso que el usuario no quiere confirmar.
- **Consecuencias**: Reorganizar la agenda y las rutinas no requiere botones. Riesgo aceptado: un contenido malicioso leído a petición del usuario podría inducir un borrado sin confirmación.

