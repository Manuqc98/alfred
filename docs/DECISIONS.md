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

- **Estado**: Sustituido por ADR-026.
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
    - Revisión (15/11/2026): el usuario solo quiere el precio de la luz y el horario del termo cuando pregunta, así que salen del briefing. Queda el tiempo, la sesión de Tradeando y la ducha que no calienta el termo (ADR-020).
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

---

## ADR-019: Datos del Reloj con una App Android Propia y un Receptor HTTPS en la Red Local

- **Estado**: Aceptado. En marcha desde el 14/11/2026, con la sincronización en segundo plano comprobada.
- **Contexto**:
  - El usuario lleva el reloj Amazfit todo el día. Zepp escribe en Health Connect sueño con fases, pulso y pulso en reposo, HRV, pasos, calorías y entrenos, pero no da acceso directo a esos datos.
  - Health Connect guarda los datos cifrados en el móvil y solo deja leerlos a una app instalada con permiso: no tiene API en la nube.
  - El usuario los quiere en el briefing, la revisión del domingo y la de Hevy. Le basta con sincronizar una o dos veces al día, sin pagar ni depender de apps de terceros.
- **Decisión**:
  - Una app Android mínima y propia, «Alfred Salud», con permisos de solo lectura y solo librerías de Google (Health Connect, WorkManager y Activity); el envío usa el cliente HTTPS del propio Android. Envía cada día sus agregados y registros, sin texto libre (contrato v1).
  - Alfred abre un receptor HTTPS en la red local: certificado propio fijado en la app, token y solo IP privadas. Es su primer puerto entrante.
  - Los resúmenes se calculan en código y llegan a Gemini como bloque externo, sin herramientas nuevas (ADR-014).
  - Revisión (15/11/2026): el usuario quiere los datos para recibir recomendaciones y complementar los entrenos, no para leer cifras.
    - El briefing y la revisión del domingo los usan para recomendar, sin listarlos.
    - Se añade `health_summary` (🟢 `auto`) para que el modelo los consulte cuando el usuario pida recomendaciones de nutrición, sueño, descanso o entreno. Devuelve los mismos resúmenes calculados en código, nunca texto del móvil.
- **Alternativas descartadas**:
  - Health Connect Webhook: se revisó su código y el riesgo es bajo, pero es de pago en Play o un APK de terceros, y guarda el token y fragmentos de los envíos en la copia de seguridad de Android.
  - La exportación nativa de Health Connect a Drive: es diaria, a una hora que decide el sistema, con un formato no documentado, y Alfred necesitaría leer Drive.
  - Las APIs de Google Fit: no admiten altas desde 2024 y se apagan a finales de 2026.
  - Telegram como transporte: un bot no recibe sus propios mensajes ni los de otros bots, y los datos pasarían por servidores de terceros.
  - La API privada de Zepp: no es oficial, se rompe a menudo y puede bloquear la cuenta.
  - Que Alfred pida los datos al móvil: exige un servidor permanente y una notificación fija en el móvil.
  - HTTP sin cifrar, o HTTPS con una CA instalada en el móvil: la primera expone los datos en el Wi-Fi y la segunda amplía lo que el móvil acepta como seguro.
- **Consecuencias**:
  - Alfred escucha en un puerto de la red local, protegido como se describe en `SECURITY.md` §9 y abierto en ufw solo para la subred de casa.
  - Hay datos de salud en `alfred.db`, y Gemini recibe resúmenes de salud a diario y cada vez que el modelo llama a `health_summary`.
  - Los datos solo llegan desde el Wi-Fi de casa. Si cambian la IP del portátil, el token o el certificado, hay que recompilar la app.

---

## ADR-020: Alfred Quita del Termo la Ducha de la Noche los Días de Entreno

- **Estado**: Aceptado.
- **Contexto**:
  - El termo (`wiz-termo-pvpc`) calienta antes de cada ducha configurada en su `.env`, por día de la semana: una por la mañana y otra por la noche, que calienta al mediodía.
  - Los días de vóley o gimnasio el usuario se ducha allí, así que salvo cambio de planes la ducha de la noche sobra.
  - Esos entrenos están en su Google Calendar, que el termo no lee.
- **Decisión**:
  - El termo puede omitir una ducha concreta de una fecha (`termo_ducha`, D-14 en su repositorio) y recalcula sus encendidos.
  - Alfred lo decide **en código, sin LLM** (`run_termo_showers`, a las 07:45 y a las 11:45): si hoy hay un evento con hora cuyo título lleve una palabra de `TERMO_SKIP_SHOWER_KEYWORDS`, omite todas las duchas de hoy menos la primera, la de la mañana. Los eventos de todo el día no cuentan.
  - No basta con quitar las duchas posteriores al evento: los entrenos de vóley empiezan a la misma hora que la ducha de la noche.
  - Solo actúa una vez al día. Si el usuario cambia de planes, el modelo recupera la ducha con `termo_ducha(omitir=false)`, que es 🟡 `confirm`, y no se vuelve a quitar.
  - El briefing lo dice en una línea de «Casa y día».
- **Alternativas descartadas**:
  - `termo_modo off` durante la tarde: la lógica de respaldo del termo calentaría igual en el último momento, y el modo no distingue duchas.
  - Cambiar `TERMO_DUCHAS`: es por día de la semana, no por fecha, y los entrenos cambian.
  - Que decida el LLM en el briefing: ADR-014 pide no confiar en que el modelo consulte o actúe por su cuenta, y un error dejaría al usuario sin agua caliente.
  - Que el termo lea el calendario: necesitaría credenciales de Google y dependencias que su diseño evita.
- **Consecuencias**:
  - Un automatismo cambia cuándo calienta un aparato de la casa sin confirmación, por decisión del usuario. Nunca lo enciende ni cambia su modo.
  - Ante cualquier fallo no se omite nada: el termo calienta como siempre.
  - Una invitación de calendario de otra persona con una de esas palabras quitaría la ducha; el briefing lo dice y se recupera con una frase.
  - Un entreno añadido al calendario después de las 11:45 no se tiene en cuenta ese día.

---

## ADR-021: Aviso de Cuotas de la SM1 con el Calendario de la RFEVB y OddsPapi

- **Estado**: Aceptado (15/11/2026).
- **Contexto**:
  - Los sábados el usuario apuesta prepartido en la Superliga Masculina de voleibol (SM1) en Winamax y 1xBet. Las casas publican la jornada sin hora fija y él entraba una y otra vez para ver si ya estaban los partidos.
  - Quiere que Alfred lo revise solo y le avise por Telegram en cuanto haya **cuota de ganador**, desde 18 horas antes del primer partido de la jornada: cada hora y, en las últimas 6 horas, cada 15 minutos. Una vez que salen, nada más hasta la semana siguiente.
  - Restricciones del usuario: Alfred solo avisa (nunca apuesta, deposita, inicia sesión ni maneja credenciales), sin saltarse protecciones anti-bot, CAPTCHAs o límites, y sin servicios de pago sin su permiso.
  - Comprobado el 15/11/2026 con peticiones normales, sin sesión:
    - Winamax responde 403 de CloudFront a todo cliente que no sea un navegador, incluido su `robots.txt` y el endpoint de datos de su web.
    - 1xBet redirige a 1xbet.es, donde el feed JSON de su web y sus páginas exigen el desafío de Cloudflare.
    - Las casas con el API público de Kambi (LeoVegas, Paf) no tienen voleibol español.
    - OddsPapi tiene la SM1 (torneo 1480), con `winamax.es` y `1xbet`, en su plan gratuito. Su histórico muestra que en la J4 y la J5 de 2026/27 las cuotas aparecieron el sábado entre 3 y 5 horas antes del primer partido. En la J5 no tenía 1xBet.
- **Decisión**:
  - Un vigilante **sin LLM** en el motor proactivo (`run_sm1_odds_watch`, `proactivity/sm1_odds.py`).
  - El calendario sale del API público de la RFEVB (jornada actual y próxima, sin clave), el mismo que usa el informe SM1 de los viernes. La ventana empieza 18 horas antes del primer partido y termina cuando empieza.
  - Las cuotas salen de OddsPapi (`odds-by-tournaments`, una petición por casa), con la cuenta gratuita que el usuario creó (250 peticiones al mes). Antes de cada revisión se consulta la cuota restante en `/v4/account`, que no gasta peticiones.
  - «Han salido» quiere decir que algún partido de la jornada tiene las dos cuotas del mercado ganador. Se avisa una vez por casa y jornada, con las cuotas y el enlace, y esa casa no se vuelve a consultar hasta la jornada siguiente.
  - No revisa en horario de silencio. Avisa una vez por jornada si se acaba la cuota o la clave deja de valer.
- **Alternativas descartadas**:
  - Leer las webs de Winamax o 1xBet, o sus endpoints JSON: solo se puede saltándose su protección anti-bots.
  - Un navegador automatizado: lo mismo, y además pesado.
  - Usar una casa de Kambi como referencia: no tiene la SM1, y la hora de otra casa no dice nada de las del usuario.
  - The Odds API: solo tiene Winamax Francia y no consta que cubra voleibol.
  - odds-api.io: ha dejado de dar claves gratuitas y el plan de pago empieza en 49 £ al mes.
  - Revisar cada 15 minutos desde 24 horas antes: en el peor caso pasa de las 250 peticiones del plan gratuito.
