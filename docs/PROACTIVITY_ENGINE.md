# Motor Proactivo, Recordatorios y Tareas Autónomas

Alfred no solo responde: te escribe cuando hay algo útil que decir, recuerda lo que le pides y ejecuta tareas que programas hablando con él. Todo vive en `src/alfred/proactivity/` sobre `APScheduler` (`AsyncIOScheduler`) dentro del mismo proceso.

---

## 1. Piezas

| Pieza | Disparador | ¿Usa LLM? | Persistencia |
|---|---|---|---|
| Tareas de sistema (briefing, revisión semanal, revisión de Hevy, informe de IBKR) | Crontab sembrado en `scheduled_jobs` | Híbrido sin tools (ADR-024); IBKR sin LLM | Fila con `system_key`; cancelable con `/reminders` |
| Recordatorios del usuario (`message`) | Fecha ISO o crontab | No | `scheduled_jobs` |
| Tareas del usuario (`prompt`) | Fecha ISO o crontab | Sí | `scheduled_jobs` |
| Heartbeat | Cada `HEARTBEAT_INTERVAL_MINUTES` en `[HEARTBEAT_START_HOUR, HEARTBEAT_END_HOUR)` | Solo con correos nuevos (modelo ligero, JSON estricto sin tools) | `heartbeat_seen_email_ids` y últimos 3 avisos en `kv_state` |
| Vigilante del termo | Cada `TERMO_WATCH_INTERVAL_MINUTES` (15) fuera del horario de silencio | No | Último id de alerta y caída del demonio en `kv_state` |
| Vigilante de Tradeando | Cada `TRADEANDO_WATCH_INTERVAL_MINUTES` (5); solo avisa en sesión de mercado | No | Incidencia pendiente y caída del bot en `kv_state` |
| Vencimientos | Cada `DUE_DATES_INTERVAL_MINUTES` (60) fuera del horario de silencio | No | Último umbral avisado de cada fecha en `kv_state` |
| Vigilante del PC | Cada `PC_WATCH_INTERVAL_MINUTES` (15) fuera del horario de silencio | No | Incidencias vistas y avisadas en `kv_state` |
| Cuotas de la SM1 | Despierta cada 5 min; consulta solo en la ventana previa al primer partido de la jornada (§14) | No | Calendario, casas avisadas y última revisión en `kv_state` |
| Consentimientos de Folio | Cada día a las 09:30 si `FOLIO_CONSENT_LEAD_DAYS` > 0 (§15) | No | Evento y avisos por proveedor en `folio_consent_reminders` (`kv_state`) |
| Extractos mensuales de ING | Cada día a las `FOLIO_ING_MONTHLY_REMINDER_HOUR` (18:00) si `FOLIO_ING_MONTHLY_REMINDER_ENABLED`; avisa solo el primer domingo del mes (§16) | No | Eventos por mes y último mes avisado en `folio_ing_monthly_reminders` (`kv_state`) |
| GitHub | Cada `GITHUB_WATCH_INTERVAL_MINUTES` (30) si hay `GITHUB_TOKEN` (§17) | No | Última ejecución por workflow y rama y PR abiertos por repo en `github_watch_state` (`kv_state`) |
| Latido externo | Cada `DEADMAN_PING_INTERVAL_MINUTES` (5) si `DEADMAN_PING_URL` es válida (§18) | No | Ninguno |
| Señales de 200 WMA | Cada `STOCKS200WMA_WATCH_INTERVAL_MINUTES` (30) si hay `STOCKS200WMA_DB_PATH` (§19) | No | Señales ya vistas en `stocks200wma_seen` (`kv_state`) |
| Cierre de jornada de la SM1 | Lunes a las `SM1_CLOSE_HOUR` (09:00) si `SM1_CLOSE_ENABLED` y `SM1_BOT_DIR` (§20) | No | Huellas de los cierres enviados en `sm1_close_sent` (`kv_state`) |

```mermaid
sequenceDiagram
    autonumber
    participant S as APScheduler
    participant E as ProactivityEngine
    participant O as AgentOrchestrator
    participant DB as alfred.db
    participant TG as Telegram

    S->>E: _run_job(job_id)
    E->>DB: get_job (¿activa?)
    alt Recordatorio literal
        E->>TG: ⏰ mensaje + [✅ Hecho] [⏰ +1h] [🌅 Mañana]
    else Tarea híbrida (Briefing / Semanal / Hevy)
        E->>O: collect_tool_results + render factual en código
        E->>O: run_background_task(sin tools, JSON o comentario breve)
        E->>TG: mensaje ensamblado en código
    else Tarea con prompt del usuario
        E->>O: run_background_task(prompt) — sin historial, solo tools auto
        O-->>E: texto o None ([SILENT])
        E->>TG: mensaje (si hay texto)
    end
    E->>DB: añade el mensaje final a la sesión principal (para poder responderlo)
    E->>DB: desactiva la tarea si era única
```

---

## 2. Tareas de Sistema (sembradas al primer arranque)

