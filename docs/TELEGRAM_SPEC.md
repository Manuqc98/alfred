# Especificación de Interfaz de Telegram

Este documento define los canales de interacción, comandos, experiencia de usuario (UX) y políticas de seguridad para el bot de Telegram de Alfred.

---

## 1. Seguridad y Autenticación (Whitelist Estricta)

Alfred es un asistente privado con acceso a datos financieros, calendarios, notas personales y salud. La seguridad de acceso es prioritaria y no negociable.

```mermaid
flowchart TD
    Update[Mensaje / Audio / Callback entrante de Telegram] --> CheckUser{¿update.effective_user.id == TELEGRAM_ALLOWED_USER_ID?}
    CheckUser -- No --> SilentDrop[Ignorar silenciosamente / Log de advertencia local]
    CheckUser -- Sí --> Process[Procesar mensaje en Alfred Core]
```

### Reglas de Seguridad
1. **Filtro estricto de User ID:**
   - La variable de entorno `TELEGRAM_ALLOWED_USER_ID` contiene tu ID numérico único de Telegram.
   - Cualquier petición originada por otro usuario es descartada inmediatamente a nivel de middleware en el gateway, sin respuesta alguna, sin generar llamadas al LLM ni revelar la presencia del asistente.
2. **Conexión por Long Polling:**
   - Alfred establece conexiones salientes hacia la API de Telegram. No requiere abrir puertos en el router, ni certificados SSL públicos, ni sufrir riesgos de escaneo de puertos.
3. **Sin comandos públicos:** El bot tiene deshabilitado el modo *Inline Query* abierto a terceros y no se publica en directorios globales.

---

## 2. Tipos de Interacción Soportados

### 2.1. Mensajes de Texto Libre (Conversación Natural)
Puedes hablarle a Alfred en lenguaje natural en cualquier momento:
- *"Alfred, ¿qué tengo hoy en la agenda?"*
- *"Recuérdame mañana a las 9 llamar al fontanero"* → recordatorio en Telegram (`schedule_create`).
- *"Cada lunes a las 8 revisa mis tareas vencidas"* → tarea recurrente con prompt.
- *"¿Con qué peso hice press militar en la última sesión?"*
- *"Acuérdate de que los viernes trabajo en remoto"* → memoria a largo plazo (`memory_add`, pie "📌 Anotado" + botón inline `[↩️ Deshacer cambio en memoria]` durante 30 min). Si la frase intenta anotar un automatismo periódico en `MEMORY.md`, Alfred pide confirmación explícita avisando de que solo guarda texto.
- *"¿Qué te dije la semana pasada sobre el pasaporte?"* → `conversation_search`.
- *"¿Tengo algún correo del banco esta semana?"* → `gmail_search` (Gmail en solo lectura: no envía ni modifica correo).
- *"¿Qué hay en la carpeta Viajes de mi Drive?"* → `drive_search`.
- Un documento o una foto con *"súbelo a Drive, en Facturas"* → `drive_upload` con confirmación; queda en «Alfred/Facturas» y Alfred responde con el enlace.
- **Responder a un mensaje del chat (Reply / cita parcial):** si usas «Responder» en Telegram sobre cualquier mensaje anterior (de Alfred, tuyo, un aviso antiguo o una foto), Alfred recupera el texto citado (y el fragmento resaltado o la imagen adjunta, si aplica) y lo antepone al contexto del turno (también con `/pensar`).

Mientras trabaja, Alfred reacciona con 👀 al mensaje, mantiene "escribiendo…" y muestra un mensaje de estado que se va editando con las herramientas en curso ("🔎 Consultando el vault…", "📅 Consultando el calendario…", "🌐 Leyendo la página web…"); se borra al llegar la respuesta.

### 2.2. Captura Rápida (sin LLM)
- Un mensaje que empieza por `+` (o `/nota texto`) se añade al instante a la nota diaria del inbox (`CAPTURE_NOTE_TEMPLATE`, por defecto `00_Inbox/AAAA-MM-DD.md`) como `- HH:MM texto`.
- Si contiene un hashtag de `config/capture_routes.yaml` (`#idea`, `#gasto`, `#leer`…) va a la nota asociada.
- Confirmación: reacción ✍ (y un mensaje con la ruta si se enrutó por hashtag).

### 2.3. Enlaces
- Un mensaje que es **solo una URL** se abre con `web_browse`, se resume en 3 viñetas y se añade como `- [ ] [Título](<url>) — resumen` a `READ_LATER_NOTE`.
- `/leer` lista las casillas sin marcar de esa nota (márcalas en Obsidian al leerlas).