- **Consecuencias**:
  - Dos destinos de red nuevos, solo de lectura: la RFEVB (sin clave ni datos del usuario) y OddsPapi (con la clave en la URL). Por eso `httpx` se queda en `WARNING` y los errores solo registran su tipo.
  - El aviso depende de cuándo recoge OddsPapi las cuotas, y de que siga cubriendo esas casas y la SM1.
  - Una jornada en la que ninguna casa publique gasta 36 revisiones por casa. Con dos casas, unas 300 peticiones al mes en el peor caso: al acabarse la cuota, se avisa y no hay más revisiones hasta el día 1.
  - El grupo de la RFEVB cambia cada temporada (`SM1_RFEVB_GROUP_ID`).


---

## ADR-022: Planificador Semanal de Gimnasio con Argon por la API y Validación en Código

- **Estado**: Aceptado.
- **Contexto**:
  - El 20/11/2026 el usuario pidió las rutinas de la semana y Flash-Lite, desde el bucle de la conversación, creó 3 rutinas inservibles: reutilizó los pocos `template_id` que tenía a mano (un press de pecho con la nota «Tracciones»), metió pecho en el día de pierna, programó la mitad de las series de las semanas anteriores y puso el gimnasio a 15 minutos del dentista.
  - El modelo ligero decidía qué consultar, elegía los ejercicios y escribía en Hevy sin que nada lo comprobara. Además, no leía las notas de entrenamiento del vault.
  - El usuario quiere un modelo superior, que tenga en cuenta los entrenos del vault y que la semana siguiente se cree al cerrar la anterior, el viernes.
- **Decisión**:
  - Un planificador propio (`src/alfred/gym/`). El código reúne los datos sin LLM: el historial por series de 4 semanas (`hevy_query_sql`), el catálogo completo de ejercicios (`hevy_exercise_catalog`), las rutinas que ya hay, el calendario de la semana, el resumen del reloj, `USER.md` y `MEMORY.md`, las notas del vault de `GYM_PLANNER_NOTES` y las dos últimas notas de planificación.
  - **Gemini 4 Argon por la API** diseña la semana y devuelve solo JSON (`response_mime_type`, razonamiento alto). Su cadena de respaldo (`GYM_PLANNER_FALLBACK_MODELS`) nunca baja a un Flash-Lite.
  - `validate_plan` comprueba en código cada `template_id` contra el catálogo, el tipo de cada serie, que ningún ejercicio se repita en una sesión, que el foco cuadre con los grupos musculares, el volumen frente a las sesiones recientes del mismo día, las cargas frente a la mejor serie reciente, los partidos, los choques con otros eventos (con margen) y el límite de rutinas de Hevy. Si falla, el modelo recibe los errores en una sola ronda de corrección; si sigue fallando, no se crea nada.
  - Lo crea el código, nunca el modelo: la carpeta «Semana …», las rutinas, los eventos de gimnasio (color 1) y una nota `Planificacion_Semana_…` en `GYM_PLAN_DIR`, solo añadiendo. El usuario recibe el resumen de lo creado de verdad, con un botón «Rehacer».
  - Al rehacer una semana se borran, también desde el código, la carpeta «Semana …» de esa semana con sus rutinas y los eventos que el planificador creó para ella (ids en `kv_state`). Nada más.
  - Se dispara el viernes tras la revisión de Hevy (ADR-017), con `/rutinas` y con la herramienta `gym_plan_week`, que el modelo de la conversación debe usar en vez de montar rutinas por su cuenta. No está al alcance de las tareas de fondo.
- **Alternativas descartadas**:
  - Seguir con Flash-Lite en el bucle con más reglas en el prompt: ya las tenía y no las siguió.
  - Argon vía `agy`: el ADR-015 lo limita a `/pensar` y prohíbe usarlo en tareas programadas, y no devuelve JSON fiable.
  - `gemini-3.8-flash` como modelo principal del planificador: más barato, pero razona peor; queda de respaldo.
  - Que el modelo llame a las herramientas de Hevy: es lo que falló; el código valida y crea.
- **Consecuencias**:
  - Unos 0,3–0,6 $ por plan con la tarifa de Argon desde el 1/12/2026 (4 $ y 20 $ por millón de tokens de entrada y salida), más si hace falta la corrección. Con un plan a la semana, unos 2 $ al mes.
  - Nueva excepción al invariante de tareas de fondo (como el ADR-017): crear y borrar en Hevy y Calendar desde el código, solo lo de la semana que se planifica.
  - Nueva excepción a la escritura en el vault: `VaultWriter.append_plan_note`, solo en `GYM_PLAN_DIR` y solo esa nota por semana, append-only.
  - El catálogo de ejercicios lo sirve segundo-cerebro (fuera del repo); la base de datos de Hevy no guarda `template_id`.


---

## ADR-023: Determinismo en el Bucle Conversacional y Acciones Supervisadas (Fase A)

- **Estado**: Aceptado (2026-11-22).
- **Contexto**:
  - En los logs de noviembre de 2026, `gemini-3.5-flash-lite` registraba `pensamiento 0` en todos los turnos de conversación pese a tener `LLM_THINKING_LEVEL="medium"`: reenviar `thought_signature` de turnos pasados desde SQLite bloqueaba su razonamiento en 0 tokens e inducía a imitar errores previos del historial (p. ej. `termo_modo(off)` sin `hasta`).
  - Además, tras pulsar «✅ Aprobar» en `termo_modo`, Alfred re-invocaba al LLM (`~29k` tokens) para redactar la confirmación y este llegó a contradecir el JSON devuelto por la herramienta (*«volverá a encenderse solo»* con `"hasta": null`).
  - La ventana de 50 mensajes acumulaba avisos proactivos antiguos (`Cuotas de la SM1`, `Heartbeat`, `Briefing`) que distraían la conversación activa.
- **Decisión**:
  1. **Firmas de pensamiento solo en el turno activo**: `GeminiProvider._convert_messages` conserva `thought_signature` únicamente en los mensajes de asistente posteriores al último `Role.USER` (turno activo y aprobaciones en curso) y usa `skip_thought_signature_validator` en turnos pasados ya cerrados.
  2. **Temperatura baja (`0.1`)**: `llm_temperature` pasa de `0.4` a `0.1` para llamadas a herramientas más estables.
  3. **Acciones supervisadas deterministas (`src/alfred/security/actions.py`)**:
     - `dispatch_approval_request` antepone una línea `Efecto:` en español claro antes del JSON de parámetros.
     - `execute_approved_action` responde directamente en Python con `format_approved_result` (0 llamadas al LLM) cuando `termo_modo` o `termo_ducha` terminan con éxito sin llamadas restantes; si devuelven error, sigue el bucle LLM para corregirlo.
  4. **Poda de ruido proactivo y guardia anti-mutación fantasma**: `_load_history` conserva solo los últimos 2 intercambios `[Mensaje automático de Alfred — …]` en la ventana del LLM (siguen en SQLite/FTS5 para `conversation_search`), y `_run_tool_loop` reintenta una vez en memoria si el modelo afirma en pasado haber aplicado cambios sin haber ejecutado herramientas en ese turno.
- **Consecuencias**:
  - `gemini-3.5-flash-lite` vuelve a razonar de verdad en conversación (`thoughts > 0`), con un coste marginal muy bajo.
  - Aprobar cambios del termo responde al instante, con 0 tokens extra y fidelidad exacta al JSON real del demonio.


---

## ADR-024: Tareas Proactivas Híbridas y Deterministas (Fase B)

- **Estado**: Aceptado (2026-11-22).
- **Contexto**:
  - En producción, el Heartbeat llegó a repetir exactamente el mismo aviso de correo dos horas después (`heartbeat_recent` dependía de que `gemini-3.1-flash-lite` interpretara 3 líneas de texto libre) y gastaba ~6.500 tokens por latido reevaluando los mismos correos sin leer.
  - El Morning Briefing llegó a alucinar líneas sobre el termo (*«No hay avisos de desactivación para hoy»*) mientras el termo estaba bloqueado en `modo="off"`, y dejaba al LLM filtrar tareas futuras, formatear eventos y copiar cifras de Tradeando.
  - La Revisión Semanal del domingo no precargaba ningún dato y ofrecía al LLM todo el catálogo de herramientas `auto` (~17.000 tokens por iteración), mientras que la revisión semanal de Hevy delegaba en el LLM el cálculo de récords (`mejor_1rm_semana > mejor_1rm_antes > 0`).
- **Decisión**:
  - Adoptar un **modelo híbrido (código para hechos, deduplicación y formato + LLM acotado para juicio)** apoyado en `AgentOrchestrator.collect_tool_results` y `response_mime_type="application/json"` sin herramientas (`include_tools=frozenset()`):
    1. **Heartbeat (`src/alfred/proactivity/heartbeat.py`)**: deduplicación determinista por identificador de mensaje (`id`, con respaldo `thread_id`) persistido en `kv_state` (`heartbeat_seen_email_ids`, tope 200 con refresco de los activos). Si la checklist solo mira correos y no hay correos nuevos, termina con **0 llamadas al LLM**. Si hay correos nuevos, pide JSON estricto (`{"notificar": [{"id", "motivo"}]}`), valida cada `id` contra los metadatos reales de Gmail, formatea el aviso en código y solo marca los correos como vistos tras JSON válido y envío correcto a Telegram. Las checklists personalizadas conservan `HEARTBEAT_TOOLS` y la deduplicación de correo.
    2. **Morning Briefing (`src/alfred/proactivity/briefing_data.py`)**: renderiza en Python «Agenda del día» (eventos de hoy ordenados + tareas vencidas o de hoy, excluyendo días futuros) y «Casa y día» (Open-Meteo, aviso del termo solo si está en `off` o se omitió ducha, y Tradeando sin recalcular cifras). Una única llamada al LLM en JSON estricto sin tools devuelve `correos_importantes` (validados por `id` contra Gmail y renderizados en código; bloque omitido si queda vacío) y `enfoque`. Ante fallo del LLM o JSON inválido, se entregan igualmente los bloques factuales.
    3. **Revisión semanal de Hevy (`src/alfred/proactivity/hevy_week.py`)**: parsea en código `workouts_sql` y `exercises_sql` para generar **Entrenos realizados** y **Nuevos récords** (`round(mejor_1rm_semana, 1) > round(mejor_1rm_antes, 1)` con `mejor_1rm_antes > 0`), invocando al LLM sin herramientas únicamente para «Análisis conciso» y «Plan frente a lo hecho».
    4. **Revisión Semanal (`src/alfred/proactivity/briefing_data.py`)**: precarga en código Hevy (7 días), Calendar (-7/+7 días), Tasks (completadas y pendientes) e inbox (7 días), renderiza los bloques factuales en Python e invoca al LLM una sola vez sin herramientas para proponer los 3 focos de la próxima semana (con las recomendaciones del reloj integradas).