| `system_key` | Cuándo | Contenido |
|---|---|---|
| `morning_briefing` | `0 8 * * *` | **Híbrido determinista (ADR-024)**. En código (`proactivity/briefing_data.py`): «Agenda del día» (eventos de hoy + tareas que vencen hoy o vencidas, sin días futuros) y «Casa y día» (tiempo, aviso del termo solo si está en `off` o se omitió ducha, y Tradeando; ver §10). Una sola llamada al LLM en **JSON estricto sin herramientas** elige correos importantes por `id` (validados y formateados en código con remitente y asunto reales; se omite el bloque si no hay ninguno) y redacta el «Enfoque del día» (con una recomendación breve del reloj si hay datos, sin cifras, §13). El precio de la luz y el horario del termo nunca aparecen. Si falla el LLM, se entregan igualmente los bloques factuales. También bajo demanda con `/briefing`. |
| `hevy_weekly` | `0 10 * * fri` | **Híbrido determinista (ADR-024)**: entrenos realizados y nuevos récords estrictos (`mejor_1rm_semana > mejor_1rm_antes > 0`) calculados en código (`proactivity/hevy_week.py`), análisis conciso y «Plan frente a lo hecho» en una sola llamada al LLM sin herramientas junto al reloj (§13), borrado de rutinas/carpetas «Semana …» y planificación de la semana siguiente con Argon (ver §5). |
| `ibkr_weekly` | `0 15 * * fri` | Sin LLM, solo lectura de Folio (ADR-029).<br>1. Lee `ledger_positions` (posiciones valoradas al último precio) y `ledger_net_worth` (desglose diario por proveedor).<br>2. Envía el valor de mercado total, cada posición con su valor y su peso, y para IBKR y Trade Republic las posiciones, el efectivo o margen, el neto y la variación semanal.<br>3. Con `STOCKS200WMA_DB_PATH`, añade «📐 200 WMA de la cartera» y el VIX (ADR-037); si la base no responde, el informe sale sin ese bloque.<br>Si Folio no responde, avisa sin detalles. Folio no guarda el coste de compra: no hay rentabilidad latente. |
| `weekly_review` | `0 19 * * sun` | **Híbrido determinista (ADR-024)**: precarga en código entrenos de los últimos 7 días (`hevy_query_sql`), calendario de los 7 días anteriores y los 7 siguientes, tareas completadas y pendientes y notas del inbox de la semana, y los **gastos del mes** de Folio (`ledger_spending` del día 1 a hoy frente al mismo tramo del mes anterior, con las 5 categorías principales; `finance/spending.py`, fuera del prompt y fuera del historial: en la conversación se guarda la revisión sin ese bloque, con una nota de que se consulte `ledger_spending` si el usuario pregunta); renderiza todos los hechos en Python y llama al LLM una sola vez sin herramientas para proponer 3 focos para la próxima semana (con una o dos recomendaciones del reloj integradas, sin cifras, §13). |

Los prompts están en `proactivity/prompts.py`. Si una tarea de sistema falla porque la API se ha quedado sin saldo (HTTP 402), Alfred lo avisa por Telegram una vez al día. Se siembran **una sola vez**: si cancelas una desde `/reminders`, no reaparece al reiniciar. Se omiten mientras Alfred hiberna (`/sleep`).

Una tarea que se quita de `SYSTEM_JOBS` se desactiva en el siguiente arranque, aunque su fila siga en `scheduled_jobs`. Así se retiraron el `evening_review` (21:30) y el `weekly_finance` (sábados 10:00): este último solo leía `finance.sqlite` y, sin sincronizaciones periódicas, resumía datos desfasados (ver `LIMITATIONS.md` §2.D).

---

## 3. Recordatorios y Tareas por Chat

El LLM dispone de `schedule_create`, `schedule_list` y `schedule_cancel`:

- *"Recuérdame mañana a las 9 llamar al banco"* → `schedule_create(title, when="2026-11-04T09:00:00+01:00", message=...)`.
- *"Cada viernes a las 18:00 revisa mis gastos de la semana"* → `schedule_create(title, when="0 18 * * 5", prompt=...)`.
- El LLM calcula fechas relativas con la hora actual del system prompt; `parse_when` acepta ISO 8601 (zona por defecto `TIMEZONE`) o crontab de 5 campos y rechaza fechas pasadas.

Comportamiento:
- **Recordatorios literales** se envían sin LLM con botones `✅ Hecho`, `⏰ +1h` y `🌅 Mañana` (posponer crea una nueva tarea única).
- **Siempre se entregan**, también en hibernación y aunque el PC estuviera suspendido a la hora prevista (`misfire_grace_time=None` en tareas únicas).
- Errores transitorios: hasta 3 reintentos (2, 4 y 6 min).
- `/reminders` lista las tareas activas con botón de cancelar.

---

## 4. Heartbeat (proactividad sin ruido, ADR-024)

Cada 2 horas (`HEARTBEAT_INTERVAL_MINUTES`, por defecto 120) dentro del horario despierto, Alfred revisa la checklist editable `HEARTBEAT.md` de `ALFRED_VAULT_DIR` (por defecto: correos sin leer que requieran acción hoy).

- **Sin eventos de Google Calendar ni tareas de Google Tasks**: Google ya avisa de ellos y el Morning Briefing los resume, así que el heartbeat no los consulta y su prompt le prohíbe recordarlos aunque la checklist los pida. Los recordatorios de Alfred (`schedule_create`) y los vencimientos (§11) siguen avisando por su cuenta.
- **Solo correos importantes**: los que piden una acción o una respuesta o traen una fecha, un pago o un trámite. Omite boletines, promociones, publicidad y avisos genéricos. Es el mismo criterio que el briefing (`IMPORTANT_EMAILS` en `prompts.py`).
- **Deduplicación determinista por ID (`proactivity/heartbeat.py`)**:
  - Antes de llamar al LLM, Alfred consulta `gmail_list_unread` con `collect_tool_results` y filtra en código los correos cuyo identificador de mensaje (`id`, con respaldo `thread_id`) ya está en `kv_state` (`heartbeat_seen_email_ids`, ventana de los últimos 200 con refresco de los activos). Una respuesta nueva en el mismo hilo tiene un `id` nuevo y sí se evalúa.
  - Si la checklist solo mira correos y no hay correos nuevos (o la bandeja está vacía), el latido termina con **0 llamadas al LLM**.
  - Si hay correos nuevos, invoca al modelo ligero en **JSON estricto sin herramientas** (`{"notificar": [{"id", "motivo"}]}`). El código descarta cualquier `id` inexistente, deduplica por hilo, formatea el aviso con el remitente y asunto reales de Gmail y solo marca los correos como vistos tras un JSON válido y envío correcto a Telegram.
  - **Adjuntos hacia `#archivar` (ADR-041)**: cuando el aviso va a salir, el código consulta `gmail_list_attachments` de hasta 3 correos avisados y añade hasta 3 botones «🗂️ Archivar» (`gmatt:<id>:<parte>`) para los tipos de `#archivar` de hasta 20 MB, en el último trozo del mensaje. Si la consulta falla, el aviso sale sin botones. El botón no sube nada: abre la propuesta de `#archivar` (`TELEGRAM_SPEC.md`).
  - Si el usuario añade puntos distintos al correo en `HEARTBEAT.md`, el latido usa `HEARTBEAT_PROMPT` con `HEARTBEAT_TOOLS` y sigue filtrando los correos ya evaluados.
