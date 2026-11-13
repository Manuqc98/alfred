# Motor Proactivo, Recordatorios y Tareas Autónomas

Alfred no solo responde: te escribe cuando hay algo útil que decir, recuerda lo que le pides y ejecuta tareas que programas hablando con él. Todo vive en `src/alfred/proactivity/` sobre `APScheduler` (`AsyncIOScheduler`) dentro del mismo proceso.

---

## 1. Piezas

| Pieza | Disparador | ¿Usa LLM? | Persistencia |
|---|---|---|---|
| Tareas de sistema (briefing, revisión semanal, revisión de Hevy, informe de IBKR) | Crontab sembrado en `scheduled_jobs` | Sí (`run_background_task`) | Fila con `system_key`; cancelable con `/reminders` |
| Recordatorios del usuario (`message`) | Fecha ISO o crontab | No | `scheduled_jobs` |
| Tareas del usuario (`prompt`) | Fecha ISO o crontab | Sí | `scheduled_jobs` |
| Heartbeat | Cada `HEARTBEAT_INTERVAL_MINUTES` en `[HEARTBEAT_START_HOUR, HEARTBEAT_END_HOUR)` | Sí (modelo ligero si existe) | Últimos 3 avisos en `kv_state` |
| Vigilante del termo | Cada `TERMO_WATCH_INTERVAL_MINUTES` (15) fuera del horario de silencio | No | Último id de alerta y caída del demonio en `kv_state` |
| Vigilante de Tradeando | Cada `TRADEANDO_WATCH_INTERVAL_MINUTES` (5); solo avisa en sesión de mercado | No | Incidencia pendiente y caída del bot en `kv_state` |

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
    else Tarea con prompt
        E->>O: run_background_task(prompt) — sin historial, solo tools auto
        O-->>E: texto o None ([SILENT])
        E->>TG: mensaje (si hay texto)
    end
    E->>DB: añade el mensaje a la sesión principal (para poder responderlo)
    E->>DB: desactiva la tarea si era única
```

---

## 2. Tareas de Sistema (sembradas al primer arranque)

| `system_key` | Cuándo | Contenido |
|---|---|---|
| `morning_briefing` | `0 8 * * *` | Eventos de hoy, tareas pendientes/vencidas, correos sin leer de la bandeja principal, notas del inbox. También bajo demanda con `/briefing`. Datos precargados sin LLM (`BRIEFING_SOURCES` y listado del inbox leído del disco): una sola petición, con las lecturas de `BRIEFING_TOOLS` por si falta algún detalle. Su prompt sale siempre del código, no de la fila sembrada. |
| `hevy_weekly` | `0 10 * * fri` | Repaso de la semana de gimnasio con IA y borrado de las rutinas y carpetas «Semana …» (ver §5). |
| `ibkr_weekly` | `0 15 * * fri` | Sin LLM.<br>1. Lanza `broker_sync`, que descarga el extracto Flex oficial de Interactive Brokers.<br>2. Lee las posiciones abiertas del CSV (`finance/ibkr_report.py`).<br>3. Envía el valor, el coste y la ganancia o pérdida latente, las 3 posiciones que más ganan y las 3 que más pierden, y la rentabilidad de cada activo en su divisa.<br>Si la sincronización falla, avisa y usa el último extracto con su fecha. Los datos son del cierre del día hábil anterior. |
| `weekly_review` | `0 19 * * sun` | Entrenos de la semana, agenda destacada, tareas y notas nuevas; 3 focos para la siguiente. |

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

## 4. Heartbeat (proactividad sin ruido)

Cada 2 horas (`HEARTBEAT_INTERVAL_MINUTES`, por defecto 120) dentro del horario despierto, Alfred revisa la checklist editable `HEARTBEAT.md` de `ALFRED_VAULT_DIR` (por defecto: eventos en las próximas 2 horas que requieran preparación, correos sin leer que requieran acción hoy y tareas vencidas). Recibe además los 3 últimos avisos enviados para no repetirlos.

- **Datos precargados**: antes de llamar al LLM, Alfred consulta directamente, sin LLM, las fuentes de `HEARTBEAT_SOURCES` (`gcal_list_events` de hoy y mañana, `gtasks_list_tasks` y `gmail_list_unread`) con `collect_tool_context`. El resultado, enmascarado y encapsulado, va en el prompt.
  - Así el modelo ligero no puede responder `[SILENT]` sin haber mirado nada.
  - Cada latido cuesta una sola petición al LLM.
  - Solo recibe las lecturas de `HEARTBEAT_TOOLS` (calendario, tareas, un hilo de correo y el vault) para los puntos de la checklist que esos datos no cubran. El catálogo completo multiplicaba por diez los tokens de cada latido.
- Si nada requiere atención responde `[SILENT]` y no se envía nada.
- Respeta `QUIET_HOURS_START`/`QUIET_HOURS_END` (por defecto 23:00–07:30) y la hibernación.
- Usa `LLM_LIGHT_MODEL` si está configurado para abaratar las comprobaciones.
- Desactivable con `HEARTBEAT_ENABLED=false`.

---

## 5. Revisión semanal de Hevy (viernes 10:00)

Sustituye al vigilante post-entreno, que miraba Hevy cada 30 minutos de 18:00 a 22:00. El usuario prefiere un repaso por semana; si quiere ajustar algo, se lo pide a Alfred en el chat.

1. **Importa** los entrenos nuevos con `hevy_sync_incremental` (sin LLM).
2. **Localiza carpetas y rutinas «Semana …»** (`hevy_get_folders` + `hevy_list_routines`, `proactivity/hevy_week.py`). Las rutinas y carpetas fuera de ellas no se tocan.
3. **Precarga** con `hevy_query_sql` los entrenos desde el lunes y, por ejercicio, el mejor 1RM estimado de la semana frente al de antes (redondeados a 1 decimal), para detectar marcas personales.
4. **Repasa con IA** (Flash-Lite, `HEVY_WEEKLY_PROMPT`, lecturas `HEVY_WEEKLY_TOOLS`): entrenos realizados, nuevos récords (si los hay) y un análisis conciso.
5. **Borra** con código, no con el LLM, las rutinas de las carpetas «Semana …» (`hevy_delete_routine`) y, si no ha fallado ninguna rutina de esa carpeta, también la propia carpeta (`hevy_delete_folder`) para dejar sitio a la semana siguiente.
   - Se borran aunque falle el repaso.
   - No se borra nada si no se pueden leer las rutinas o carpetas.
   - El mensaje lista las rutinas y carpetas borradas y las que fallaron.

El mensaje queda en la conversación, así que puedes pedir ajustes o la nueva planificación respondiendo a él.

---

## 6. Ejecución en Segundo Plano y Continuidad

`AgentOrchestrator.run_background_task`:
- Contexto efímero (system prompt con memoria + prompt de la tarea); no arrastra historial de días anteriores.
- Solo herramientas `auto`, sin `schedule_*`, `memory_*` ni borrados (`gcal_delete_event`, `hevy_delete_routine`, `hevy_delete_folder`); las de nivel 🟡/🟠 devuelven error.
- El texto final se guarda en la sesión principal como `[Mensaje automático de Alfred — <título>]` + respuesta, de modo que puedes contestar ("¿y lo de las 10?") con contexto. Si en ese momento hay una confirmación pendiente, no se toca el historial.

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
- Se entrega también en hibernación (`/sleep`), como los recordatorios: son errores que el usuario quiere saber.
- Sin el servidor `wiz-termo-pvpc` conectado no hace nada.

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

