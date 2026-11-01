# Motor Proactivo y Tareas Autónomas

El verdadero diferencial de Norberto respecto a un simple bot de chat es su **capacidad proactiva**. No duerme esperando comandos: evalúa periódicamente el estado de tus sistemas y se comunica contigo cuando hay valor real que aportar.

---

## 1. Arquitectura del Motor Proactivo

El motor de proactividad se ejecuta en un bucle secundario dentro del proceso del bot mediante `APScheduler` (`AsyncIOScheduler`) acoplado al loop de `asyncio`.

```mermaid
sequenceDiagram
    autonumber
    participant Clock as APScheduler (Cron/Interval)
    participant Watcher as Watcher / Worker
    participant MCP as Servidores MCP (Solo Nivel 🟢)
    participant LLM as Capa LLM Agnóstica
    participant TG as Telegram Bot Dispatcher
    participant User as Tu Móvil

    Note over Clock: 08:00 AM (Lunes-Domingo)
    Clock->>Watcher: Dispara Tarea "Morning Briefing"
    Watcher->>MCP: gcal_list_events(days_ahead=1, days_behind=0)
    Watcher->>MCP: vault_read_note("00_Inbox/...")
    MCP-->>Watcher: Datos agregados de agenda y notas
    Watcher->>LLM: "Sintetiza un briefing ejecutivo conciso para hoy"
    LLM-->>Watcher: Texto estructurado con prioridades y citas
    Watcher->>TG: Enviar mensaje al User ID autorizado
    TG->>User: 📲 Notificación: "Buenos días. Tienes 3 eventos hoy..."
```

> **Principio de Seguridad:** Las tareas proactivas operan exclusivamente con herramientas de nivel 🟢 (`auto`). Jamás modifican bases de datos ni escriben notas sin tu consentimiento explícito; ante cualquier acción requerida, presentan botones inline.

---

## 2. Rutinas Autónomas Programadas

### 2.1. Morning Briefing (08:00 Diariamente)
- **Objetivo:** Claridad y foco mental antes de iniciar la jornada.
- **Acciones:**
  1. Consulta eventos de Google Calendar para el día en curso (`gcal_list_events`).
  2. Lee notas sin procesar en `00_Inbox` del Segundo Cerebro (`vault_read_note`).
  3. Comprueba el historial reciente en Hevy para determinar si hoy toca entrenamiento.
  4. Sintetiza un briefing ejecutivo directo sin relleno.

### 2.2. Vigilante Post-Entreno (Cada 30 min entre 18:00 y 22:00)
- **Objetivo:** Detectar la finalización de una sesión en el gimnasio sin requerir aviso manual ni ensuciar el Vault con escrituras continuas.
- **Flujo:**
  1. **Comprobación silenciosa (Nivel 🟢):** Invoca `hevy_check_new_workouts()`, comparando la API de Hevy con `hevy_workouts.sqlite` sin modificar ningún fichero.
  2. Si no hay entrenamientos nuevos, el proceso finaliza silenciosamente.
  3. Si detecta un entreno nuevo:
     - Extrae métricas clave: volumen total levantado, duración, series y récords batidos (PRs).
     - Envía un mensaje de felicitación por Telegram con un botón interactivo:
       `[ 📥 Sincronizar entrenamiento en Obsidian ]`
     - Al pulsar el botón, se ejecuta `hevy_sync_incremental()`, actualizando SQLite e incrementando el contador de metadatos (regenerando los dashboards Markdown de Obsidian si se alcanzan 10 entrenos acumulados).

### 2.3. Resumen Financiero Semanal (Sábados 10:00)
- **Objetivo:** Control patrimonial pasivo con datos completos y consolidados.
- **Acciones:**
  1. Al ejecutarse el sábado, todos los mercados de la semana están cerrados y los extractos oficiales (Flex Statement de IBKR) reflejan el cierre real del viernes.
  2. Consulta las posiciones activas de brokers, Interactive Brokers y planes de pensiones.
  3. Calcula:
     - **Variación semanal:** Comparativa de cotización respecto al snapshot del sábado anterior.
     - **Rentabilidad histórica por posición:** Desempeño acumulado frente al **precio medio de compra real** (`cost_basis`).
     - **Total patrimonial consolidado:** Valor neto de activos y liquidez en cuenta.
  4. Envía un reporte estructurado y conciso.

### 2.4. Evening Review (21:30 Diariamente)
- **Objetivo:** Cierre de jornada y preparación del día siguiente.
- **Acciones:**
  1. Breve balance de compromisos completados en el calendario.
  2. Recordatorio de la primera cita o evento prioritario de la mañana siguiente.

---

## 3. Comportamiento ante Suspensión y Recuperación de Sesión

Dado que Norberto corre en tu PC local, el equipo puede suspenderse o hibernar durante la noche o fuera de casa:

1. **Configuración de Disparo en APScheduler:**
   - Se configuran parámetros de tolerancia: `misfire_grace_time=3600` (1 hora) y `coalesce=True`.
   - Si el PC despierta a las 08:25 (tras la hora programada del briefing de las 08:00), el scheduler detecta el retraso y despacha el Morning Briefing de inmediato en lugar de descartarlo.
   - Si el retraso supera la ventana de gracia (ej. el PC se enciende a las 14:00), el briefing matutino se omite para evitar notificaciones descontextualizadas.
2. **Reconexión Automática de Long Polling:**
   - Al recuperar la conexión tras suspensión, el cliente de Telegram restablece la conexión Long Polling sin necesidad de reiniciar el servicio.

---

## 4. Prevención de Ruido y Modo No Molestar

1. **Cooldowns:** Si ya se ha enviado una notificación sobre un tema en las últimas 4 horas, Norberto no insistirá salvo urgencia crítica.
2. **Horario de Silencio:** Bloqueo automático de alertas proactivas entre las 23:00 y las 07:30.
3. **Control de Fallos Silencioso:** Si un servidor MCP o API externa no responde durante una comprobación de fondo, se registra en los logs locales de Norberto pero **no** se envía ningún mensaje de error a Telegram para no saturar al usuario con problemas de red transitorios.