- Respeta `QUIET_HOURS_START`/`QUIET_HOURS_END` (por defecto 23:00–07:30) y la hibernación.
- Usa `LLM_LIGHT_MODEL` si está configurado para abaratar las comprobaciones.
- Desactivable con `HEARTBEAT_ENABLED=false`.

---

## 5. Revisión semanal de Hevy (viernes 10:00)

Sustituye al vigilante post-entreno, que miraba Hevy cada 30 minutos de 18:00 a 22:00. El usuario prefiere un repaso por semana; si quiere ajustar algo, se lo pide a Alfred en el chat.

1. **Importa** los entrenos nuevos con `hevy_sync_incremental` y **regenera las notas de entrenos del vault** con `hevy_regenerate_dashboards` (historial de sesiones, marcas y `Gym.md`), sin LLM. La importación sola solo las regenera cada 10 entrenos; así el vault tiene cada viernes los de la semana. El mensaje dice si se actualizaron.
2. **Localiza carpetas y rutinas «Semana …»** (`hevy_get_folders` + `hevy_list_routines`, `proactivity/hevy_week.py`). Las rutinas y carpetas fuera de ellas no se tocan.
3. **Precarga y calcula hechos en código (ADR-024)**: consulta con `hevy_query_sql` los entrenos desde el lunes y la comparativa de 1RM estimado por ejercicio; formatea en Python **🏋️ Entrenos realizados** y calcula **🏆 Nuevos récords** de forma exacta (`mejor_1rm_semana > mejor_1rm_antes` a 1 decimal con `mejor_1rm_antes > 0`, ignorando ejercicios nuevos y empates).
4. **Análisis breve con IA**: una sola petición sin herramientas (`HEVY_WEEKLY_PROMPT`) recibe los entrenos, récords, `plan_summary` y el reloj (`week_summary`, §13) para escribir solo «Análisis conciso» (2–3 líneas) y «Plan frente a lo hecho» (si había plan). Si el LLM falla, entrenos y récords salen igualmente.
5. **Borra** con código, no con el LLM, las rutinas de las carpetas «Semana …» (`hevy_delete_routine`) y, si no ha fallado ninguna rutina de esa carpeta, también la propia carpeta (`hevy_delete_folder`) para dejar sitio a la semana siguiente.
   - Se borran aunque falle el repaso.
   - No se borra nada si no se pueden leer las rutinas o carpetas.
   - El mensaje lista las rutinas y carpetas borradas y las que fallaron.
6. **Planifica la semana siguiente** (ADR-022) después de enviar el repaso: `GymPlanner.run_and_deliver` con el lunes que viene. Es el mismo planificador de `/rutinas`:
   - Reúne en código el historial por series de 4 semanas, el catálogo de ejercicios, el calendario, el reloj, el perfil y la memoria, las notas de `GYM_PLANNER_NOTES` y las dos últimas notas de planificación.
   - Argon por la API diseña la semana en JSON y `validate_plan` la comprueba, con una ronda de corrección. Si sigue mal, avisa y no crea nada.
   - El código crea la carpeta «Semana …», las rutinas, los eventos de gimnasio y la nota `Planificacion_Semana_…`, y envía el resumen con el botón «🔁 Rehacer».
   - Un fallo del planificador no repite el repaso ni el borrado.

El mensaje queda en la conversación, así que puedes pedir ajustes respondiendo a él. Para rehacer la semana, el botón «Rehacer» o `/rutinas` con indicaciones.

---

## 6. Ejecución en Segundo Plano y Continuidad

`AgentOrchestrator.run_background_task`:
- Contexto efímero (system prompt con memoria + prompt de la tarea); no arrastra historial de días anteriores.
- Solo herramientas `auto`, sin `schedule_*`, `memory_*` ni borrados (`gcal_delete_event`, `hevy_delete_routine`, `hevy_delete_folder`); las de nivel 🟡/🟠 devuelven error. Admite `response_mime_type="application/json"` cuando `include_tools=frozenset()`.
- El texto final ensamblado se guarda en la sesión principal como `[Mensaje automático de Alfred — <título>]` + respuesta, de modo que puedes contestar ("¿y lo de las 10?") con contexto. Si en ese momento hay una confirmación pendiente, no se toca el historial.

---

## 7. Suspensión del PC

- Tareas recurrentes: `misfire_grace_time=3600`, `coalesce=True` (si el PC despierta a las 08:25 se envía el briefing; a las 14:00 se omite).
- Tareas únicas (recordatorios): se entregan al despertar, por tarde que sea.
- El Long Polling de Telegram se reconecta solo.

---

## 8. Vigilante del termo (`wiz-termo-pvpc`)

El termo lo gobierna un demonio aparte (`INTEGRATIONS.md` §4.8) que solo genera alertas cuando algo falla: el enchufe no responde o no confirma, no hay precios y se aplica el horario de respaldo, o una reserva de lavadora choca con el termo. El usuario solo quiere avisos de error, así que el funcionamiento normal no envía nada.