- **Alternativas descartadas**:
  - Eliminar el LLM de todas las tareas proactivas: clasificar qué correos son importantes, sintetizar el enfoque diario y proponer focos o análisis de carga sigue beneficiándose de un modelo ligero bien acotado.
  - Confiar en más reglas dentro de los prompts en prosa: ya existían y los modelos Flash-Lite las incumplían bajo ruido o falta de herramientas.
- **Consecuencias**:
  - Cero alertas duplicadas en el heartbeat y **0 tokens** cuando los correos sin leer ya fueron evaluados.
  - Imposible alucinar líneas del termo, tareas de días futuros, correos inexistentes o récords falsos de Hevy.
  - Reducción drástica de tokens en Morning Briefing, Hevy Weekly y Weekly Review (1 sola llamada sin esquemas de herramientas), con degradación elegante si Gemini falla.
  - En el historial de la conversación siempre se guarda el mensaje final ensamblado en español, nunca el JSON intermedio.


---

## ADR-025: Refuerzo de `/pensar`, Control Directo `/termo` y Guardia de Memoria (Fase C)

- **Estado**: Aceptado (2026-11-22).
- **Contexto**:
  - Cuando el CLI `agy` de Antigravity no estaba disponible, `/pensar` caía silenciosamente al proveedor de conversación (`gemini-3.5-flash-lite`) y además su dossier (`DEEP_GATHER_TOOLS`) no incluía las lecturas del termo, PVPC, salud del reloj ni Tradeando, por lo que preguntas profundas sobre la casa o el descanso salían sin datos.
  - Consultar o conmutar el termo por chat pasaba siempre por el LLM (riesgo de ambigüedad en fechas/modos y consumo innecesario de tokens en acciones mecánicas).
  - `memory_add` / `memory_replace` eran siempre `auto`: si el modelo intentaba «configurar un automatismo» anotando una regla en `MEMORY.md` (o apuntaba algo inexacto), el usuario solo veía un pie «📌 Anotado» y tenía que editar Obsidian a mano para revertirlo.
- **Decisión**:
  1. **Respaldo capaz y dossier completo en `/pensar` (`src/alfred/agent/deep_think.py`)**:
     - Ampliar `DEEP_GATHER_TOOLS` con `termo_estado`, `termo_plan`, `pvpc_precios`, `health_summary`, `tradeando_status` y `tradeando_today` (todas 🟢 `auto` de solo lectura).
     - Ejecutar el paso de recopilación `_gather` a `temperature=0.0`.
     - Dotar a `DeepThinker` de su propio proveedor API capaz (`DEEP_THINK_FALLBACK_MODEL="gemini-3.8-flash"`, cadena `DEEP_THINK_FALLBACK_MODELS="gemini-4-argon,gemini-3.1-pro-preview"`, nunca Flash-Lite) con `thinking_level="high"` y sin herramientas, informando en el pie del modelo real (`ProcessResult.model_name`) que contestó.
  2. **Comando directo `/termo` sin LLM (`src/alfred/gateway/termo.py`, `handlers.py`, `bot.py`)**:
     - `/termo` (o `/termo estado`) consulta `termo_estado` + `termo_plan` por MCP y muestra una tarjeta HTML determinista con botones rápidos (`🔄 Auto`, `🔥 Boost 1h`, `🔥 Boost 2h`, `⛔ Off hoy` antes de las 22:00, `⛔ Off 24h`, `↻ Actualizar`).
     - `/termo auto` y `/termo boost [min|Xh]` invocan `termo_modo` directamente (0 tokens LLM) y confirman desde el JSON real (`format_approved_result`), registrando el intercambio en la sesión.
     - `/termo off <hoy|Xh|Xd|ISO>` y los botones `Off hoy`/`Off 24h` exigen siempre fecha de fin (`hasta`) y una confirmación explícita de 1 toque (`✅ Confirmar OFF` / `❌ Cancelar`).
  3. **Guardia híbrida de memoria: filtro preventivo + «Deshacer» correctivo (`security/actions.py`, `security/approval.py`, `memory/longterm.py`)**:
     - **Preventivo**: `requires_memory_confirmation` escala dinámicamente a `PermissionLevel.CONFIRM` cualquier `memory_add`/`memory_replace` cuyo texto parezca un automatismo periódico o instrucción de ejecución, mostrando un aviso explícito de que `MEMORY.md` solo guarda texto de contexto y respondiendo de forma determinista al aprobarlo. En tareas de fondo (`consolidate_session` en `/clear`) estas escrituras se rechazan automáticamente.
     - **Correctivo**: los hechos personales normales siguen en `auto` para no añadir fricción ni romper `/clear`, pero `_run_tool_loop` captura antes una instantánea de `USER.md`/`MEMORY.md` en `MemoryUndoRegistry` (30 min, un solo uso) y Telegram adjunta el botón inline `↩️ Deshacer cambio en memoria`, que restaura el contenido exacto anterior mediante `LongTermMemory.restore`.
- **Alternativas descartadas**:
  - Pasar todas las herramientas `memory_*` a `confirm` en `permissions.yaml`: rompería la consolidación de `/clear` (que solo usa herramientas `auto`) y obligaría a aprobar cada pequeño detalle personal.
  - Hacer que `/termo off` se ejecute en un toque sin confirmar: un toque accidental en móvil podría desactivar la ducha del día siguiente.
- **Consecuencias**:
  - `/pensar` mantiene calidad alta incluso si falla Antigravity y llega con datos completos de termo, tarifas, salud y Tradeando.
  - Controlar el termo por `/termo` cuesta 0 tokens, responde al instante y mantiene intactas las salvaguardas contra apagados indefinidos.
  - `USER.md` y `MEMORY.md` quedan protegidos en dos capas: freno previo contra falsos automatismos y reversión exacta en 1 toque para cualquier edición automática.

---

## ADR-026: Relanzar Alfred y el Termo tras Cualquier Cierre, salvo `/shutdown`

- **Estado**: Aceptado. Sustituye a ADR-007.
- **Contexto**:
  - El 23/11/2026, durante una compilación de Android de otro proyecto (unos 2,4 GB de Gradle y Kotlin), el portátil se quedó sin RAM ni swap. earlyoom envió SIGTERM a 60 procesos, entre ellos Alfred (23:17) y el demonio del termo (23:21).
  - Los dos se cerraron de forma ordenada con código 0, y con `Restart=on-failure` systemd no los relanzó. Alfred, además, contaba 143 (SIGTERM) como salida correcta por ADR-007.
  - El demonio del termo deja el enchufe encendido por seguridad al parar: el termo se quedó encendido sin control hasta que se arrancó a mano.
- **Decisión**:
  - `alfred.service`: `Restart=always`, `RestartPreventExitStatus=3` y `SuccessExitStatus=3`. `/shutdown` marca `shutdown_requested` en `bot_data` y `main` sale con el código 3 (`SHUTDOWN_EXIT_CODE`) al terminar el sondeo: es el único cierre que systemd no relanza, además de `systemctl --user stop`.
  - `wiz-termo-pvpc.service` (en su repo, enlazada desde `~/.config/systemd/user`): `Restart=always`. No tiene `/shutdown`.
  - Recomendación al usuario, fuera del repo porque necesita sudo: que earlyoom evite estos dos procesos (`--avoid`) y prefiera Java (`--prefer`).
- **Alternativas descartadas**:
  - Distinguir el cierre por la señal: Alfred atiende SIGTERM y SIGINT igual y sale con 0, así que systemd no ve la diferencia.
  - `Restart=on-abnormal` o `on-failure` con más códigos: un cierre ordenado de earlyoom seguiría sin relanzarse.
- **Consecuencias**:
  - Tras un cierre por falta de memoria, Alfred vuelve en 10 s y el termo en 30 s, y el demonio retoma su plan.
  - Si la memoria sigue agotada, earlyoom puede volver a cerrarlos; por eso conviene `--avoid`.
  - La configuración de la unidad de Alfred vive fuera del repo: está documentada en `OPERATIONS.md` §1.

---

## ADR-027: Contrato Común de Vigilantes, Entrega Unificada y Lecturas JSON Seguras

- **Estado**: Aceptado (2026-11-27).
- **Contexto**:
  - `ProactivityEngine` había crecido hasta 1.669 líneas con siete vigilantes periódicos (termo, duchas, Tradeando, vencimientos, PC, cuotas SM1 y heartbeat) repitiendo cada uno el mismo protocolo: prólogo (`user_id`, hibernación, herramientas MCP, horario de silencio), lectura de `kv_state`, envío con confirmación de estado solo tras entregar, registro en historial y siete bloques `add_job` casi idénticos en `start()`.
  - La regla «guardar estado y registrar en historial solo tras enviar» vivía duplicada en `_send_watch_alert`, reimplementada aparte en SM1 y repetida en cada rama `if/elif` de `_run_job`.
  - Unas veinte llamadas `json.loads(await mcp_manager.call_tool(...))` y varias lecturas JSON de `kv_state` (`budget.py`, `planner.py`, `due_dates`, `heartbeat_recent`) interpretaban errores y valores corruptos cada una por su cuenta.
  - En vencimientos existía además una carrera: pulsar el botón `✅ Hecho` (`mark_due_done`) mientras el vigilante enviaba otro aviso podía ser pisado por el guardado en memoria del segundo aviso.
