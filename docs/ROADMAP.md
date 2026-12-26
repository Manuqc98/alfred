# Plan de Implementación (Roadmap)

Este roadmap desglosa la construcción de Alfred en fases incrementales y verificables. Cada fase produce un entregable funcional y testeado antes de pasar a la siguiente.

---

## 🗺️ Fases del Proyecto

```mermaid
flowchart LR
    F0["Fase 0: Alineación y Documentación"] --> F1["Fase 1: Gateway Telegram & Auth"]
    F1 --> F2["Fase 2: Capa LLM Agnóstica & Voz"]
    F2 --> F3["Fase 3: Cliente MCP & Permission Gate"]
    F3 --> F3b["Fase 3b: Hevy Incremental en Segundo-Cerebro"]
    F3b --> F4["Fase 4: Motor Proactivo & Resumen Financiero"]
    F4 --> F5["Fase 5: Servicio Daemon systemd"]
    F5 --> F6["Fase 6: Endurecimiento y coherencia"]
    F6 --> F7["Fase 7: Recordatorios y heartbeat"]
    F7 --> F8["Fase 8: Memoria a largo plazo"]
    F8 --> F9["Fase 9: Captura y nuevos canales"]
```

---

### Fase 0: Alineación y Documentación de Seguridad
- [x] Corregir inventario real de herramientas MCP (54 herramientas entre `segundo-cerebro`, `mcp-obsidian` y `markitdown`).
- [x] Documentar la capa de abstracción agnóstica de LLM (`LLMProvider`).
- [x] Diseñar el Permission Gate y los 4 niveles de seguridad en `docs/SECURITY.md`.
- [x] Reemplazar la alerta diaria de finanzas por el Resumen Financiero Semanal (Sábados 10:00).
- [x] Detallar el ciclo de vida dual del Vault (`vault_*` directo vs `mcp-obsidian` REST) y la capacidad de auto-levantar Obsidian.
- [x] Eliminar el comando rígido `/obsidian` en favor de interacción natural supervisada.
- **Criterio de éxito:** Documentación 100% alineada con la realidad técnica del entorno.

---