- Cada `TERMO_WATCH_INTERVAL_MINUTES` (15 por defecto; 0 lo desactiva), `run_termo_watch` llama a `termo_estado(desde_alerta=<último id>)` **sin LLM** y reenvía las alertas nuevas en un único mensaje.
- El último id se guarda en `kv_state` (`termo_last_alert_id`) solo si el mensaje se ha enviado. La primera vez no reenvía alertas de más de 24 h.
- Si el demonio no responde, avisa **una vez** (`termo_down_since`). Cuando vuelve a responder no escribe nada.
- En horario de silencio no consulta nada: las alertas llegan al terminar, porque el id no avanza.
- Las alertas que abren una incidencia (el enchufe no responde o no confirma, el relé protegido o un error interno) se cierran solas cuando el problema pasa. El demonio marca cada una con `resuelta`, y si al reenviarla (por ejemplo, tras el horario de silencio) ya se cerró, el aviso añade «✅ Ya resuelto». Si la misma incidencia se cerró y volvió a abrirse, solo se marca la alerta anterior. Las alertas puntuales, como el horario de respaldo o el choque con la lavadora, no se marcan, y tampoco las de un demonio que no envía `resuelta`.
- Se entrega también en hibernación (`/sleep`), como los recordatorios: son errores que el usuario quiere saber.
- Si el termo está en modo `off` sin fecha de fin (aviso inmediato) o en modo `off` por la noche (desde las 21:00) bloqueando una ventana prevista en las próximas 16 h, avisa una vez al día (`termo_off_warned_date`) para que no se quede sin agua caliente a la mañana siguiente. Si sigue en `off` a la hora del Morning Briefing, lo muestra con 🚿 en «Casa y día».
- Sin el servidor `wiz-termo-pvpc` conectado no hace nada.

### Duchas tras un entreno (ADR-020)

Los días de vóley o gimnasio el usuario se ducha allí, así que el termo no necesita calentar para la ducha de la noche. `run_termo_showers` lo decide **sin LLM** (`proactivity/termo_showers.py`):

1. A las 07:45 (antes del briefing) y a las 11:45 (antes de que empiece a calentar para la ducha de la noche) lee el calendario de hoy con `gcal_list_events`.
2. Busca el primer evento **con hora** cuyo título lleve alguna palabra de `TERMO_SKIP_SHOWER_KEYWORDS`, sin distinguir mayúsculas ni tildes. Los eventos de todo el día (cumpleaños, festivos) y los cancelados no cuentan.
3. Omite con `termo_ducha(omitir=true)` las duchas de hoy de `termo_plan` que aún no han pasado, menos la primera (la de la mañana). No se compara con la hora del evento: el entreno puede empezar a la misma hora que la ducha de la noche.
4. Guarda en `kv_state` (`termo_skipped_showers`) el día, las duchas, la hora del evento y la palabra. El briefing lo añade a «Casa y día» con 🚿.

- Solo actúa **una vez al día**: si el usuario recupera la ducha («hoy me ducho en casa»), el modelo la recupera con `termo_ducha(omitir=false)`, que pide confirmación, y la revisión de las 11:45 no la vuelve a quitar.
- Ante cualquier fallo (calendario sin autorizar, termo caído o sin confirmar) no omite nada y reintenta en la siguiente revisión: el termo calienta como siempre, que es lo seguro. Si falla a medias, guarda las que sí omitió: salen en el briefing y no se vuelven a tocar ese día. El log solo guarda el tipo de error y el número de duchas, nunca títulos ni horas.
- La línea del briefing dice que hay «un entreno o un partido», sin la palabra clave tal cual. Un estado guardado que no se pueda leer se ignora.
- Sin palabras clave, en hibernación (`/sleep`) o sin las herramientas `gcal_list_events`, `termo_plan` y `termo_ducha` conectadas, no hace nada.

---

## 9. Vigilante del bot de Tradeando (`tradeando`)

El bot de alertas de Tradeando (`INTEGRATIONS.md` §4.9) lo lanza un cron a las 15:30 Madrid de lunes a viernes. Si no arranca o se cae, nadie lo nota y el usuario se queda sin alertas.

- Cada `TRADEANDO_WATCH_INTERVAL_MINUTES` (5 por defecto; 0 lo desactiva), `run_tradeando_watch` llama a `tradeando_status` **sin LLM**.
- El servidor MCP decide si el bot debería estar en marcha:
  - de lunes a viernes;
  - desde las 09:35 NY y las 15:35 Madrid (lo que llegue después) hasta el cierre de sesión.
- `health.alert` se activa si el bot no ha arrancado hoy, no da latido en 3 min, terminó por un error, se quedó 5 min sin datos de Alpaca o dejaron de llegar velas.
- El problema tiene que verse en **dos revisiones seguidas** (`tradeando_pending`), para no avisar por un latido tardío al despertar el portátil. Luego avisa **una vez** (`tradeando_down_since`).
- Si el bot vuelve a funcionar, avisa también, porque mientras estaba caído no llegaban sus alertas. Si la sesión termina sin recuperarse, no dice nada más.
- La incidencia se olvida al cambiar de día.
- No avisa en horario de silencio. Se entrega también en hibernación, como el vigilante del termo.
- Sin el servidor `tradeando` conectado no hace nada.

---

## 10. «Casa y día» del Morning Briefing

El briefing cierra con un bloque de una línea por dato **renderizado íntegramente en código** (`proactivity/briefing_data.py`, ADR-024), sin intervención del LLM, de modo que nunca puede alucinar un estado del termo ni recalcular cifras.

| Dato | Fuente | Cuándo se incluye |
|---|---|---|
| Tiempo de hoy | Open-Meteo (sin clave ni cuenta) | Solo si están definidas `WEATHER_LATITUDE` y `WEATHER_LONGITUDE` |
| Aviso del termo (`🚿`) | `termo_estado` (si está en `off`) o `termo_skipped_showers` en `kv_state` (§8) | Solo si el termo está en `off` o si hoy se omitió alguna ducha por un entreno (en `auto` normal se omite por completo) |
| Sesión de ayer de Tradeando | `tradeando_today` con la fecha de ayer | Si ayer fue laborable y la herramienta está conectada |
| Aviso de sesión de hoy | Nota fija en código | De lunes a viernes, si `tradeando_today` está conectada |