### 2.4. Fotos y Documentos
- **Fotos:** se envían a Gemini como imagen junto al pie de foto. Sin pie, Alfred la describe y propone la acción útil (ticket → registrar gasto con `#gasto`, cartel/captura con fecha → evento, pizarra → nota), preguntando antes de guardar.
- **Documentos** (PDF, Office, etc., ≤20 MB): se convierten a Markdown con `markitdown` (los de texto plano se leen directamente), se enmascaran y se pasan al LLM como contenido no confiable junto al pie del mensaje (por defecto: resumir y preguntar qué hacer).
- **Documento → vault** (`#resumen` en el pie de un PDF o `.docx`, ADR-031): Alfred guarda el original en `DOCUMENT_ATTACHMENTS_DIR`, lo resume con IA y crea una nota nueva en el inbox con el frontmatter del vault, las pepitas de oro, las ideas clave y el original incrustado. Responde con el título, las pepitas y las rutas de la nota y del original, sin vista previa de enlaces; en el historial solo quedan las rutas (para seguir hablando del documento, Alfred lee la nota).
  - Otros hashtags con su propio destino (carpeta de notas, de adjuntos y nota índice a la que se añade el enlace) en `config/document_routes.yaml`, p. ej. una serie de un curso.
  - Si no puede extraer texto o el resumen no sale bien, deja el original guardado y lo dice.
- **Archivar en Drive** (`#archivar` o `#factura` en el pie de una foto o de un PDF, imagen, Office, texto o CSV; ADR-035): Alfred responde con una propuesta y no sube nada hasta que se pulsa un botón.
  ```text
  🗂️ Archivar en Google Drive
  Nombre: 2026-12-18 Energía Boreal - Luz diciembre.pdf
  Carpeta: Alfred/Facturas
  Importe: 84,20 €
  📅 Vence el 08/01/2027: «Factura Energía Boreal»
  [ ☁️ Subir ]
  [ ☁️ Subir y apuntar el vencimiento ]
  [ ❌ Cancelar ]
  ```
  - El segundo botón solo aparece si el documento trae una fecha límite; añade la línea a `VENCIMIENTOS.md` cuando la subida termina bien.
  - Si ya hay un fichero con ese nombre, no sube nada y ofrece «☁️ Subir otra copia».
  - Si no puede leer los datos, propone el nombre original en `Alfred/Otros`.
  - La propuesta caduca a los 10 minutos y es de un solo uso (`callback_data`: `arch:<acción>:<id>`).
  - «🗂️ Cambiar carpeta» muestra las diez carpetas de la lista cerrada y «↩️ Volver»; si hay vencimiento, «🔁 Anual: sí/no» decide si la línea de `VENCIMIENTOS.md` lleva `| anual` (por defecto en Seguros e Impuestos, ADR-035). Editar la propuesta no la consume.
  - Con `ARCHIVE_INDEX_NOTE`, tras subir se añade una línea con la fecha, la carpeta, el nombre y el enlace de Drive a esa nota del vault.
  - **Desde Gmail** (ADR-041): un aviso del heartbeat puede traer botones «🗂️ Archivar <fichero>» (`gmatt:<id>:<parte>`, hasta 3). Al pulsar, Alfred deja el adjunto en la carpeta de salida y abre esta misma propuesta; no sube nada sin «☁️ Subir».
- **Extractos financieros** (`#extracto` en el pie; PDF, CSV o Excel): no pasan por el LLM. Se guardan tal cual en `FINANCE_EXTRACTS_DIR` del vault, sin sobrescribir; si el nombre existe, se añade la fecha.
  - Alfred pide a Folio que lo importe y muestra su respuesta: líneas nuevas, repetidas e ignoradas y los avisos de Folio, o por qué lo ha rechazado. Quien convierte, valida e inserta es Folio; Alfred solo le pasa el nombre del fichero.
  - Si Folio no responde, el fichero queda guardado y Folio lo recoge al arrancar.
  - La respuesta trae los botones `[📊 Ver patrimonio y KPIs]` y `[🔄 Sincronizar todo]`.
- El historial guarda el texto del turno, no la imagen.

### 2.5. Notas de Voz (Voice-First)
1. Telegram muestra la acción `record_voice` mientras se descarga y transcribe el `.oga`.
2. Transcripción local con `faster-whisper` (o Gemini si `VOICE_TRANSCRIBER=gemini`).
3. El texto entra en el orquestador como `🎤 [Nota de voz transcrita]: …` y sigue el mismo flujo que un mensaje escrito.

### 2.6. Comandos