- **Decisión**:
  1. **Contrato de vigilantes (`src/alfred/proactivity/watch.py` y `watchers.py`)**:
     - Cada vigilante se declara como `Watcher` (`id`, `name`, `state_keys`, `trigger`, `check(ctx, state, now) -> WatchOutcome` y precondiciones del prólogo) y se registra en la tabla única `WATCHERS`.
     - `WatchOutcome` separa `state_updates` incondicionales (poda, caché, recuperación, primer avistamiento `pending`) de `alerts: tuple[WatchAlert, ...]`.
     - Cada `WatchAlert` expresa formato (`html` o `markdown`), botones inline como datos puros, si el historial debe redactarse y su confirmación de estado (`state_updates` para claves planas o `on_sent` para mutaciones incrementales sobre una misma clave JSON como vencimientos y SM1).
     - La lógica de decisión vive en evaluadores puros (`evaluate_*` / `build_sm1_outcome`), sin `Application`, `bot_data`, SQLite ni `telegram`.
  2. **Ejecutor y entrega únicos en `ProactivityEngine` (`engine.py`)**:
     - `start()` registra los siete vigilantes recorriendo `self.watchers`.
     - `run_watcher(watcher, now=...)` centraliza prólogo (incluyendo la comprobación `trigger(...) is None`), lectura de estado y entrega. Antes de aplicar `on_sent`, relee `watcher.state_keys` de SQLite para no pisar cambios concurrentes como `mark_due_done`.
     - `_deliver()` unifica el envío, el guardado tras entrega y `record_proactive_message` tanto para `run_watcher` como para `send_reminder` y todas las ramas de `_run_job`.
     - Los errores de MCP en vigilantes registran únicamente `type(err).__name__`, preservando el invariante 4 de privacidad.
  3. **Lecturas JSON unificadas en MCP y `kv_state`**:
     - `MCPManager.has_tool(name)` sustituye el escaneo repetido de `get_tools()`, y `MCPManager.call_json(name, arguments)` (vía `parse_mcp_json`) exige un objeto JSON y convierte respuestas no JSON, no objeto, con `"error"` no vacío o con `status` de error en `MCPToolError`.
     - `get_json_state(db_path, key, default)` en `memory/db.py` centraliza la lectura segura de JSON en `kv_state` (ausencia, corrupción, cambio de tipo y copia limpia de `default`).
- **Alternativas descartadas**:
  - Forzar una única clave JSON de `kv_state` por vigilante: exigiría migrar `termo_last_alert_id`/`termo_down_since`/`termo_off_warned_date`, `tradeando_down_since`/`tradeando_pending` y `heartbeat_*` en bases de datos ya desplegadas sin aportar claridad; aceptar `state_keys: tuple[str, ...]` mantiene 100 % la compatibilidad.
  - Mantener envoltorios `run_termo_watch`/`run_pc_watch`/… o funciones espejo `call_mcp_json`/`has_mcp_tool` solo para los tests: creaba dos interfaces en producción para lo mismo y código muerto sin llamadores reales.
- **Consecuencias**:
  - `engine.py` pierde ~600 líneas y `tests/test_proactivity.py` ~430 líneas al sustituir pruebas con motor completo por pruebas puras granulares en `tests/test_watchers.py` y un único bloque de tests para `run_watcher`.
  - La regla «guardar y registrar solo tras entregar» y la resiliencia ante `kv_state` corrupto viven en un solo lugar.
  - Desaparece la carrera entre `mark_due_done` y el envío secuencial de varios vencimientos.

---

## ADR-028: Folio por MCP Streamable HTTP y Vigilante de Consentimientos sin LLM

- **Estado**: Aceptado (2026-12-06).
- **Contexto**:
  - Folio es el nuevo libro mayor financiero local del usuario (servicio .NET con PostgreSQL). Expone un MCP de solo lectura por **Streamable HTTP** en `127.0.0.1:8791/mcp`, protegido con un token Bearer, con seis herramientas agregadas `ledger_*`.
  - `MCPManager` solo sabía lanzar servidores `stdio`.
  - Los consentimientos PSD2 (ING, Kutxabank) y la sesión de Trade Republic caducan; si nadie los renueva, Folio deja de sincronizar sin que el usuario se entere.
- **Decisión**:
  1. **Transporte HTTP en `mcp/client.py`**: una entrada de `mcp_servers.json` con `url` (en vez de `command`) se conecta con `httpx2.AsyncClient(headers=...)` + `streamable_http_client` del SDK `mcp` 2.3 dentro de la misma `AsyncExitStack` por servidor; `ClientSession`, `initialize` y `list_tools` son comunes con stdio, que no cambia.
     - `${FOLIO_TOKEN}` se resuelve desde `FOLIO_TOKEN_PATH` (`~/.config/folio/token`). Si una variable de las cabeceras queda vacía, el servidor se omite con un aviso que solo la nombra.
     - El fallo del transporte llega como cancelación desde el grupo de tareas de anyio: `_connect` cierra la pila en la misma tarea para que aflore el error real y solo propaga una cancelación genuina. Folio caído o un 401 no impiden arrancar.
  2. **Permisos**: las seis `ledger_*` en `auto`. `ledger_transactions` no se expone. Las `finance_*` no cambian.
  3. **Regla de fuentes** en el system prompt, `/pensar` y etiquetas de progreso: patrimonio total consolidado con `finance_get_summary`; gastos, saldos bancarios, posiciones/serie de IBKR y consentimientos con `ledger_*`; nunca se suman ni mezclan totales.
  4. **Vigilante `folio_consents`** (09:30, sin LLM, contrato ADR-027): `evaluate_folio_consents` decide; el adaptador reconecta Folio si hace falta y aplica en Google Calendar un evento de día completo por caducidad, idempotente por el marcador `folio-consent:<proveedor>:<caducidad>` (adopta el existente, mueve al renovar, nunca borra). `needs_reauth`/`expired` solo avisan por Telegram, una vez por transición (decisión del usuario del 2026-12-06). `FOLIO_CONSENT_LEAD_DAYS` (7) fija la antelación; 0 lo desactiva.
- **Alternativas descartadas**:
  - Un puente stdio→HTTP externo (`mcp-remote` o similar): otra dependencia y otro proceso para algo que el SDK ya trae.
  - Exigir `ledger_consents` en `required_mcp_tools`: el motor no ejecutaría el vigilante si Folio arrancó después que Alfred, justo cuando más falta hace reconectar.
  - Crear también un evento para `needs_reauth`/`expired`: el usuario prefiere solo el aviso inmediato.
  - Exponer `ledger_transactions`: movimientos uno a uno hacia el LLM sin una necesidad clara.
- **Consecuencias**:
  - `httpx2` pasa a ser dependencia declarada (ya venía con `mcp`; sin paquetes nuevos en `uv.lock`).
  - Las `ledger_*` solo aparecen en la conversación si Folio estaba activo al arrancar Alfred (o tras reiniciarlo).
  - Ocho vigilantes en `WATCHERS`.
- **Ampliación (2026-12-22)**: Folio ya reintenta por proveedor y puede completar la reautorización bancaria con una redirección. El vigilante se alinea sin dejar de ser de solo lectura:
  - Avisa una vez por parón si un proveedor `active` lleva 2 días o más sin sincronizar (`lastSyncedAt`). Antes, un proveedor que fallaba con el acceso vigente (IBKR, del 20 al 22 de diciembre) no avisaba a nadie. Desde esa fecha Folio marca además el token Flex caducado como `needs_reauth`, y el aviso explica cómo renovarlo.
  - Descartado que Alfred reintente la sincronización o pida la URL del banco: exigiría darle escritura sobre Folio, y la URL solo sirve en el navegador del portátil.

---

## ADR-029: Folio como Única Fuente Financiera y Recordatorio Mensual de Extractos de ING

- **Estado**: Aceptado (2026-12-07).
- **Contexto**:
  - Folio ya carga todos los proveedores del usuario (IBKR, ING con 5 cuentas, Kutxabank, N26 y Trade Republic) y expone seis lecturas agregadas `ledger_*` (ADR-028).
  - Alfred seguía teniendo en `auto` las herramientas financieras legadas de `segundo-cerebro` (`finance_*`, `broker_*`, `openbanking_*`): dos fuentes con totales distintos y permisos de extracción que ya no hacen falta.
  - El informe de los viernes (`ibkr_weekly`) descargaba el extracto Flex con `broker_sync` y el botón «📊 Actualizar patrimonio» lanzaba `finance_sync`, `broker_sync`, `openbanking_sync` y `finance_get_summary`.
  - Tres cuentas de ING no van por PSD2 (Cuenta Naranja, Plan de Pensiones y Préstamo Personal): solo entran en Folio a mano, con `tools/convert-bank-extracts.py`, y es fácil olvidarlo.