- El briefing completo cuesta **una sola petición al LLM sin herramientas** (JSON estricto para correos importantes y enfoque del día).
- Las coordenadas se envían redondeadas a 2 decimales (≈1 km). La previsión es de 2 días (hoy va a «Casa y día» y los dos días al contexto del enfoque), con las horas de lluvia probable (≥ 50 %).
- Si Open-Meteo falla o tarda más de 10 s, el briefing sale sin el tiempo. El log solo guarda el tipo de error, porque el mensaje lleva la URL con las coordenadas.
- El precio de la luz y el plan del termo ya no se precargan: el usuario solo los quiere cuando pregunta (para poner la lavadora, por ejemplo), y entonces el modelo usa `pvpc_precios`, `lavadora_mejor_inicio` o `termo_plan`.
- El aviso de sesión no conoce los festivos de EE. UU.

---

## 11. Vencimientos (`VENCIMIENTOS.md`)

Fechas que no se pueden pasar (seguros, impuestos, renovaciones) viven en `VENCIMIENTOS.md`, en `ALFRED_VAULT_DIR`. Alfred crea la plantilla si no existe y nunca la sobrescribe. Una línea por vencimiento:

```
- 2027-03-15 | Seguro del coche | anual | avisar 30, 7, 1
```

- La fecha admite `AAAA-MM-DD` o `DD/MM/AAAA`. `anual` y `avisar …` son opcionales.
- Sin `avisar`, se avisa 30, 7 y 1 días antes. El mismo día se avisa siempre.
- Las líneas marcadas `[x]` y los comentarios HTML se ignoran. De las líneas que no se entienden solo se registra cuántas son.
- Cada `DUE_DATES_INTERVAL_MINUTES` (60 por defecto; 0 lo desactiva), `run_due_dates_check` lee la nota **sin LLM** y envía un mensaje por vencimiento con el botón `✅ Hecho`, que deja de avisar de esa fecha.
- Si el portátil estuvo apagado y se cruzaron varios umbrales, solo se avisa del más cercano.
- Un vencimiento pasado se sigue avisando durante 7 días («Venció ayer…»).
- El estado (`due_dates_notified` en `kv_state`) se guarda después de cada envío correcto: si el envío falla, se reintenta en la siguiente revisión.
- Cambiar el título o la fecha de una línea crea un vencimiento nuevo, con sus avisos desde cero. Un vencimiento `anual` vuelve a avisar al año siguiente.
- No avisa en horario de silencio. Se entrega también en hibernación (`/sleep`), como los recordatorios.

---

## 12. Vigilante del PC (`config/pc_watch.yaml`)

Comprueba **sin LLM** el estado del portátil (`system/pc_watch.py`). Qué se vigila se declara en `config/pc_watch.yaml` (local, sin versionar; plantilla en `config/pc_watch.example.yaml`), que se relee en cada revisión: los cambios se aplican sin reiniciar. Todos los bloques son opcionales y sin el fichero no se vigila nada.

| Bloque | Qué detecta |
|---|---|
| `systemd` | Servicios y timers en estado `failed`, de usuario y de sistema, salvo los de `ignore` |
| `fresh_files` | El fichero más reciente de un patrón supera `max_age_hours`: un cron o una copia de seguridad que ha dejado de ejecutarse |
| `disks` | Punto de montaje ausente o con menos espacio libre que `min_free_percent` |
| `battery` | Portátil sin cargador y batería por debajo de `min_percent` |
| `memory` | Memoria disponible por debajo de `min_available_percent`, swap por encima de `max_swap_percent` o presión de memoria (`/proc/pressure/memory`, `avg60`) por encima de `max_pressure_avg60` (ADR-039) |
| `timers` | Un timer de systemd (`unit`, `scope`) que no se dispara desde hace más de `max_age_hours` o que no está activo (ADR-039) |
| `restartable_units` | No vigila: lista los servicios `--user` que `/status` deja reiniciar con «🔁 Reiniciar un servicio» (ADR-039) |

- Cada `PC_WATCH_INTERVAL_MINUTES` (15 por defecto; 0 lo desactiva), `run_pc_watch` ejecuta las comprobaciones.
- Una incidencia tiene que verse en **dos revisiones seguidas**. Luego se avisa **una vez**, y otra vez cuando se resuelve («✅ Resuelto: …»).
- Si una comprobación no se puede evaluar (por ejemplo, `systemctl` no responde), sus incidencias se quedan como estaban.
- El estado (`pc_watch_state` en `kv_state`) se guarda solo si el mensaje se ha enviado.
- `/status` muestra la línea **PC** con las incidencias activas.
- No avisa en horario de silencio. Se entrega también en hibernación.
- Solo funciona con Alfred y el portátil en marcha: no puede avisar de su propia caída.
- Fuera de temporada, la regla del informe SM1 avisará una vez y seguirá activa hasta que se quite o vuelva a haber informes.

---

## 13. Datos del reloj en el briefing y las revisiones (ADR-019)

La app «Alfred Salud» envía los datos del reloj a las 07:30 y a las 22:00 (`INTEGRATIONS.md` §7). Las tareas no los consultan: los resume el código (`alfred/health/summary.py`) y los añade como bloque externo `salud`, sin peticiones nuevas (ADR-014).

Al usuario no le interesan las cifras en sí, sino recomendaciones para el día o los siguientes y el complemento de sus entrenos. Por eso:
- El briefing no las lista: solo da, si los datos la justifican, una recomendación breve para el día (descanso, actividad, sueño, hidratación o carga de entreno).
- La revisión del domingo las usa para una o dos recomendaciones dentro de los focos de la semana.
- La revisión de Hevy las cruza con la carga del gimnasio.
- En la conversación, el modelo consulta `health_summary` antes de recomendar sobre nutrición, sueño, descanso o entreno (`INTEGRATIONS.md` §4.7).

| Tarea | Resumen | Contenido |
|---|---|---|
| Morning Briefing | `night_summary` | Sueño de anoche con horario y fases; pulso en reposo y HRV nocturna frente a la media de los 7 días anteriores; pasos, siestas y entrenos de ayer, con las kcal que Zepp apunta en ellos |
| Revisión del domingo | `week_summary` | Los 7 últimos días frente a los 7 anteriores: sueño medio (y profundo y REM), siestas, pulso en reposo, HRV, pasos, entrenos por tipo y el detalle por día |
| Revisión de Hevy (viernes) | `week_summary` | Lo mismo, para relacionar la carga del gimnasio con el sueño y la recuperación |

