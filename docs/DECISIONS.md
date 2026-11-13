# 🏛️ Registro de Decisiones de Arquitectura (ADRs)

Este documento recopila las decisiones de diseño fundamentales tomadas durante el desarrollo de Alfred, su contexto, alternativas evaluadas y consecuencias.

---

## ADR-001: Adopción de Gemini 2.5 Flash como Motor LLM Primario

- **Estado**: Sustituido por ADR-013 (Google retira `gemini-2.5-flash` el 1/12/2026).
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

---

## ADR-013: Gemini de Pago con Créditos de Google AI Pro y Flash-Lite como Modelo Principal

- **Estado**: Aceptado (sustituye ADR-001).
- **Contexto**:
  - Alfred hace unas 30–40 peticiones al día de ~33.000 tokens cada una, y la clave estaba en el free tier: 20 peticiones al día por modelo.
  - La suscripción Google AI Pro del usuario no sube los límites de la API, pero desde enero de 2026 incluye 10 $/mes en créditos de Google Cloud utilizables en la API de Gemini.
  - Google retira `gemini-2.5-flash` el 1/12/2026 y redirige sus peticiones a `gemini-3.5-flash-lite`, al mismo precio por token.
- **Decisión**:
  - Activar la facturación del proyecto de la clave con los créditos de AI Pro. En el nivel de pago, los datos tampoco se usan para entrenar.
  - `LLM_MODEL=gemini-3.5-flash-lite` (0,30/2,50 $ por millón de tokens), `LLM_FALLBACK_MODEL` y `LLM_LIGHT_MODEL=gemini-3.1-flash-lite` (0,25/1,50 $).
  - La cadena fija prueba primero los Flash-Lite y deja `gemini-3.8-flash` como último recurso.
- **Alternativas estudiadas** (precios de noviembre de 2026; coste estimado al mes con el consumo medido):
  - `gemini-3.8-flash`: mejor calidad, ~15–30 $ (el doble desde enero de 2027).
  - DeepSeek Flash (~3–6 $) o V4 Pro (~12–25 $): exigen un adaptador compatible con OpenAI y la API oficial procesa los datos en China.
  - Mistral Large (~10–18 $), Claude Haiku 4.5 (~15–40 $): mismo adaptador nuevo, más caros.
  - Gratis: los planes de Groq (8–12k tokens por minuto) no admiten una sola petición de Alfred; Cerebras ya no tiene plan gratuito; los modelos `:free` de OpenRouter se saturan y pueden guardar los datos; un modelo local no cabe en una GPU doméstica de 4 GB.
- **Consecuencias**: Sin cambios de código salvo modelos y cadena. Coste estimado de 8–13 $/mes, casi cubierto por los créditos. La cuenta resultó ser de prepago: los créditos de AI Pro solo se aplican con saldo comprado (mínimo 5 $) y, a saldo cero, la API responde 402 a todo (ver ADR-014 y `OPERATIONS.md` §5.F). Conviene un aviso de presupuesto en Google Cloud. Recortar los resultados antiguos de herramientas del historial reduciría el coste a la mitad aproximadamente.

---

## ADR-014: Menos Tokens y Menos Peticiones por Cada Respuesta

- **Estado**: Aceptado.
- **Contexto** (medido en noviembre de 2026):
  - Alfred hacía 30–40 peticiones al día de ~33.000 tokens: 60 % historial, 30 % catálogo de herramientas y 10 % instrucciones.
  - El heartbeat suponía el 40 % de las peticiones y enviaba las 54 herramientas en cada latido.
  - El briefing pedía los datos de uno en uno (2–4 peticiones).
  - El system prompt empezaba con la hora en segundos, lo que impedía a Gemini reutilizar su caché implícita, que cobra al 10 %.
- **Decisión**:
  - **Contador de consumo**: `BudgetMonitor` registra tokens y coste estimado de cada petición (`llm_usage`), avisa al 50/80/100 % de `LLM_MONTHLY_BUDGET_USD` y alimenta `/consumo`. Los 402 de saldo agotado se explican en el chat y las tareas de fondo los avisan una vez al día.
  - **Caché**: la hora sale del system prompt y se antepone, sin persistirla, al último mensaje del usuario (`current_time_note`). Instrucciones y herramientas quedan idénticas entre peticiones.
  - **Historial**: los resultados de herramientas anteriores a los 2 últimos intercambios se envían recortados a 500 caracteres; la base de datos conserva el original y las parejas llamada/resultado se mantienen.
  - **Heartbeat**: cada 2 horas y con 5 lecturas (`HEARTBEAT_TOOLS`) en vez del catálogo entero (~27.000 → ~2.200 caracteres de herramientas).
  - **Briefing**: datos precargados como el heartbeat; una sola petición en el caso normal.
  - **Prompt**: pedir en paralelo las consultas independientes y no repetir las ya hechas.