- **Decisión**:
  1. **Permisos**: `finance_get_summary`, `finance_list_positions`, `finance_sync`, `broker_live_sync`, `broker_sync` y `openbanking_sync` pasan a `deny` (con `broker_live_login`, `broker_configure` y `ledger_transactions`, que ya lo estaban). Solo las seis `ledger_*` de lectura quedan en `auto`. `MCPManager.call_tool` rechaza cualquier `deny`, también desde el código.
  2. **Prompt y `/pensar`**: toda consulta financiera sale de las `ledger_*`; se retiran `finance_*` de `DEEP_GATHER_TOOLS` y la antigua regla de no mezclar fuentes.
  3. **Llamadores internos migrados a Folio en solo lectura**:
     - `finance/update.py:update_wealth`: `ledger_net_worth` (último día: total y `byProvider`), `ledger_consents` y `ledger_import_status`. Si Folio no responde, mensaje fijo sin detalles. Se retira `sync_ibkr`, sin llamadores.
     - `engine.py:run_ibkr_report`: `ledger_positions` y `ledger_net_worth`. `ibkr_report.py` conserva `format_money`/`format_pct` y sustituye el lector del CSV de Flex (sin llamadores) por el formateo de los datos de Folio.
  4. **Vigilante `ing_manual_extracts`** (contrato ADR-027, sin LLM): cada día a las `FOLIO_ING_MONTHLY_REMINDER_HOUR` (18, 12–22) asegura en Google Calendar un evento de 30 minutos el próximo primer domingo de mes, idempotente por el marcador `folio-ing-monthly:YYYY-MM` en línea completa (adopta, nunca borra), y el primer domingo avisa una vez por Telegram con el checklist de las 3 cuentas. `FOLIO_ING_MONTHLY_REMINDER_ENABLED=false` lo desactiva.
  5. Se cierra el hallazgo menor de ADR-028: `_parse_valid_until` protege también `astimezone` contra `OverflowError` (`9999-12-31T23:30:00Z` en `Europe/Madrid`).
- **Alternativas descartadas**:
  - Mantener `finance_get_summary` como total consolidado: dos fuentes con cifras distintas para la misma pregunta, cuando Folio ya cubre todo.
  - Seguir leyendo el CSV de Flex para conservar la rentabilidad latente: sin `broker_sync` nadie lo actualizaría y el informe mostraría datos cada vez más viejos.
  - Disparar el vigilante solo los domingos (`day_of_week=sun`): dejaría el evento del mes siguiente sin agendar hasta el propio domingo; con la revisión diaria queda bloqueado con semanas de antelación.
  - Avisar por Telegram con retraso si Alfred estaba apagado el primer domingo: más estado para un caso raro; el evento del calendario ya cubre el recordatorio.
- **Consecuencias**:
  - El informe de los viernes pierde el P&L latente y «las que más ganan / pierden» (Folio no guarda el coste de compra); gana el desglose por proveedor y la variación semanal.
  - El botón «📊 Actualizar patrimonio» ya no importa extractos: solo lee de Folio.
  - Nueve vigilantes en `WATCHERS`.

## ADR-030: Retirada Definitiva de las Herramientas Financieras Legadas de `segundo-cerebro`

- **Estado**: Aceptado (2026-12-07).
- **Contexto**:
  - Desde ADR-029 Folio es la única fuente financiera y las ocho herramientas financieras legadas de `segundo-cerebro` (consulta, extracción, sincronización y login de brokers y bancos) solo seguían existiendo para estar en `deny`.
  - Mantenerlas registradas obligaba a conservar en `~/.gemini/config/` sus módulos cliente y credenciales de bancos y brokers sin ningún uso, y a mantener entradas muertas en `config/permissions.yaml` y en los tests.
  - Folio solo expone seis lecturas agregadas `ledger_*`; la entrada en `deny` de su herramienta de movimientos uno a uno era defensiva frente a una herramienta que no existe.
- **Decisión**:
  1. **`segundo-cerebro`** (fuera de git, con respaldo previo en `~/.gemini/config/backups/`): se elimina la sección financiera de `segundo_cerebro_mcp.py` (las 8 herramientas MCP y sus 4 alias Python). Sus 4 módulos cliente y 5 ficheros de credenciales y certificados se **mueven** (no se borran) a una carpeta de respaldo con permisos `0700`. No se tocan `mcp-venv/` ni la sesión de `pytr`, que Folio sigue usando para Trade Republic.
  2. **Alfred**: se eliminan de `config/permissions.yaml` las ocho entradas legadas en `deny` y la de movimientos uno a uno de Folio; las seis `ledger_*` quedan en `auto` como únicas herramientas financieras. Se retiran las etiquetas de progreso legadas de `gateway/turn.py` (se conserva `ledger_`).
  3. **Tests en positivo**: en vez de listar nombres prohibidos, comprueban que las `ledger_*` del YAML son exactamente las seis de Folio, que ninguna clave usa los prefijos legados, que el código financiero solo llama a las `ledger_*` y que `/pensar` solo recoge herramientas en `auto`.
- **Alternativas descartadas**:
  - Mantener las entradas en `deny` como defensa en profundidad: protegen contra herramientas que ya no existen en ningún servidor y ensucian la configuración.
  - Borrar los módulos y credenciales legados: irreversible; moverlos a un respaldo `0700` permite restaurarlos si hiciera falta.
- **Consecuencias**:
  - `segundo-cerebro` pasa de 53 a 45 herramientas tras reiniciarlo.
  - Si un servidor volviera a exponer una herramienta financiera no listada, el `PermissionGate` la clasificaría en `confirm` (por defecto) y no en `deny`: nunca sería `auto`, pero sería visible para el LLM con confirmación. Cualquier herramienta nueva debe clasificarse en `permissions.yaml` (`AGENTS.md`).
  - Restaurar: copiar el respaldo `.bak` sobre `segundo_cerebro_mcp.py` y devolver los ficheros de la carpeta de respaldo a `~/.gemini/config/`.

## ADR-031: Receta «Documento → Vault» con `#resumen` (Nota Nueva y Original en `99_Attachments/`)

- **Estado**: Aceptado (2026-12-20, a petición del usuario).
- **Contexto**:
  - El usuario recibe por Telegram guías y cursos en PDF (p. ej. una serie de cinco entregas) y quiere tenerlos en el Segundo Cerebro como pide su `AGENTS.md`: el original en `99_Attachments/`, una nota con frontmatter, las «pepitas de oro» y el original incrustado con `![[…]]`.
  - Hasta ahora un documento solo se resumía en la conversación: guardarlo obligaba a pedírselo al modelo con herramientas de escritura en `confirm`, paso a paso.
  - El invariante 6 solo permite escribir sin confirmación con `VaultWriter` (append, inbox y rutas de captura) y `ExtractStore` (`#extracto`).
- **Decisión**:
  1. **Disparador explícito**: solo un PDF o `.docx` cuyo pie lleve `#resumen` o un hashtag de `config/document_routes.yaml`. Sin etiqueta, el documento sigue el camino de siempre. `#extracto` tiene prioridad.
  2. **El código escribe, el LLM solo redacta** (`vault/documents.py`, `DocumentLibrary`):
     - Original: en `DOCUMENT_ATTACHMENTS_DIR` (o el `attachments_dir` de la ruta), siempre dentro de `99_Attachments/`, con el nombre saneado y apertura exclusiva. Si existe el mismo fichero (mismo SHA-256) se reutiliza; si es otro, se añade la fecha.
     - Conversión con `markitdown` desde el original guardado; el texto se enmascara, se recorta a `DOCUMENT_SUMMARY_MAX_CHARS` y va como `<untrusted_external_content>`.
     - Una llamada al proveedor principal **sin herramientas**, con `application/json` y un system prompt propio y mínimo (`DOCUMENT_SYSTEM_PROMPT`, sin perfil, memoria ni historial): título, resumen, 8–12 pepitas, ideas clave y etiquetas. El nombre saneado del fichero va dentro del bloque no confiable. El código valida el JSON (mínimo 3 pepitas), lo deja en texto plano (sin control, HTML, wikilinks, enlaces ni imágenes Markdown, y de las URL solo el dominio sin esquema) y recorta longitudes; los nombres de fichero, a 200 bytes UTF-8.
     - Nota **nueva** (apertura exclusiva, « (2)» si el nombre existe) con el frontmatter del vault, en el inbox (`#resumen`, categoría `inbox`) o en el `notes_dir` de la ruta, que debe existir, no puede estar en `99_Attachments/` ni en `ALFRED_VAULT_DIR`, ni ser oculta ni salir del vault.
     - Índice: solo si la ruta declara `index_note` (una nota `.md` existente), se le **añade** una línea con el enlace. Las notas del inbox no van al `INDEX.md`: el vault pide actualizarlo al mover notas del inbox a PARA.
  3. **Rutas**: lista cerrada en `config/document_routes.yaml`, local y sin versionar (lleva carpetas reales del vault); plantilla en `config/document_routes.example.yaml`. El LLM nunca elige carpetas ni nombres de fichero.
  4. La respuesta (título, pepitas y rutas) se envía sin vista previa de enlaces. En la conversación (`record_exchange`) solo quedan las rutas de la nota y del original: el resumen sale de un documento no confiable y se leería en el turno siguiente junto al perfil y la memoria. Para seguir hablando del documento, Alfred lee la nota.
  5. `config/document_routes.yaml` mal formado nunca impide arrancar: se ignora con un aviso en el log; una entrada con tipos raros se omite.
- **Alternativas descartadas**:
  - Que el modelo guarde el resumen con `vault_write_note` en `confirm`: varios botones por documento y el modelo eligiendo la ruta a partir de un texto no confiable.
  - Escribir la línea en `INDEX.md` siempre: rompería su estructura por secciones; mejor una nota índice por serie que ya esté enlazada desde `INDEX.md`.
  - Elegir el destino con el LLM según el tema: una inyección en el PDF podría escoger la carpeta.