| Comando | Descripción |
| :--- | :--- |
| `/start` | Bienvenida y resumen de lo que se le puede enviar. |
| `/briefing` | Morning Briefing inmediato (también se añade a la conversación para poder responderlo). |
| `/pensar <pregunta>` | Modo «piensa a fondo»: Alfred reúne los datos con sus lecturas (a `temperature=0.0`, incluyendo termo, PVPC, reloj y Tradeando) y Gemini 4 Argon (CLI de Antigravity) lo razona. Responde en segundo plano (1–3 min), sin bloquear el chat; una sola pregunta a la vez. Si Antigravity no está disponible responde con la cadena capaz por API (`DEEP_THINK_FALLBACK_MODEL`, nunca Flash-Lite) indicando el modelo real. La respuesta queda en la conversación. |
| `/rutinas [actual] [indicaciones]` | Planifica la semana de gimnasio (ADR-022), por defecto la siguiente: Gemini 4 Argon la diseña con el historial de Hevy, las notas del vault y el calendario, y el código la valida y crea la carpeta «Semana …», las rutinas, los eventos de gimnasio y la nota del vault. Responde al momento y el plan llega en 1–2 min con el botón `[🔁 Rehacer]`, que sustituye esa semana. Las indicaciones (p. ej. «sin pierna pesada») se le pasan al modelo. También se lanza al pedirlo con palabras (`gym_plan_week`). |
| `/termo [estado\|auto\|boost [min\|Xh]\|off <hoy\|Xh\|Xd\|ISO>]` | Control directo del termo sin pasar por el LLM (0 tokens, ADR-025). Sin argumentos muestra modo, enchufe, próxima ventana, duchas de hoy y botones rápidos (`🔄 Auto`, `🔥 Boost 1h/2h`, `⛔ Off hoy/24h`, `↻ Actualizar`). `off` exige siempre fecha de fin y confirmación explícita de 1 toque. |
| `/consumo` | Gasto estimado de Gemini en el mes: total frente al presupuesto, previsión a fin de mes, tokens (y % servido desde caché) y desglose por tarea. |
| `/patrimonio` | Patrimonio neto, KPIs y estado de los datos de Folio (`update_wealth`), con `[🔄 Sincronizar todo]` y `[📊 Actualizar]`. Sin LLM. |
| `/gastos` | Gastos del mes en curso frente al mismo tramo del anterior y las 5 categorías principales (Folio, `ledger_spending`). Sin LLM. |
| `/vencimientos` | Fechas de `VENCIMIENTOS.md` ordenadas, con los días que faltan y cuántas líneas no se entienden. Sin LLM. |
| `/mercados` | Estado y sesión de hoy del bot de Tradeando y bloque «200 WMA» del bot stocks200WMA (señales, los más cercanos a su SMA200 y VIX). Solo datos de los bots, sin LLM. |
| `/salud` | Resumen del reloj de anoche y de los 7 últimos días frente a los 7 anteriores, calculado en código. Sin LLM. |
| `/reminders` | Lista recordatorios y tareas programadas con botón 🗑 para cancelarlas. |
| `/nota <texto>` | Captura rápida en el vault (equivale a `+texto`). |
| `/leer` | Enlaces pendientes de la nota de lectura. |
| `/tone [nombre]` | Consulta o cambia el tono (`jarvis`, `cercano`, `ejecutivo`, `mentor`); persiste tras reiniciar. |
| `/status` | Uptime, modelo, herramientas MCP e internas, RAM/CPU, Obsidian (con botón para arrancarlo y conectar su MCP), Folio (🟢/🔴, con `[🔌 Reconectar Folio]`), incidencias del vigilante del PC, antigüedad de los datos del reloj (si el receptor de salud está activo) y próxima tarea. Si `config/pc_watch.yaml` declara `restartable_units`, `[🔁 Reiniciar un servicio]` lista esos servicios de usuario y pide confirmación antes de `systemctl --user restart` (ADR-039). |
| `/ping` | Latencia. |
| `/clear` | Guarda en memoria lo importante de la conversación y la archiva. |
| `/sleep` · `/wake` | Hibernación (pausa rutinas automáticas; tus recordatorios siguen activos) y despertar. Cualquier mensaje también despierta. |
| `/shutdown` | Apagado completo del proceso tras confirmación. |

### 2.7. Teclados Interactivos y Flujos de Confirmación (Permission Gate)

Cuando el agente necesita ejecutar herramientas que alteran datos o implican borrados, la ejecución se pausa y Alfred despacha un teclado inline:

#### 🟡 Flujo 1: Acciones supervisadas (`confirm`)
Se aplica a sobrescrituras de notas (`vault_write_note`, `obsidian_*`), cambios en el termo por chat (`termo_modo`, `termo_ducha`) y, de forma dinámica (ADR-025), a `memory_add`/`memory_replace` cuando el texto tiene apariencia de regla o automatismo periódico. Cada tarjeta incluye una línea `Efecto:` en español claro antes del JSON de parámetros:
```text
📝 Propuesta de acción supervisada:
• Efecto: 🧠 Escribe en MEMORY.md: «...». Aviso: esto solo guarda contexto de texto; NO crea ni modifica automatismos de código.
• Herramienta: memory_add
• Parámetros:
  {"file": "memory", "text": "..."}

[ ✅ Aprobar ]  [ ❌ Rechazar ]
```
Los cambios automáticos normales en `USER.md`/`MEMORY.md` añaden el pie `📌 Anotado` y el botón `[ ↩️ Deshacer cambio en memoria ]` (un solo uso, 30 min), que restaura el contenido anterior exacto del fichero.

#### 🟠 Flujo 2: Borrados (`confirm_destructive`)
Para borrar tareas (`gtasks_delete_task`) se exige confirmación en dos pasos. Los eventos (`gcal_delete_event`) y las rutinas de Hevy (`hevy_delete_routine`) se borran sin confirmación cuando el usuario lo pide en el chat.
```text
🚨 ATENCIÓN: SOLICITUD DE ACCIÓN DESTRUCTIVA
• Herramienta: gtasks_delete_task
• Parámetros: {"task_id": "..."}

⚠️ Esta acción eliminará datos de forma permanente e irreversible.
[ 🗑️ Proceder al borrado ]  [ ❌ Cancelar ]
```
Al pulsar el primer botón, el mensaje exige la confirmación final:
```text
⚠️ CONFIRMACIÓN DEFINITIVA
[ ⚠️ Confirmar borrado definitivo ]  [ ❌ Cancelar ]
```
Los ficheros del vault no se pueden borrar desde Alfred (`obsidian_delete_file` es `deny`).

Si ignoras un botón y escribes otra cosa, la acción se cancela y el botón queda caducado.

---

## 3. Notificaciones Proactivas (Push)

Detalle completo en [`PROACTIVITY_ENGINE.md`](PROACTIVITY_ENGINE.md). Resumen:

1. **Morning Briefing** (08:00), **Revisión Semanal** (domingo 19:00) e **Informe semanal de IBKR** (viernes 15:00, sin LLM): tareas de sistema editables/cancelables con `/reminders`. El briefing pone las tareas del día dentro de la agenda, solo los correos importantes y, con datos del reloj, una recomendación breve sin cifras. Cierra con un bloque «Casa y día»: tiempo, la ducha que hoy no calienta el termo y sesión de Tradeando. El precio de la luz y el horario del termo solo se dan si se piden.
2. **Recordatorios** que pides por chat, con botones `[✅ Hecho] [⏰ +1h] [🌅 Mañana]`.
3. **Heartbeat** cada 2 horas en horario despierto: solo escribe si hay algo accionable (checklist editable `HEARTBEAT.md`).
4. **Revisión semanal de Hevy** (viernes 10:00): repaso de la semana frente a lo planificado (sesiones, volumen, marcas y recomendaciones) borrado de las rutinas de las carpetas «Semana …» y actualización de las notas de entrenos del vault. Después llega el plan de la semana siguiente («🏋️ Semana DD/MM–DD/MM»), con lo creado en Hevy y Calendar y el botón `[🔁 Rehacer]`.
5. **Avisos de gasto**: al cruzar el 50, 80 y 100 % de `LLM_MONTHLY_BUDGET_USD` (una vez por umbral y mes), con enlace a `/consumo`.
6. **Saldo agotado**: si una tarea automática falla porque la API no tiene saldo (HTTP 402), Alfred lo avisa una vez al día en lugar de fallar en silencio.
7. **Vigilantes del termo y de Tradeando** (sin LLM): solo escriben si el termo da un error o si el bot de Tradeando no arranca o se cae en horario de sesión.
8. **Vencimientos** (sin LLM): avisos con antelación de las fechas de `VENCIMIENTOS.md`, con botón `[✅ Hecho]` para no volver a avisar de esa fecha.
9. **Vigilante del PC** (sin LLM): «🖥️ PC» con los servicios fallidos, los crons o copias de seguridad que no se renuevan, los discos llenos o el portátil sin cargador, y «✅ Resuelto» cuando se arreglan.
10. **Cuotas de la SM1** (sin LLM): «🏐 SM1: Winamax ya tiene cuotas (jornada N)» en cuanto una casa publica la cuota de ganador de algún partido de la jornada, con la hora y las cuotas de cada partido y el enlace a la casa. Un aviso por casa y jornada.