- **Alternativas descartadas**:
  - Ocultar las 17 herramientas `obsidian_*` (28 % del catálogo): pendiente de medir, pierde edición por secciones.
  - Limitar el pensamiento del modelo: pendiente de medir con `/consumo`.
  - Alertas de presupuesto de Google Cloud: el usuario no pudo crearlas; AI Studio ofrece en su lugar un tope de gasto mensual por proyecto.
- **Consecuencias**: Gasto estimado de ~4–5 $/mes frente a ~9 $. Los avisos proactivos pueden llegar con hasta 2 h de margen, y los detalles de listas antiguas requieren volver a consultarlas.

---

## ADR-015: Modo «Piensa a Fondo» con Gemini 4 Argon a Través del CLI de Antigravity

- **Estado**: Aceptado.
- **Contexto**:
  - El usuario tiene Google AI Pro, con cuota de Antigravity y acceso a Gemini 4 Argon en el CLI `agy`. Quiere aprovecharlo para respuestas de más calidad.
  - `agy` es un agente, no un modelo: no expone las herramientas de Alfred como llamadas a funciones, y darle los MCP directamente se saltaría el Permission Gate y la redacción.
  - Google suspendió en 2026 cuentas que usaban la sesión de Antigravity desde herramientas de terceros. En el foro hay respuestas que consideran soportado lanzar el binario oficial en local, y otras que lo ponen en duda para planes de consumo.
- **Decisión**:
  - Solo a demanda (`/pensar`), nunca en tareas programadas, una pregunta a la vez.
  - Flash-Lite busca con lecturas (`DEEP_GATHER_TOOLS`), con el gate y la redacción de siempre, y Argon recibe los resultados de esas herramientas tal cual: un resumen del modelo pequeño perdía datos. Argon no tiene las herramientas de Alfred; solo puede usar la búsqueda web de Google para datos actuales.
  - Binario oficial sin modificar, en modo headless, sin `--dangerously-skip-permissions`, con `--sandbox`, desde una carpeta temporal vacía y con un entorno mínimo. Se comprobó que deniega terminal, lectura de ficheros y MCP. No se usa si la configuración de agy tiene `permissions.allow`.
  - Respaldo por la API de Gemini si agy no responde.
- **Alternativas descartadas**:
  - agy como cerebro principal: sin herramientas de Alfred, +4 s por llamada, gasta la cuota del IDE y convierte el uso en automatizado.
  - Gemini 4 Argon por la API: sin riesgo para la cuenta y con herramientas, pero ~0,15–0,20 $ por consulta. Sigue siendo la alternativa si Google aclara que este uso no está permitido.
- **Consecuencias**: Respuestas de Argon sin coste de API. El prompt viaja con las condiciones del plan de consumo de Antigravity y queda un riesgo residual, sin aclarar, sobre los términos de uso.

---

## ADR-016: Finanzas Calculadas sin LLM y Extractos por Telegram

- **Estado**: Aceptado.
- **Contexto**:
  - El resumen financiero semanal solo leía `finance.sqlite` y nada lo sincronizaba, así que mostraba datos desfasados.
  - Otros brokers sin API oficial (ver `LIMITATIONS.md` §2.D) no se sincronizan solos; Interactive Brokers sí, con el servicio Flex.
  - El usuario quiere cada viernes las posiciones de IBKR que más ganan y pierden y la rentabilidad por activo. Además, una vez al trimestre, importar a mano los extractos del resto de plataformas.
- **Decisión**:
  - Tarea de sistema `ibkr_weekly` (viernes 15:00, sin LLM): `broker_sync` y un informe calculado en código desde la sección de posiciones abiertas del extracto Flex (`CostBasisMoney`, `FifoPnlUnrealized`). No se toca `segundo-cerebro`.
  - Documentos con `#extracto` → `ExtractStore` en `FINANCE_EXTRACTS_DIR`, con el botón «📊 Actualizar patrimonio» (`finance_sync`, `broker_sync`, `openbanking_sync`, `finance_get_summary`).
  - El recordatorio trimestral es un evento recurrente de Google Calendar (primer domingo de enero, abril, julio y octubre, 17:00), no una tarea de Alfred, por decisión del usuario.
- **Alternativas descartadas**:
  - Que el LLM redacte el informe: las cifras financieras deben salir exactas y gratis; el usuario prefirió solo cifras.
  - Ampliar `finance_engine` para guardar el coste de compra: obligaba a modificar `segundo-cerebro`.
  - Automatizar brokers sin API oficial mediante librerías no oficiales: exige 2FA y es frágil.