### Fase 1: Esqueleto del Proyecto y Gateway de Telegram
- [x] Inicializar el proyecto con `uv init`.
- [x] Configurar variables de entorno mediante `pydantic-settings` (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USER_ID`, etc.).
- [x] Configurar `python-telegram-bot` en modo asíncrono con **Long Polling**.
- [x] Implementar middleware global de autorización Zero-Trust (rechazar en silencio cualquier ID no autorizado).
- [x] Implementar comandos base: `/start`, `/ping`, `/status`.
- [x] Implementar utilidades de formateo HTML seguro y fragmentación de mensajes largos (>4096 caracteres).
- [x] Pruebas unitarias con `pytest` y `pytest-asyncio`.
- **Criterio de éxito:** El bot responde a tus mensajes en Telegram, ignora silenciosamente a cualquier otro usuario y pasa todos los tests.

---

### Fase 2: Capa LLM Agnóstica, Memoria Amplia y Voz
- [x] Implementar el paquete `alfred/llm/`:
  - [x] Tipos neutros (`Message`, `ToolSpec`, `ToolCall`, `ToolResult`, `LLMResponse`).
  - [x] Interfaz abstracta `LLMProvider`.
  - [x] Adaptador `GeminiProvider` (`google-genai` Flash / Pro).
  - [x] Registry / Factory con selección por `.env` (`LLM_PROVIDER`, `LLM_MODEL`).
  - [x] Batería de tests de contrato comunes para proveedores.
- [x] Diseñar el System Prompt con la identidad de Alfred, directrices ejecutivas, zona horaria (`Europe/Madrid`) y fecha/hora dinámica.
- [x] Implementar memoria conversacional persistente en SQLite (`alfred.db`) con ventana activa de **50 a 100 mensajes**.
- [x] Añadir soporte para notas de voz de Telegram:
  - [x] Descarga de audio `.oga`.
  - [x] Transcripción local con `faster-whisper`.
  - [x] Inyección del texto en el bucle del agente.
- **Criterio de éxito:** Puedes conversar por texto o notas de voz con amplio contexto, y el motor de LLM puede cambiarse desde la configuración sin romper la lógica.

---

### Fase 3: Integración MCP, Gestor de Obsidian y Permission Gate
- [x] Crear el cliente MCP en Python para interactuar con los servidores locales por `stdio`:
  - [x] `segundo-cerebro` (Vault, Hevy, Finanzas, Google Calendar, Cultura).
  - [x] `mcp-obsidian` (REST API).
  - [x] `markitdown` (Conversión documental).
- [x] Implementar gestor de vida de Obsidian (`alfred/system/obsidian.py`):
  - [x] Detección de disponibilidad del puerto REST.
  - [x] Capacidad de levantar Obsidian en la sesión gráfica (`DISPLAY=:0 flatpak run md.obsidian.Obsidian &`).
- [x] Implementar el **Permission Gate**:
  - [x] Clasificación estricta (🟢 `auto`, 🟡 `confirm`, 🟠 `confirm_destructive`, 🔴 `deny`).
  - [x] Interceptación y renderizado de teclados inline en Telegram con los argumentos reales.
  - [x] Flujo de doble confirmación destacada para acciones destructivas (hoy: `gtasks_delete_task`; eventos y rutinas se borran sin confirmación desde ADR-012; `obsidian_delete_file` está denegada).
- [x] Defensas contra Prompt Injection (encapsulación XML `<untrusted_external_content>`, validación canónica de rutas en Vault y tests de red-team).
- **Criterio de éxito:** Alfred consulta datos reales de tus herramientas y exige confirmación explícita antes de sobrescribir notas o borrar datos (modelo de permisos revisado en la Fase 6, ver ADR-009).


---

### Fase 3b: Métodos Aditivos en Segundo-Cerebro (Hevy)
- [x] Realizar copia de seguridad local con timestamp en `~/.gemini/config/backups/`.
- [x] Implementar en `hevy_db.py` y exponer en `segundo_cerebro_mcp.py` **exclusivamente métodos nuevos**:
  - `hevy_check_new_workouts()`: comprobación ligera de nuevos entrenos sin mutar base de datos ni Vault.
  - `hevy_sync_incremental(limit=15)`: sincroniza entrenos y gestiona el contador `pending_dashboards_count` en la tabla `sync_metadata` de `hevy_workouts.sqlite` (regenerando dashboards cada 10 entrenos).
  - `hevy_regenerate_dashboards()`: regeneración manual y puesta a cero del contador.
- [x] Actualizar la documentación técnica en `~/SegundoCerebro/AGENTS.md` (Sección 5).
- **Criterio de éxito:** Los métodos nuevos funcionan de forma aislada sin afectar las funciones originales que utiliza Antigravity.

---

### Fase 4: Motor de Proactividad y Resumen Financiero Semanal
- [x] Configurar `APScheduler` con tolerancia a suspensión (`misfire_grace_time=3600`, `coalesce=True`).
- [x] Implementar el *Morning Briefing* (08:00 diario y comando `/briefing` bajo demanda):
  - Recolección de Google Calendar y notas de Obsidian.
  - Síntesis y envío push a Telegram.
- [x] Implementar el vigilante post-entreno (18:00–22:00, cada 30 min):
  - Consulta silenciosa (`hevy_query_sql`).
  - Envío de felicitación con volumen, series y récords (PRs).
  - Sustituido en noviembre de 2026 por la revisión semanal de los viernes (ADR-017).
- [x] Implementar el *Resumen Financiero Semanal* (Sábados 10:00):
  - Consulta patrimonial (`finance_get_summary`, `finance_list_positions`).
  - Desglose por posición y rendimiento.
  - Retirado en noviembre de 2026: solo leía la base de datos de finanzas y las plataformas no se sincronizan solas (no todas tienen API oficial).
- [x] Implementar la *Evening Review* (21:30):
  - Cierre de jornada y primer evento del día siguiente.
  - Retirada después: el usuario solo quiere el briefing matutino.
- **Criterio de éxito:** Alfred ejecuta su planificador autónomo en segundo plano y te envía el resumen matutino y el resumen financiero semanal completo sin intervención manual.

---

### Fase 5: Empaquetado como Servicio Daemon (`systemd`) y Control de Ciclo de Vida
- [x] Crear el fichero unitario de servicio de usuario (`~/.config/systemd/user/alfred.service`).
- [x] Endurecimiento con `UMask=0077`, `NoNewPrivileges=yes` y `PrivateTmp=yes`.
- [x] Configurar inicio automático con sesión (`systemctl --user enable alfred`).
- [x] Configurar `SuccessExitStatus=1 130 143` para evitar reinicios cíclicos de systemd tras `/shutdown`.
- [x] Control remoto de ciclo de vida en Telegram: modo hibernación (`/sleep`), despertar (`/wake`), wake-on-message y apagado confirmado (`/shutdown`).
- [x] Scripts rápidos locales `bin/alfred-start`, `bin/alfred-stop`, `bin/alfred-status`.
- **Criterio de éxito:** Alfred opera de forma fiable como servicio de usuario de systemd y permite control remoto desde Telegram.


---

### Fase 6: Endurecimiento y Coherencia Documentación ↔ Código
- [x] Ventana de historial recortada al primer turno de usuario (evita errores 400 de Gemini con pares herramienta incompletos).
- [x] Botones ignorados se invalidan al enviar otro mensaje; los callbacks antiguos ya no se descartan en silencio en `auth_guard`.
- [x] Ejecución de herramientas unificada (`_execute_call`) con redacción, truncado configurable y `MAX_TOOL_ITERATIONS`.
- [x] Tono persistente (`kv_state`), conexión en caliente de `mcp-obsidian`, fallback `vault_read_note(relative_path)`.
- [x] `REDACTION_ALLOWLIST` para DNI/NIE propios; modelo de respaldo y temperatura configurables.
- [x] Permisos revisados (ADR-009) y documentación alineada con el código.

### Fase 7: Recordatorios, Tareas Programadas y Heartbeat
- [x] Tabla `scheduled_jobs` y herramientas `schedule_create/list/cancel`; rutinas de sistema sembradas como filas cancelables.
- [x] Recordatorios con botones Hecho / +1h / Mañana y comando `/reminders`.
- [x] `run_background_task` sin historial, solo `auto`, `[SILENT]` y entrega en la sesión principal.
- [x] Heartbeat con `HEARTBEAT.md`, horario de silencio y modelo ligero opcional; vigilante de Hevy determinista; revisión semanal.

### Fase 8: Memoria a Largo Plazo
- [x] `USER.md` / `MEMORY.md` en el vault inyectados en el prompt; `memory_add/replace/remove` con límite de tamaño.
- [x] Consolidación automática antes de `/clear`.
- [x] Búsqueda FTS5 en todas las conversaciones (`conversation_search`).

### Fase 9: Captura Rápida y Nuevos Canales
- [x] `+texto` / `/nota` con enrutado por hashtag (`config/capture_routes.yaml`) y herramienta `vault_append`.
- [x] Enlaces → resumen + "Leer después" (`/leer`).
- [x] Fotos (Gemini multimodal) y documentos (`markitdown`).
- [x] Reacción 👀, typing continuo y mensaje de progreso en vivo.

### Fase 10: Gmail (solo lectura)
- [x] Scope `gmail.readonly` en el cliente OAuth de Google de `segundo-cerebro` sin invalidar tokens anteriores.
- [x] Herramientas `gmail_list_unread`, `gmail_search`, `gmail_read_thread` (🟢).
- [x] Correos sin leer en el Morning Briefing y en la checklist del heartbeat.
- [ ] Siguiente paso: borradores (🟢), envío y respuesta (🟡), archivar/etiquetar y papelera (🟠) con scope `gmail.modify`.

### Fase 11: Coste de la API bajo control
- [x] Gemini de pago con Flash-Lite y créditos de Google AI Pro (ADR-013).
- [x] Contador de consumo por petición, `/consumo` y avisos de presupuesto; aviso de saldo agotado (402).
- [x] System prompt estable (hora en el mensaje del usuario) para la caché implícita, historial con resultados antiguos recortados, heartbeat cada 2 h con pocas herramientas, briefing en una petición y consultas en paralelo (ADR-014).

### Fase 12: Modo «piensa a fondo»
- [x] `/pensar`: dossier con lecturas de Alfred, Gemini 4 Argon vía el CLI de Antigravity (aislado y sin permisos) y respaldo por API (ADR-015).

### Fase 13: Finanzas sin LLM
- [x] Informe semanal de IBKR (viernes 15:00): `broker_sync` + rentabilidad por activo desde el extracto Flex (ADR-016).
- [x] Extractos por Telegram con `#extracto` y botón «📊 Actualizar patrimonio».
- [x] Evento trimestral en Google Calendar para actualizar el patrimonio con los extractos manuales.

### Fase 14: Revisión semanal de Hevy
- [x] Viernes 10:00: importar entrenos, repaso con IA frente a lo planificado y borrado de las rutinas de las carpetas «Semana …» (ADR-017).

### Fase 15: Vencimientos, vigilante del PC y briefing ampliado
- [x] Bloque «Casa y día» en el Morning Briefing: tiempo (Open-Meteo), horas de luz, plan del termo y sesión de Tradeando, sin peticiones extra (ADR-018).
- [x] Avisos de vencimientos desde `VENCIMIENTOS.md` del vault, con antelación y botón «✅ Hecho».
- [x] Vigilante del PC sin LLM: systemd, crons y copias de seguridad, discos y batería (`config/pc_watch.yaml`).
- [x] Manejador de errores del gateway de Telegram.

### Fase 16: Datos del reloj (Health Connect, ADR-019)
- [x] Receptor HTTPS en la red local, contrato v1 y tabla `health_records`.
- [x] Resúmenes en código para el Morning Briefing, la revisión del domingo y la de Hevy.
- [x] App Android «Alfred Salud» (lectura de Health Connect, envío a las 07:30 y a las 22:00).
- [x] Puesta en marcha en el móvil: IP fija, regla de ufw, permisos y primera carga de 30 días.
- [x] Pasos, calorías y pulso leídos solo de Zepp, sin sumar los del móvil (app 1.3).
- [x] Sincronización a la hora local exacta tras los cambios de hora y sin cierres por errores de Health Connect (app 1.4).
- [x] Datos del reloj para recomendaciones: sin cifras en el briefing y `health_summary` en la conversación.

### Fase 17: Briefing a medida y termo según el calendario
- [x] Briefing con las tareas del día en la agenda, solo correos importantes y sin precio de la luz ni horario del termo.
- [x] El termo no calienta para la ducha de la noche los días de vóley o gimnasio (ADR-020).

### Fase 18: Cuotas de la SM1
- [x] Aviso sin LLM cuando Winamax y 1xBet publican la cuota de ganador de los partidos de la jornada, con el calendario de la RFEVB y las cuotas de OddsPapi (ADR-021).
- [x] Pase del sábado: instantáneas de las cuotas al publicarse y apuestas calculadas por el bot del usuario con esas cuotas, enviadas sin LLM (ADR-032).

### Fase 19: Planificador de gimnasio
- [x] Argon por la API diseña la semana con el historial de Hevy, las notas del vault y el calendario; el código la valida y crea rutinas, eventos y nota (ADR-022).
- [x] Se lanza el viernes tras la revisión de Hevy, con `/rutinas` y con `gym_plan_week`, y se rehace con un botón.
- [x] La revisión del viernes compara lo planificado con lo hecho.
- [x] Catálogo de ejercicios completo y búsqueda de ejercicios en español en segundo-cerebro.

### Fase 20: Documentos al vault y gastos del mes
- [x] Receta «documento → vault»: un PDF o Word con `#resumen` deja el original en `99_Attachments/` y una nota con las pepitas de oro; otros destinos por hashtag en `config/document_routes.yaml` (ADR-031).
- [x] Gastos del mes en la Revisión Semanal del domingo, desde Folio y sin LLM (`ledger_spending`). Bajo demanda se responden con `ledger_spending` en la conversación.

- [x] Google Drive: listar y buscar (`drive_search`) y subir ficheros con confirmación (`drive_upload`) (ADR-034).
- [x] Archivar facturas y documentos en Drive con `#archivar`: nombre y carpeta automáticos y vencimiento opcional (ADR-035).
- [x] Vigilante de GitHub (CI fallido, CI recuperado y pull requests nuevos) y latido externo (ADR-036).
- [x] Extractos por Telegram con el veredicto de Folio, que es quien valida e inserta.

### Fase 21: Integraciones y eficiencia (diciembre de 2026)
- [x] Catálogo del LLM recortado (`LLM_HIDDEN_TOOLS`) y reconexión de MCP por HTTP con «🔌 Reconectar Folio» (ADR-042).
- [x] Bot stocks200WMA: `stocks200wma_status`, vigilante de señales nuevas y bloque en el informe de IBKR (ADR-037).
- [x] Vigilante del PC con memoria y timers, y reinicio de servicios de usuario desde `/status` (ADR-039).
- [x] `#archivar` ampliado: cambiar carpeta, vencimientos anuales e índice de lo archivado; GitHub con el paso que falló y pull requests parados.
- [x] Adjuntos de Gmail hacia `#archivar` desde el heartbeat (ADR-041).
- [x] Cierre de jornada de la SM1 los lunes (ADR-038).
- [x] Watchlist de Letterboxd en plataformas de streaming con TMDB (ADR-040).
- [x] Comandos sin LLM: `/patrimonio`, `/gastos`, `/vencimientos`, `/mercados` y `/salud`.

### Ideas pendientes
- [ ] Respuestas por nota de voz (TTS).
- [ ] Temas de foro de Telegram por dominio (Gym, Dinero, Notas) con sesiones separadas.
- [ ] Vigilantes por condición (p. ej. caída de un valor > 5 %).
- [ ] Procedimientos guardados ("recetas") reutilizables y definidos por el usuario. La primera, fija en código, es la de documentos (ADR-031).