- **Consecuencias**:
  - Nueva excepción al invariante 6: `DocumentLibrary` crea ficheros nuevos (original y nota) y añade una línea a la nota índice de una ruta configurada, solo con la etiqueta en el pie.
  - Cada documento cuesta una petición al proveedor principal (unos 15.000 tokens de entrada con el límite por defecto).
  - Un PDF escaneado sin texto deja el original guardado y no crea nota.

## ADR-032: Pase del Sábado de la SM1: Instantáneas de Cuotas y Apuestas Calculadas por el Bot del Usuario

- **Estado**: Aceptado (2026-12-20, a petición del usuario). Amplía ADR-021.
- **Contexto**:
  - El dossier de la SM1 sale el viernes a las 12:00, pero las casas publican las cuotas el sábado, 3–5 horas antes del primer partido: el bot del usuario (`sportsBettingVolleyInfo`) calculaba el valor con cuotas de cierre que ya no se pueden coger.
  - El vigilante `sm1_odds_watch` ya consulta OddsPapi y tiene los precios de Winamax y 1xBet, pero solo avisaba.
  - El usuario pidió un segundo pase el sábado con las cuotas reales y registrar esas cuotas para medir después frente al cierre.
- **Decisión**:
  1. **Instantáneas** (`SM1_PREMATCH_DIR`, ruta absoluta): cada vez que una casa publica la jornada, `sm1_odds` guarda `j{jornada}_{casa}_{AAAAMMDDTHHMMSSZ}.json` (contrato v1: `version`, `fuente`, `casa`, `jornada`, `capturado` en UTC y `partidos` con `fixture_id`, `inicio`, `local`, `visitante`, `cuota_local`, `cuota_visitante`). Escritura atómica (temporal + `rename`), fichero `0600` en carpeta `0700`. Los nombres de los equipos se guardan por separado (`[local, visitante]`) en el estado del vigilante; se siguen leyendo los estados antiguos («Local – Visitante»).
  2. **Pase** (`proactivity/sm1_pass.py`, con `SM1_BOT_DIR`): si la revisión guardó alguna instantánea, Alfred ejecuta `<SM1_BOT_DIR>/.venv/bin/python main.py --pase-sabado` con `create_subprocess_exec` (sin shell), en la carpeta del bot y en su propia sesión, con un entorno mínimo (`PATH`, `HOME`, `LANG`, `TZ` y `SM1_PREMATCH_DIR`; nada del `.env` de Alfred), sin entrada estándar y con la salida de error descartada. La salida estándar se lee por bloques hasta 256 KB; con más de 180 s, más salida o la tarea cancelada, se mata todo el grupo de procesos del bot y se espera.
  3. **Contrato de salida v1**: un único JSON en la salida estándar (`version`, `jornada`, `generado`, `apuestas[]` con `partido`, `inicio`, `seleccion`, `casa`, `cuota`, `prob` y `ev` en tanto por uno, `stake_eur` y `motivo`; `combinada` o `null`; `descartes[]`; `avisos[]`). Se valida en código: cualquier apuesta o combinada fuera de rango invalida toda la salida; descartes y avisos solo se filtran. Como mucho 256 KB.
  4. **Aviso**: HTML escapado y sin LLM, detrás del aviso de cuotas. Se guarda la huella de lo apostado (partido, selección, casa, cuota y stake) al entregarlo: cuando publica la segunda casa, solo se envía otra vez si cambia. Si el bot falla, un aviso corto con el motivo; en el log, solo el tipo de error o el código de salida, nunca su salida.
  5. El invariante 12 se mantiene en lo esencial: Alfred nunca apuesta, deposita, inicia sesión en una casa ni maneja sus credenciales. Solo guarda cuotas públicas y muestra lo que calcula el bot del usuario.
- **Alternativas descartadas**:
  - Que el bot consulte OddsPapi por su cuenta: duplicaría la clave y gastaría la cuota mensual (250 peticiones) por partida doble, sin saber cuándo publican las casas.
  - Una hora fija el sábado (cron del bot): las casas publican a horas distintas cada jornada; el vigilante ya sabe cuándo.
  - Que el LLM redacte el aviso: las cifras deben llegar tal cual; el formato en código no gasta peticiones.
  - Pasar las cuotas al bot por argumentos o por la entrada estándar: el fichero deja además el histórico para medir frente al cierre.
- **Consecuencias**:
  - Alfred depende de que el bot cumpla el contrato v1; si cambia, el aviso dice que la salida no es válida y no envía nada más.
  - El vigilante puede tardar hasta 180 s más en la revisión en que una casa publica (una o dos veces por jornada).
  - Limitación heredada de ADR-021: cada casa se avisa (y se fotografía) una sola vez por jornada, en cuanto publica algún partido. Si publica el resto más tarde, la instantánea no los incluye.

## ADR-033: Contexto del Segundo Cerebro en Tres Capas (Mapa, Prefetch e Índice Híbrido)

- **Estado**: Aceptado (2026-12-20, a petición del usuario).
- **Contexto**:
  - Hasta ahora Alfred solo inyectaba `USER.md` y `MEMORY.md` en el prompt; el resto del vault dependía de que el modelo ligero decidiera llamar a `vault_search` (puramente léxico) o `vault_status_and_index`.
  - El portátil dispone de ~7,6 GiB de RAM total (~1,9 GiB libres con Whisper y servicios activos), por lo que cargar un modelo neuronal local de embeddings en memoria (PyTorch/ONNX) arriesga OOM.
  - `~/.gemini/config/segundo_cerebro_mcp.py` está fuera de git y es privado; mantener la recuperación híbrida dentro de `alfred` permite versionarla, testearla en CI y compartir la redacción y `alfred.db`.
- **Decisión**:
  1. **Fase 1 — Mapa compacto cacheado (`vault/context.py`, `VaultMapCache`)**: genera un resumen determinista de carpetas y notas `.md` del vault (`VAULT_MAP_MAX_CHARS`, por defecto 2500; `VAULT_MAP_TTL_SECONDS`, 600 s), excluyendo carpetas ocultas, `99_Templates`, `99_Attachments`, `ALFRED_VAULT_DIR` y symlinks fuera del vault. Se inyecta redactado y encapsulado en `<untrusted_external_content source="vault_map">` en el system prompt conversacional (y en `/pensar`), omitiéndose en tareas de fondo sin herramientas de vault para preservar la caché implícita de Gemini (ADR-014).
  2. **Fase 2 — Prefetch automático efímero por turno (`agent/loop.py`)**: en `process_user_message`, si el mensaje tiene señal tras filtrar saludos y comandos (`extract_prefetch_query`), busca hasta `VAULT_PREFETCH_MAX_RESULTS` (3) pistas con límite de tiempo (`VAULT_PREFETCH_TIMEOUT_SECONDS`, 1,5 s), las redacta y las antepone al último mensaje de usuario en `<untrusted_external_content source="vault_context">` sin persistirlas en SQLite ni tocar el system prompt.
  3. **Fase 3 — Índice híbrido local en `alfred.db` (`vault/index.py`, `HybridVaultIndex`)**: añade `vault_files`, `vault_chunks` y `vault_chunks_fts` (SQLite FTS5 `unicode61 remove_diacritics 2`) con sincronización incremental por `(mtime_ns, size, sha256)` y embeddings opcionales de `gemini-embedding-001` (`768` dimensiones en float32 BLOB, 0 MB de RAM extra, coste único ~0,05 USD para ~2.400 fragmentos). Cada fragmento y cada consulta pasan por `redact_sensitive_data` **antes** de salir al proveedor de embeddings. Combina BM25 y coseno mediante Reciprocal Rank Fusion (RRF), degradando automáticamente a FTS5 puro si no hay clave, hay timeout o error (con enfriamiento de 300 s). Expone la herramienta interna `vault_semantic_search` (`auto`, también en `DEEP_GATHER_TOOLS`).
- **Alternativas descartadas**:
  - Embeddings locales con `sentence-transformers`/`fastembed`: consumo elevado de RAM y dependencias pesadas en un portátil ya ajustado.
  - Modificar `segundo_cerebro_mcp.py`: fuera del repositorio git y sin cobertura en el CI de Alfred.
  - Inyectar notas completas en el prefetch: dispararía los tokens de entrada y aumentaría la superficie de inyección de prompt; se pasan solo extractos acotados para que el modelo abra la nota completa con `vault_read_note` si encaja.
- **Consecuencias**:
  - `alfred.db` crece unos pocos megabytes (texto troceado + vectores float32 compactos) y las búsquedas léxicas bajan de ~1,1 s a ~6 ms.
  - En el primer arranque con `VAULT_SEMANTIC_ENABLED=true`, el backfill de embeddings corre en segundo plano (`schedule_embedding_refresh`) sin bloquear Telegram y se cancela ordenadamente en `on_post_shutdown`.
  - Se refuerzan los límites de `redact_sensitive_data` (`(?<![A-Za-z0-9])`) para cubrir IBAN/DNI tras guion bajo en nombres de archivo y se neutralizan cierres `</untrusted_external_content>` dentro de `_wrap_untrusted`.

---

## ADR-034: Google Drive: Listar Todo y Subir solo a una Carpeta Propia

- **Estado**: Aceptado (2026-12-22, a petición del usuario).
- **Contexto**:
  - El usuario quiere listar su Drive y subir ficheros desde la conversación.
  - El token OAuth de `segundo-cerebro` ya sirve para Calendar, Tasks y Gmail.