11. **GitHub** (sin LLM): CI fallido (con el job y el paso), CI recuperado, pull requests nuevos y pull requests parados más de `GITHUB_STALE_PR_DAYS` días.
12. **Señales de 200 WMA** (sin LLM): «📐 200 WMA · señales nuevas» con las señales nuevas del bot stocks200WMA.
13. **Cierre de jornada de la SM1** (lunes, sin LLM): resultado de las apuestas del pase del sábado y de las reales, con ROI y CLV.

Los cinco comandos de consulta (`/patrimonio`, `/gastos`, `/vencimientos`, `/mercados` y `/salud`) no se guardan en la conversación: sus cifras no llegan a Gemini.

Todos estos mensajes se añaden a la conversación, así que puedes responderlos directamente.

Si un mensaje provoca un error no previsto, Alfred responde «⚠️ Ha ocurrido un error interno al procesar su mensaje. Ha quedado registrado.» y el detalle queda en el log.

---

## 4. Formato de Salida y Presentación

- **Renderizado limpio:** Mensajes estructurados con HTML seguro, iconos moderados y listas claras legibles en pantalla móvil.
- **División inteligente de mensajes:** Los textos que superen el límite técnico de Telegram (4096 caracteres) son troceados automáticamente respetando los saltos de bloque o párrafo para garantizar una lectura fluida.

---

## 5. Metadatos y Perfil del Bot (Configuración en @BotFather)

Para configurar la apariencia oficial de Alfred en Telegram a través de `@BotFather`:

### 5.1. Nombre del Bot (`/setname`)
```text
Alfred 🎩🤖
```

### 5.2. Descripción del Chat (`/setdescription`)
*Texto que visualiza el usuario en la pantalla inicial antes de pulsar "Iniciar" (máx. 512 caracteres):*
```text
¡A sus órdenes! Soy Alfred 🎩🤖, tu asistente personal autónomo y proactivo en Linux (inspirado en Alfred Pennyworth, mayordomo de Batman).

• 🌅 Morning Briefing diario con agenda y notas pendientes.
• 🏋️ Seguimiento de entrenamientos y marcas en Hevy.
• 📈 Control patrimonial y resúmenes semanales de inversión.
• 🧠 Gestión de notas y capturas directas en tu Obsidian Vault.
• 🎙️ Procesamiento local y privado de notas de voz.
Seguridad Zero-Trust y ejecución local soberana.
```

### 5.3. Texto de Información / Bio (`/setabouttext`)
*Texto breve mostrado en la ficha de perfil del bot (máx. 120 caracteres):*
```text
Alfred 🎩🤖 | Asistente personal proactivo 24/7. Integrado con Obsidian, Hevy, Finanzas, Google Calendar y Tasks.
```

### 5.4. Foto de Perfil / Avatar (`/setuserpic`)
- Archivo generado en el proyecto: `assets/alfred_avatar.jpg` (o `assets/alfred_avatar.png`).
- Diseño centrado con el busto de Alfred: mayordomo británico distinguido y sabio con esmoquin tradicional de 3 piezas y sutil monóculo HUD ámbar de alta tecnología.

### 5.5. Menú de Comandos (`/setcommands`)
*Comandos a registrar en BotFather para el autocompletado en la interfaz:*
```text
start - Saludo inicial y bienvenida
ping - Comprobar latencia y conectividad
status - Diagnóstico del daemon, memoria y Obsidian
sleep - Entrar en modo hibernación (standby de bajo consumo)
wake - Despertar del modo hibernación
clear - Guardar lo importante en memoria y archivar la conversación
shutdown - Apagar completamente el proceso en el PC
briefing - Generar el Morning Briefing bajo demanda
pensar - Pensarlo a fondo con Gemini 4 Argon
rutinas - Planificar la semana de gimnasio
termo - Estado y control directo del termo
consumo - Gasto estimado de Gemini este mes
patrimonio - Patrimonio neto y KPIs de Folio (sin IA)
gastos - Gastos del mes en Folio (sin IA)
vencimientos - Vencimientos de VENCIMIENTOS.md (sin IA)
mercados - Tradeando y medias de 200 semanas (sin IA)
salud - Resumen del reloj: anoche y la semana (sin IA)
reminders - Ver y cancelar recordatorios y tareas programadas
nota - Captura rápida en el vault
leer - Enlaces pendientes de leer
tone - Consultar o cambiar el tono de Alfred
```