- **Consecuencias**:
  - Informe semanal exacto y sin coste de API.
  - Nueva escritura de ficheros en el vault, acotada a una carpeta, a extensiones de extracto y sin sobrescribir.
  - La rentabilidad por activo excluye el efecto divisa.

---

## ADR-017: Revisión Semanal de Hevy con Borrado Automático de las Rutinas de la Semana

- **Estado**: Aceptado (sustituye al vigilante post-entreno de ADR-010).
- **Contexto**:
  - El vigilante consultaba Hevy cada 30 minutos de 18:00 a 22:00 para felicitar tras cada entreno. El usuario no lo necesita.
  - Cada semana planifica sus rutinas en una carpeta «Semana …», y el plan gratuito de Hevy admite pocas rutinas. Al terminar la semana hay que borrarlas para planificar la siguiente.
- **Decisión**:
  - Tarea de sistema `hevy_weekly` (viernes 10:00): importar entrenos, precargar con SQL los de la semana y las marcas (redondeadas a 1 decimal), y generar un resumen breve con entrenos realizados, nuevos récords (si los hay) y análisis conciso.
  - Después, **borrar automáticamente** las rutinas de las carpetas cuyo nombre empieza por «Semana» y, una vez vaciadas sin fallos, también esas carpetas «Semana …» (`hevy_delete_folder`).
  - Es una excepción explícita a la regla de que las tareas de fondo no borran: borra el código, no el LLM, y solo esas carpetas. Se borra aunque falle el repaso. No se borra nada si no se pueden leer las rutinas.
- **Alternativas descartadas**:
  - Un botón de confirmación: el usuario prefirió el borrado automático.
  - Borrar todas las rutinas: respetar las de otras carpetas protege rutinas fijas.
- **Consecuencias**:
  - Menos peticiones a Hevy y al LLM.
  - Una sola notificación de gimnasio por semana, sin dejar carpetas «Semana …» vacías colgadas.
  - Las rutinas planificadas se pierden cada viernes, salvo las de carpetas que no se llamen «Semana …».

---

## ADR-018: Vigilantes Locales sin LLM y Datos del Briefing Preparados en Código

- **Estado**: Aceptado.
- **Contexto**:
  - Las fechas que no se pueden pasar (seguros, impuestos, renovaciones, el consentimiento PSD2) estaban repartidas por notas del vault, sin ningún aviso.
  - Los fallos del PC (un servicio caído, un cron o una copia de seguridad que dejan de ejecutarse, el disco lleno, el portátil sin cargador) pasaban desapercibidos hasta que hacían daño.
  - El briefing no traía el tiempo ni datos de casa que Alfred ya tiene (precios de la luz, plan del termo, sesión de Tradeando).
  - Un error no capturado en el gateway solo quedaba en el log de la librería, y el usuario no recibía respuesta.
- **Decisión**:
  - **Vencimientos**: una nota del vault, `VENCIMIENTOS.md`, editable por el usuario, con una línea por fecha. Un job sin LLM avisa con antelación (30, 7 y 1 días por defecto, y el mismo día), con botón «✅ Hecho».
  - **Vigilante del PC**: comprobaciones locales sin LLM declaradas en `config/pc_watch.yaml` (systemd, ficheros que deben renovarse, discos y batería). Avisa de una incidencia vista en dos revisiones seguidas, una sola vez, y otra vez al resolverse.
  - **Briefing**: tiempo de Open-Meteo, resumen de precios PVPC, plan del termo y sesión de Tradeando, precargados y resumidos en código. Sigue siendo una petición y `BRIEFING_TOOLS` no crece (ADR-014).
  - **Manejador de errores** del gateway: registra el tipo y la traza, sin el contenido del update, y avisa al usuario.
- **Alternativas descartadas**:
  - Un recordatorio de `schedule_create` por vencimiento: no avisa con antelación escalonada, y las fechas saldrían del vault, donde el usuario ya las tiene.
  - Que el heartbeat revise vencimientos o el PC: gastaría peticiones, y el modelo ligero puede no mirarlos.
  - Una herramienta del LLM para el estado del PC: no necesita esos datos para razonar; basta con avisar.
  - Un servicio de tiempo con clave: Open-Meteo no pide cuenta ni clave.
- **Consecuencias**:
  - Open-Meteo es un destino de red nuevo: recibe solo coordenadas redondeadas a 2 decimales, y nada si no están configuradas.
  - Dos jobs más (cada 60 y cada 15 minutos), sin coste de LLM.
  - Ni el vigilante del PC ni los vencimientos pueden avisar si Alfred o el portátil están parados.
  - Qué vigilar y de qué fechas avisar se cambia sin tocar código ni reiniciar.