- Sin datos, el bloque no aparece (en Hevy, «sin datos del reloj»).
- Los pasos del día en curso no entran en la media semanal: en la revisión de Hevy de las 10:00 o en la del domingo la bajarían. En el detalle por día salen como «hasta ahora».
- Una sesión de sueño de menos de 3 horas es una **siesta** (`NIGHT_MIN`): no cuenta como noche y va con la actividad del día. Las siestas que Zepp repite (solapadas, o con la misma duración y justo una hora después, ±1 min) cuentan una vez. Dos siestas distintas de la misma duración a otra distancia cuentan las dos.
- La línea del sueño de anoche solo aparece si el reloj registró alguna noche en los 7 días anteriores; el usuario no suele dormir con él. Si hay noches recientes y a las 08:00 todavía no ha llegado la de hoy, el resumen lo dice y da el resto.
- A primera hora, el pulso en reposo y la HRV pueden ser del día anterior; el resumen lo indica.
- Los prompts piden recomendaciones apoyadas en las cifras, sin consejos médicos.

---

## 14. Cuotas de la SM1 (ADR-021)

Los sábados el usuario apuesta prepartido en la Superliga Masculina de voleibol (SM1) y antes tenía que entrar una y otra vez en las casas para ver si ya habían publicado los partidos. `run_sm1_odds_watch` (`proactivity/sm1_odds.py`) lo revisa **sin LLM** y avisa por Telegram en cuanto una casa tiene la **cuota de ganador** (mercado 1-2) de algún partido de la jornada. Alfred solo avisa: nunca apuesta, ni entra en ninguna casa, ni maneja sus credenciales.

| Dato | Fuente | Coste |
|---|---|---|
| Calendario de la jornada | API público de la RFEVB (`rfevb.fontventa.com`, grupo `SM1_RFEVB_GROUP_ID`), jornada actual y próxima | Gratis y sin clave; se guarda 3 horas en el estado |
| Cuotas de cada casa | OddsPapi `odds-by-tournaments` (torneo `SM1_ODDSPAPI_TOURNAMENT_ID`, mercado `231` «Winner») | 1 petición por casa y revisión |
| Cuota que queda | OddsPapi `/v4/account` | No gasta peticiones |
| Nombres de los partidos | OddsPapi `/v4/fixtures` | 1 petición cuando una casa publica partidos cuyo nombre aún no se tiene, y solo si sobra cuota tras consultar las casas |

**Ventana y frecuencia** (con los valores por defecto):
- La ventana empieza `SM1_ODDS_START_HOURS` (18) horas antes del **primer partido de la jornada** y termina cuando empieza. Las horas de la RFEVB son peninsulares; en los partidos de Canarias se usa la hora «en la Península».
- Al principio revisa cada `SM1_ODDS_SLOW_MINUTES` (60), y en las últimas `SM1_ODDS_FAST_HOURS` (6), cada `SM1_ODDS_FAST_MINUTES` (15).
- El job despierta cada 5 minutos, pero solo consulta OddsPapi cuando toca. Fuera de la ventana solo relee el calendario de la RFEVB, como mucho cada 3 horas. Si no hay nada que pedir (`needs_network`), ni siquiera abre una conexión.
- No revisa en horario de silencio (`QUIET_HOURS_*`); avisa también en hibernación.

**Aviso**:
- Uno por casa y jornada, que se identifica por su número y la temporada: si la RFEVB cambia de día el primer partido, no se repiten los avisos. «🏐 SM1: Winamax ya tiene cuotas (jornada 6)», con los partidos que ya tienen las dos cuotas de ganador, su hora y el enlace a la casa.
- Si OddsPapi da el enlace del evento (1xBet), el nombre del partido enlaza a él. El enlace del final es la portada de apuestas de cada casa, o el de `SM1_ODDS_LINKS`.
- Después, esa casa no se vuelve a consultar hasta la jornada siguiente; con todas avisadas, el vigilante no gasta más peticiones esa semana.
- Los partidos cuentan si empiezan entre 12 horas antes del primero y 12 horas después del último de la jornada.

**Cuota de OddsPapi** (plan gratuito: 250 peticiones al mes, se renueva el día 1):
- Antes de cada revisión consulta `/v4/account`. Si quedan menos peticiones que casas por revisar, no consulta y avisa una vez por jornada: que se ha acabado la cuota, o que no quedan peticiones para todas las casas. Los nombres de los partidos solo se piden si sobra alguna. También avisa, una vez por jornada, si OddsPapi rechaza la clave.
- En la J4 y la J5 de 2026/27, OddsPapi recogió las cuotas el sábado entre 3 y 5 horas antes del primer partido. En una semana así se gastan unas 20–30 peticiones; en el peor caso (ninguna casa publica), 36 revisiones por casa.

**Estado** (`sm1_odds_watch` en `kv_state`): calendario guardado, jornada vigilada, casas avisadas, última revisión, equipos de cada partido (`[local, visitante]`), último problema avisado y huella del último pase del sábado entregado (`pass_sent`). Una casa solo se marca como avisada si el mensaje se ha enviado.