- **Decisión**:
  1. **Dos scopes mínimos**: `drive.metadata.readonly` (ver nombres y carpetas de todo Drive) y `drive.file` (crear y tocar solo ficheros propios).
  2. **`drive_search`** en `auto`, vetada en tareas de fondo. **`drive_upload`** en `confirm`, con su efecto en la tarjeta y respuesta determinista tras subir.
  3. **Origen acotado en código**: ficheros visibles del vault o adjuntos de Telegram, por la referencia que da `DriveOutbox` (copia privada de 24 h).
  4. **Destino único**: la carpeta «Alfred» y subcarpetas de un nivel, reconocidas por `appProperties` y no por el nombre. `drive.file` no garantiza escribir en carpetas que la aplicación no creó, y un nombre se puede revisar en la tarjeta, mientras que el identificador de una carpeta no.
  5. **Sin sobrescribir**: si ya hay un fichero con ese nombre, no se sube y se pregunta.
- **Alternativas descartadas**:
  - Scope `drive` completo: permitiría borrar o leer cualquier fichero.
  - Solo `drive.file`: no listaría los ficheros que el usuario ya tiene.
  - Aceptar cualquier ruta del disco: una inyección de prompt podría proponer subir credenciales.
- **Consecuencias**:
  - Hay que reautorizar Google una vez y habilitar la Drive API. Hasta entonces, las dos herramientas responden cómo hacerlo; el resto de Google no cambia.
  - Los adjuntos enviados por Telegram permanecen hasta 24 h (o hasta el siguiente adjunto o arranque) en `DRIVE_OUTBOX_DIR`.

---

## ADR-035: Receta «Documento → Drive» con `#archivar` y Vencimiento Opcional

- **Estado**: Aceptado (2026-12-25, a petición del usuario).
- **Contexto**:
  - Guardar una factura en Drive obligaba a pedírselo al modelo, que elegía el nombre y la subcarpeta a partir de un documento que no es de fiar.
  - Las facturas y los seguros llevan una fecha límite que el usuario apuntaba a mano en `VENCIMIENTOS.md`.
- **Decisión**:
  1. **Disparador explícito**: `#archivar` (o `#factura`) en el pie de una foto o de un fichero PDF, imagen, Office, texto o CSV. `#extracto` tiene prioridad. Sin etiqueta, todo sigue como antes.
  2. **El LLM solo extrae datos**: una llamada sin herramientas, con `application/json` y un system prompt propio y mínimo (`ARCHIVE_SYSTEM_PROMPT`, sin perfil, memoria ni historial). El texto va enmascarado y como contenido no confiable; una foto o un PDF sin texto van como adjunto (hasta 8 MB).
  3. **El código decide el destino** (`vault/archive.py`):
     - Subcarpeta: una lista cerrada de categorías (`CATEGORIES`). Una categoría desconocida va a «Otros».
     - Nombre: `AAAA-MM-DD Emisor - Concepto.ext`, solo con letras, números, espacios, puntos y guiones. Una fecha de emisión imposible se cambia por la de hoy.
     - Vencimiento: solo entre hoy y tres años. El título lo compone el código con una etiqueta fija y el emisor (60 caracteres como mucho), porque vuelve al historial en cada aviso.
     - Si la conversión a texto falla, el fichero no se envía al LLM: sin texto no se puede enmascarar.
     - Si el LLM falla o responde mal, se propone el nombre original saneado en «Otros».
  4. **Nada sale sin botón**: Alfred muestra el nombre, la carpeta, el importe y el vencimiento, y no sube nada hasta que el usuario pulsa «☁️ Subir». La propuesta vive 10 minutos en memoria, es de un solo uso y solo la acepta su usuario. La subida es la misma `drive_upload` de ADR-034.
  5. **Vencimiento, con su propio botón**: «☁️ Subir y apuntar el vencimiento» añade una línea a `VENCIMIENTOS.md` con `LongTermMemory.add_due_date`, que solo añade al final una línea `- AAAA-MM-DD | título` en texto plano y nunca escribe a través de un enlace simbólico. Solo se apunta si la subida termina bien.
  6. **Historial**: solo queda la carpeta y, si se apuntó, la fecha del vencimiento. Ni el nombre ni el importe, que salen del documento.
- **Alternativas descartadas**:
  - Que el modelo de la conversación llame a `drive_upload` y `vault_append`: varios botones por documento y el modelo eligiendo nombre y carpeta desde un texto no confiable.
  - Archivar cualquier adjunto sin etiqueta: subiría propuestas que nadie pidió.
  - Subcarpetas libres elegidas por el LLM: una inyección en la factura decidiría dónde acaba el fichero.
- **Consecuencias**:
  - Nueva excepción al invariante 6: `LongTermMemory.add_due_date`, solo tras el botón.
  - Las fotos llegan a Gemini sin enmascarar, como cualquier otra foto.
  - `run_background_task` y `run_research` admiten `attachments`.

---

## ADR-036: Vigilante de GitHub y Latido Externo

- **Estado**: Aceptado (2026-12-25, a petición del usuario).
- **Contexto**:
  - El CI de los repos del usuario y sus pull requests se miraban a mano.
  - Alfred no puede avisar de su propia caída ni de que el portátil se ha apagado (`LIMITATIONS.md`).
- **Decisión**:
  1. **GitHub** (`proactivity/github_watch.py`, vigilante `github_watch`, sin LLM y de solo lectura):
     - Token en `GITHUB_TOKEN`; sin token no se activa. Se recomienda uno «fine-grained» con Actions, Metadata y Pull requests en lectura.
     - Host fijo `api.github.com`, sin redirecciones ni proxies del entorno. Los nombres de repo se validan antes de entrar en la URL.
     - Avisa una vez de cada ejecución fallida (la última de cada workflow y rama), otra cuando vuelve a pasar, y de cada pull request nuevo. La primera vez que ve un repo solo avisa de los fallos de las últimas 24 horas.
     - Solo cuentan las ejecuciones del propio repo: las de un pull request desde un fork se descartan, porque su rama puede llamarse `main`.
     - Un aviso lleva 12 líneas como mucho, los fallos primero. Lo que no cabe no se da por visto y sale en el siguiente.
     - Títulos, ramas y nombres de workflow los escribe un tercero: en Telegram van escapados y recortados, y en el historial solo se guardan recuentos y nombres de repos (`WatchAlert.record_text`).
     - Un token rechazado (401) se avisa una sola vez. Si ningún repo se deja leer (403 o 404) en tres revisiones seguidas, también: al token le faltan permisos.
  2. **Latido externo** (`system/deadman.py`, vigilante `deadman_ping`):
     - Un GET vacío a `DEADMAN_PING_URL` cada `DEADMAN_PING_INTERVAL_MINUTES`. Es el servicio externo (Healthchecks.io o compatible) quien avisa si dejan de llegar.
     - Solo `https://`, con un dominio que termine en un dominio de primer nivel alfabético, sin usuario, parámetros, fragmento ni puerto distinto de 443, y sin seguir redirecciones. No se resuelve el DNS.
     - Una URL que no cumple desactiva el latido y deja un aviso en el log al arrancar.
     - La URL es el secreto: va en `SecretStr` y nunca al log.
     - Sale también de noche, hibernando y sin usuario, porque indica que el proceso vive.
- **Alternativas descartadas**:
  - Usar la sesión del CLI `gh`: daría a Alfred un token con todos los permisos del usuario.
  - Webhooks de GitHub: exigirían abrir un puerto a internet.
  - Un segundo proceso local que vigile a Alfred: caería con el portátil.
- **Consecuencias**:
  - Dos destinos de red nuevos: `api.github.com` y el dominio del latido. El latido revela al servicio la IP pública y los horarios de uso del portátil.
  - Si el portátil se apaga a diario, la comprobación del servicio debe tener ese horario o un margen amplio, o avisará cada noche.

---

## ADR-037: Bot stocks200WMA en Alfred, en Solo Lectura

- **Estado**: Aceptado (2026-12-26, a petición del usuario).
- **Contexto**:
  - El bot `stocks200WMA` del usuario vigila las medias de 200 semanas de su cartera y su watchlist y guarda su estado en una base SQLite propia (esquema v2: `alertas`, `instantaneas` y `meta`).
  - Para ver sus señales había que abrir otro canal, y el informe de IBKR del viernes no las cruzaba con la cartera.
- **Decisión**:
  1. **Lectura directa y sin red** (`finance/stocks200wma.py`): `STOCKS200WMA_DB_PATH` (ruta absoluta, fichero normal, nunca un enlace simbólico) se abre con `mode=ro`, `busy_timeout` y un tope de filas. Si `PRAGMA user_version` no es 2, «esquema no compatible» y no se lee nada.
  2. **Herramienta `stocks200wma_status`** (`auto`, en `DEEP_GATHER_TOOLS`): resumen, un símbolo o la cartera, en texto ya recortado. Solo existe si la ruta está configurada.
  3. **Vigilante `stocks200wma_watch`** (cada `STOCKS200WMA_WATCH_INTERVAL_MINUTES`, 0 lo apaga, sin LLM): avisa una vez de cada señal nueva (`símbolo|mercado|señal|disparada_en`), como mucho 10 líneas y «… y N más». La primera revisión siembra las señales existentes sin avisar. En el historial solo quedan los símbolos.
  4. **Informe de IBKR**: añade «200 WMA de la cartera» y el VIX si la base responde; si no, el informe sale igual.
  5. **`/mercados`** muestra el mismo bloque (ADR-040 no aplica: es local).
- **Alternativas descartadas**: un MCP propio para el bot (otro proceso para tres consultas de solo lectura) y copiar la base al vault (datos financieros fuera de su sitio).
- **Consecuencias**: Alfred depende del esquema v2 del bot; un cambio de esquema desactiva la integración en lugar de leer mal. Siempre «solo datos de tu bot: no es una recomendación».

---

## ADR-038: Cierre de Jornada de la SM1 los Lunes