**Pase del sábado (ADR-032)**:
- Con `SM1_PREMATCH_DIR` (ruta absoluta), cada vez que una casa publica se guarda `j{jornada}_{casa}_{AAAAMMDDTHHMMSSZ}.json` con sus cuotas de ganador y los equipos (contrato v1; escritura atómica, `0600` en carpeta `0700`). Es el registro de las cuotas que se podían coger, para comparar después con el cierre.
- Con `SM1_BOT_DIR` además, si la revisión guardó alguna instantánea, se ejecuta `<SM1_BOT_DIR>/.venv/bin/python main.py --pase-sabado` (`proactivity/sm1_pass.py`): sin shell, en la carpeta del bot, con `PATH`, `HOME`, `LANG`, `TZ` y `SM1_PREMATCH_DIR` como único entorno y 180 s de límite.
- El bot devuelve un JSON (contrato v1: apuestas, combinada, descartes y avisos) que se valida en código y se envía en HTML, sin LLM, detrás del aviso de cuotas: «🏐 SM1 · Pase del sábado (jornada N)» con selección, partido, hora, cuota y casa, probabilidad, EV y stake de cada apuesta.
- Cuando publica la segunda casa se repite, pero solo se envía si cambia lo apostado (partido, selección, casa, cuota o stake). Si el bot falla o su salida no cumple el contrato, llega un aviso corto con el motivo.

## 15. Consentimientos bancarios de Folio (ADR-028)

Folio sincroniza ING y Kutxabank por PSD2 (Enable Banking) y Trade Republic con una sesión propia; cada consentimiento caduca y hay que renovarlo a mano. El vigilante `folio_consents` (`watchers.py`) lo vigila **sin LLM** cada día a las 09:30.

- **Fuente:** `ledger_consents` de Folio (`provider`, `status`, `validUntil`, `lastSyncedAt`). Si `ledger_consents` no está registrada (Folio arrancó después que Alfred), intenta antes `connect_server("folio")`. Si Folio sigue caído, la revisión termina en silencio y sin cambios.
- **Prólogo:** solo exige las herramientas de calendario (`gcal_list_events`, `gcal_create_event`, `gcal_update_event`), no `ledger_consents`, precisamente para poder reconectar Folio.
- **Lógica pura (`evaluate_folio_consents`)**, por proveedor:

| Estado en Folio | Calendario | Telegram |
|---|---|---|
| `active` sin `validUntil` (IBKR) | Nada | Nada |
| `active` con `lastSyncedAt` de hace 2 días o más | Nada | Un aviso por parón: el acceso vale, pero Folio no consigue sincronizar ni con sus reintentos. Un fallo de un solo día no avisa; sin `lastSyncedAt` (nunca sincronizó) tampoco |
| `active` con `validUntil` | Evento de día completo «🔐 Renovar consentimiento <Proveedor> (Folio)» en `max(hoy, caducidad − FOLIO_CONSENT_LEAD_DAYS)`, con el marcador `folio-consent:<proveedor>:<caducidad>` en la descripción | Un aviso cuando quedan `FOLIO_CONSENT_LEAD_DAYS` días o menos, una vez por caducidad |
| `needs_reauth` / `expired` | **Nada** (decisión del usuario) | Un aviso inmediato, una sola vez hasta que vuelva a `active` (para Trade Republic indica `tools/tr-fetch.py login`; para IBKR, generar otro token Flex, ponerlo en `Folio__Ibkr__Token` y reiniciar Folio; para los bancos, pedir la URL con `POST /api/v1/sync/banks/auth-url` y abrirla en el portátil) |

- **Idempotencia del evento:**
  - Misma caducidad y evento ya conocido → no toca el calendario.
  - Caducidad nueva (consentimiento renovado) con evento conocido → `gcal_update_event` lo mueve. Si falla (el usuario lo borró), lo busca o lo vuelve a crear.
  - Sin evento conocido (primera vez o `kv_state` perdido) → busca con `gcal_list_events` un evento con el marcador exacto y **lo adopta**; si no hay, lo crea.
  - Nunca borra eventos.
- **Estado** (`folio_consent_reminders` en `kv_state`): `{proveedor: {valid_until, event_id, soon_notified_for, reauth_notified, stale_notified_for}}`. El evento se guarda aunque no haya aviso; las marcas de aviso solo cuando Telegram acepta el envío (`on_sent`). Si el calendario falla no se guarda nada y se reintenta al día siguiente.
- `FOLIO_CONSENT_LEAD_DAYS=0` desactiva el vigilante.

## 16. Extractos mensuales de ING fuera de PSD2 (ADR-029)

Tres cuentas de ING no van por PSD2 y Folio no puede sincronizarlas: **Cuenta Naranja**, **Plan de Pensiones** y **Préstamo Personal**. Hay que descargar sus PDF y enviárselos a Alfred por Telegram con `#extracto`: Folio los convierte, los valida y los importa (`INTEGRATIONS.md` §4.4b). El vigilante `ing_manual_extracts` (`watchers.py`) lo recuerda **sin LLM**.

- **Disparador:** cada día a las `FOLIO_ING_MONTHLY_REMINDER_HOUR` (18, entre 12 y 22) si `FOLIO_ING_MONTHLY_REMINDER_ENABLED`.
- **Prólogo:** exige `gcal_list_events` y `gcal_create_event`. No necesita Folio ni `gcal_update_event`/`gcal_delete_event`.
- **Lógica pura** (`first_sunday_of_month`, `target_ing_sunday`, `evaluate_ing_monthly_extracts`):
  - El primer domingo del mes es el único día 1..7 con `weekday() == 6`.
  - **Calendario:** asegura el primer domingo de este mes si aún no ha llegado; desde ese domingo (incluido), el del mes siguiente. Así siempre queda agendado el próximo con semanas de antelación y nunca se crea un evento en el pasado. Ej.: el lunes 2026-12-07 agenda `2027-01-03 18:00–18:30`.
  - **Telegram:** el primer domingo del mes, un único aviso con el checklist de las 3 cuentas y la indicación de enviar cada PDF con `#extracto`.
- **Idempotencia del evento:** si el mes objetivo ya está en el estado, no toca el calendario. Si no, busca con `gcal_list_events(query="folio-ing-monthly")` un evento cuya descripción tenga `folio-ing-monthly:YYYY-MM` como **línea completa** y lo adopta; si no hay, lo crea (30 minutos, hora local con zona). Nunca borra.
- **Estado** (`folio_ing_monthly_reminders` en `kv_state`): `{"events": {"YYYY-MM": "<event_id>"}, "last_notified_month": "YYYY-MM"}`; `events` guarda los últimos 12 meses. El mes avisado solo se marca cuando Telegram acepta el envío (`on_sent`). Si el calendario falla no se guarda el evento y se reintenta al día siguiente.
- Si Alfred está apagado a esa hora el primer domingo, ese mes no hay aviso por Telegram (el evento del calendario sí estaba ya creado).

> **Entrega, estado y reintentos (ADR-027):** toda entrega proactiva pasa por `ProactivityEngine._deliver`. Las tareas de sistema o con prompt solo se guardan en la conversación tras enviarse por Telegram (si el envío falla, se reintentan hasta 3 veces). Los trece vigilantes (`watch.py` + `watchers.py`) comparten además un único ejecutor (`run_watcher`) que aplica el prólogo (usuario, hibernación, disparador activo, herramientas MCP y horario de silencio), carga las claves de `kv_state` tolerando valores corruptos y persiste el estado de cada aviso únicamente cuando Telegram acepta el envío (releyendo las claves antes de `on_sent` para no pisar acciones concurrentes como el botón «Hecho»).

## 17. GitHub: CI y pull requests (ADR-036)

- **Disparador:** cada `GITHUB_WATCH_INTERVAL_MINUTES` (30) si hay `GITHUB_TOKEN`. Respeta el horario de silencio: lo pendiente llega al terminar.
- **Lógica pura** (`evaluate_github`): compara la última ejecución terminada de cada workflow y rama, y los pull requests abiertos, con `github_watch_state`.
  - ❌ CI fallido: una ejecución nueva que termina en `failure`, `timed_out` o `startup_failure`. Las canceladas y omitidas no cuentan.
  - ✅ CI recuperado: el mismo workflow y rama pasa después de un fallo avisado.
  - 🔀 Pull request nuevo: un número que no estaba en el estado. Los cerrados se olvidan.
  - Detalle del fallo: para cada CI fallido, el job y el paso que fallaron (`actions/runs/{id}/jobs`, hasta 12 por revisión). Si la consulta falla, el aviso sale sin detalle.
  - ⏳ Pull request parado: abierto y sin cambios desde hace `GITHUB_STALE_PR_DAYS` (7; 0 lo apaga) días. Una vez por cada `updated_at`; los borradores no cuentan.
  - La primera vez que se ve un repo solo se avisa de los fallos de las últimas 24 horas.
- **Estado:** solo se guarda cuando Telegram acepta el aviso; si falla, se repite en la siguiente revisión. Un repo que no se puede leer conserva su estado.
- **Historial:** solo recuentos y nombres de repos; los títulos y ramas no llegan al LLM.
- **Forks:** se descartan las ejecuciones cuyo `head_repository` no es el repo vigilado.
- **Avisos largos:** 12 líneas como mucho, los fallos primero; lo que no cabe queda sin apuntar y sale en la revisión siguiente.
- **Token rechazado (401):** un único aviso, guardado en `github_watch_auth_failed`, que se borra cuando vuelve a funcionar.
- **Token sin permisos:** si todos los repos responden 403 o 404 en tres revisiones seguidas (`github_watch_denied`), un único aviso. Un 403 por límite de peticiones no cuenta.
- `GITHUB_WATCH_INTERVAL_MINUTES=0` o un token vacío lo desactivan.

## 18. Latido externo (ADR-036)

- **Disparador:** cada `DEADMAN_PING_INTERVAL_MINUTES` (5) si `DEADMAN_PING_URL` es una URL `https://` válida. No necesita usuario, y sale también de noche y en hibernación.
- **Efecto:** un GET vacío. No envía avisos por Telegram ni guarda estado; un fallo solo deja una línea en el log, sin la URL.
- Si dejan de llegar latidos (Alfred caído, portátil apagado o sin red), avisa el servicio externo por el canal que el usuario haya configurado allí.

## 19. Señales de 200 WMA (stocks200WMA, ADR-037)

- **Disparador:** cada `STOCKS200WMA_WATCH_INTERVAL_MINUTES` (30; 0 lo apaga) si hay `STOCKS200WMA_DB_PATH`. Respeta el horario de silencio y sale también en hibernación.
- **Lógica pura** (`evaluate_stocks200wma`): compara las señales activas de la tabla `alertas` (clave `símbolo|mercado|señal|disparada_en`) con `stocks200wma_seen` (las 300 últimas). La primera revisión siembra las existentes sin avisar.
- **Aviso:** «📐 200 WMA · señales nuevas», hasta 10 líneas y «… y N más», con «Solo datos de tu bot: no es una recomendación». En el historial solo quedan los símbolos.
- Un esquema distinto del v2 o una base que no se puede abrir se registran en el log (solo el tipo) y no avisan.

## 20. Cierre de jornada de la SM1 (ADR-038)

- **Disparador:** lunes a las `SM1_CLOSE_HOUR` (9; de 7 a 22) si `SM1_CLOSE_ENABLED` y `SM1_BOT_DIR`. Viene apagado por defecto.
- **Ejecución:** `main.py --cierre-jornada` del bot con `sm1_pass.run_bot` (entorno mínimo, sin shell, 180 s, 256 KB de salida y grupo de procesos muerto al acabar).
- **Validación:** contrato v1 estricto (`sm1_close.validate_close`); cualquier número fuera de rango invalida toda la salida.
- **Aviso:** resumen de la jornada (pase del sábado y apuestas reales: liquidadas, aciertos, pendientes, apostado, beneficio, ROI y CLV medio), detalle por apuesta (hasta 25 líneas), resumen de la temporada y avisos del bot. HTML en código, sin LLM.
- **Silencio y repetición:** sin apuestas liquidadas ni pendientes no se envía nada. La huella de la jornada y sus resultados se guarda en `sm1_close_sent` tras el envío; si se liquida algo pendiente, la huella cambia y vuelve a salir.
- **Fallos:** un aviso corto con el motivo (el `error` del bot o su código de salida). En el log, solo el tipo de error o el código.