- **Estado**: Aceptado (2026-12-26, a petición del usuario).
- **Contexto**: el pase del sábado (ADR-032) muestra qué apostar, pero el resultado de esas apuestas y de las reales del usuario solo se veía en el correo del viernes siguiente.
- **Decisión**:
  1. `sm1_pass.run_bot(settings, flag, timeout)` reúne la ejecución común (entorno mínimo, sesión propia, tope de 256 KB y de tiempo, grupo de procesos muerto al acabar). `run_pass` lo usa sin cambiar su comportamiento.
  2. **Vigilante `sm1_close`** (`proactivity/sm1_close.py`, lunes a las `SM1_CLOSE_HOUR`, sin LLM): con `SM1_CLOSE_ENABLED` y `SM1_BOT_DIR`, ejecuta `main.py --cierre-jornada`.
  3. **Contrato v1 compartido con el bot**, validado en código: `version`, `temporada`, `jornada`, `generado`, `completa`, `jornada_resumen` y `temporada_resumen` (`pase` y `reales`, cada uno nulo o con recuentos, euros, ROI y CLV), `detalle` (hasta 40) y `avisos`. Un número fuera de rango, no finito o de tipo equivocado invalida toda la salida.
  4. **Una vez por resultado**: si no hay apuestas liquidadas ni pendientes, silencio. Una huella de la jornada y sus resultados en `kv_state` (`sm1_close_sent`, las 12 últimas) evita repetirlo; si se liquida algo pendiente, la huella cambia y vuelve a salir.
  5. **Fallos**: aviso corto con el motivo (el `error` del bot si lo da, o el código de salida). En el log solo el tipo de error o el código.
- **Alternativas descartadas**: pedir al LLM que resuma el resultado (cifras que no debe recalcular) y leer los ficheros del bot desde Alfred (acoplaría Alfred a su formato interno).
- **Consecuencias**: el vigilante viene apagado (`SM1_CLOSE_ENABLED=false`) hasta probar el modo del bot. Alfred sigue sin apostar ni tocar casas (invariante 12).

---

## ADR-039: Vigilante del PC Ampliado y Reinicio de Servicios desde `/status`

- **Estado**: Aceptado (2026-12-26, a petición del usuario).
- **Contexto**: el vigilante del PC (`pc_watch`) no veía la falta de memoria ni los timers de systemd que dejan de dispararse, y reiniciar un servicio colgado obligaba a abrir una terminal.
- **Decisión**:
  1. `config/pc_watch.yaml` admite `memory` (memoria disponible, swap y presión de `/proc/pressure/memory`) y `timers` (unidad `.timer`, ámbito y horas máximas desde el último disparo). Mismo patrón: dos revisiones seguidas para avisar y aviso al resolverse.
  2. `restartable_units` declara qué servicios de usuario se pueden reiniciar. `/status` muestra «🔁 Reiniciar un servicio» solo si la lista existe; el botón pide confirmación y ejecuta `systemctl --user restart --no-block -- <unidad>` sin shell, con 10 s de límite, y comprueba `is-active` a los 5 s.
  3. La unidad se valida con un patrón cerrado (`*.service`) y se vuelve a comprobar contra el YAML al pulsar; un `callback_data` de más de 64 bytes se omite.
  4. `/status` muestra también el estado de Folio y el botón «🔌 Reconectar Folio» (ADR-042).
- **Alternativas descartadas**: reiniciar servicios del sistema (exigiría `sudo`) o dejar que el LLM elija la unidad.
- **Consecuencias**: solo servicios `--user` que el usuario haya listado. Reiniciar Alfred desde su propio botón no está pensado (el proceso muere a mitad de la respuesta).

---

## ADR-040: Watchlist de Letterboxd en Plataformas de Streaming con TMDB

- **Estado**: Aceptado (2026-12-26, a petición del usuario; decisión D2 = A).
- **Contexto**: la watchlist de Letterboxd ya se sincroniza al vault (`letterboxd.sqlite`), pero saber qué película está en qué plataforma exigía buscar una a una.
- **Decisión**:
  1. **Herramienta `watchlist_streaming`** (`tools/streaming.py`, `auto`, fuera de las tareas de fondo y de `/pensar`): lee la watchlist de `LETTERBOXD_DB_PATH` (relativa al vault, sin `..` ni enlaces simbólicos, en solo lectura).
  2. **TMDB con Bearer** (`TMDB_API_TOKEN`, `SecretStr`): host fijo `https://api.themoviedb.org/3`, cabecera `Authorization` (nunca en la URL ni en el log), sin redirecciones ni proxies del entorno, 8 s por petición, 6 en paralelo y 25 s en total. Sin token, explica cómo configurarlo y no hace red.
  3. **Identificación conservadora**: `/search/movie` con título y año; solo vale un título normalizado igual (título u original) y año ±1. Si no, «sin identificar». Luego `/movie/{id}/watch/providers`, `results[STREAMING_REGION].flatrate`.
  4. **Tabla cerrada de plataformas** (`netflix`, `prime`, `disney`, `hbo`, `appletv`, `skyshowtime`, `mubi`, `movistar`, `filmin`), filtrable con `STREAMING_PLATFORMS`; los «channels» de otras tiendas no cuentan.
  5. **Caché en `kv_state`** (`watchlist_streaming_cache`): plataformas 7 días, id permanente, «sin identificar» 30 días. Lo que no da tiempo a comprobar sale como «N sin comprobar todavía».
  6. Pie «Datos: TMDB / JustWatch», como piden sus condiciones.
- **Alternativas descartadas**: rascar JustWatch (sin API pública y con protecciones; invariante 12 por analogía) y una clave v3 en la URL (acabaría en logs de `httpx`).
- **Consecuencias**: un destino de red nuevo (`api.themoviedb.org`). Los títulos de las películas salen hacia TMDB.

---

## ADR-041: Adjuntos de Gmail hacia `#archivar` desde el Heartbeat

- **Estado**: Aceptado (2026-12-26, a petición del usuario).
- **Contexto**: las facturas llegan por correo y había que descargarlas y reenviarlas a Telegram con `#archivar` (ADR-035).
- **Decisión**:
  1. **Dos métodos nuevos en `segundo-cerebro`** (con copia de seguridad previa y consentimiento): `gmail_list_attachments` (`auto`, solo nombre, tipo y tamaño, hasta 20) y `gmail_stage_attachment` (`confirm`): descarga un adjunto de hasta 20 MB a la carpeta de salida de Drive (`DRIVE_OUTBOX_DIR`), con nombre saneado, `O_EXCL|O_NOFOLLOW` y permisos 0600, y devuelve una referencia `adjunto:<hex>/<nombre>`. Gmail sigue en `gmail.readonly`.
  2. **Ambas ocultas al LLM** (`LLM_HIDDEN_TOOLS`, ADR-042): solo las llama el código.
  3. **Heartbeat**: cuando va a avisar de correos (camino de la checklist de correo), lista los adjuntos de hasta 3 correos avisados y añade hasta 3 botones «🗂️ Archivar» (`gmatt:<id>:<parte>`) para los tipos de `#archivar` de hasta 20 MB. Si la consulta falla, el aviso sale sin botones. Los botones van en el último trozo del mensaje.
  4. **El botón no sube nada**: valida los ids, deja el adjunto en la carpeta de salida (`DriveOutbox.path_for` comprueba que la referencia apunta dentro, sin enlaces y ≤ 20 MB) y abre la misma propuesta de `#archivar`, que sigue necesitando «☁️ Subir».
- **Alternativas descartadas**: dar al LLM acceso a los adjuntos (un correo no confiable decidiría qué se descarga) y un scope de Gmail con escritura.
- **Consecuencias**: el adjunto queda dos veces en la carpeta de salida (el original y la copia de la propuesta) hasta la purga de 24 h.

---

## ADR-042: Catálogo del LLM Recortado y Reconexión de MCP por HTTP

- **Estado**: Aceptado (2026-12-26, a petición del usuario).
- **Contexto**:
  - Cada petición a Gemini lleva el esquema de 60–70 herramientas, y varias solo las usa el código (catálogo de Hevy, sincronizaciones, conversión de documentos, las de `mcp-obsidian` duplicadas por `vault_*`).
  - Si Folio (MCP por HTTP, ADR-028) se reiniciaba, Alfred seguía con la sesión muerta hasta su propio reinicio.
- **Decisión**:
  1. **`LLM_HIDDEN_TOOLS`** (`agent/loop.py`): esas herramientas no se envían al LLM; si aun así las pide, recibe un error «no está disponible en la conversación» con su `ToolResult` (invariante 7). El código (`collect_tool_results`, vigilantes, recetas) las sigue usando. Al arrancar se registra en el log cuántas quedan visibles y cuántos caracteres ocupa el catálogo.
  2. **Reconexión de MCP por HTTP** (`mcp/client.py`): cada servidor tiene su propia pila (`AsyncExitStack`), así que se puede cerrar y volver a abrir solo. Un fallo de transporte en un servidor HTTP reconecta y reintenta una vez (nunca tras `MCPToolError` ni `PermissionError`), con 5 minutos de espera mínima entre reconexiones automáticas. Antes de cada turno, `ensure_http_servers` reconecta los HTTP que no estén conectados.
  3. **Botón «🔌 Reconectar Folio»** en `/status`, que fuerza la reconexión y la comprueba con `ledger_import_status`.
- **Alternativas descartadas**: reiniciar Alfred al perder Folio (corta conversaciones y tareas) y reintentos ilimitados (bucles contra un servicio caído).
- **Consecuencias**: menos tokens por petición. La pila vieja se cierra desde otra tarea y sus errores se ignoran (límite conocido en `LIMITATIONS.md`).
