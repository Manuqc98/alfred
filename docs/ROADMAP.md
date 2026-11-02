# Plan de Implementación (Roadmap)

Este roadmap desglosa la construcción de Norberto en fases incrementales y verificables. Cada fase produce un entregable funcional y testeado antes de pasar a la siguiente.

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
- [x] Inicializar el proyecto con `uv init` en `~/alfred`.
- [x] Configurar variables de entorno mediante `pydantic-settings` (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USER_ID`, etc.).
- [x] Configurar `python-telegram-bot` en modo asíncrono con **Long Polling**.
- [x] Implementar middleware global de autorización Zero-Trust (rechazar en silencio cualquier ID no autorizado).
- [x] Implementar comandos base: `/start`, `/ping`, `/status`.
- [x] Implementar utilidades de formateo HTML seguro y fragmentación de mensajes largos (>4096 caracteres).
- [x] Pruebas unitarias con `pytest` y `pytest-asyncio`.
- **Criterio de éxito:** El bot responde a tus mensajes en Telegram, ignora silenciosamente a cualquier otro usuario y pasa todos los tests.

---

### Fase 2: Capa LLM Agnóstica, Memoria Amplia y Voz
- [x] Implementar el paquete `norberto/llm/`:
  - [x] Tipos neutros (`Message`, `ToolSpec`, `ToolCall`, `ToolResult`, `LLMResponse`).
  - [x] Interfaz abstracta `LLMProvider`.
  - [x] Adaptador `GeminiProvider` (`google-genai` Flash / Pro).
  - [x] Registry / Factory con selección por `.env` (`LLM_PROVIDER`, `LLM_MODEL`).
  - [x] Batería de tests de contrato comunes para proveedores.
- [x] Diseñar el System Prompt con la identidad de Norberto, directrices ejecutivas, zona horaria (`Europe/Madrid`) y fecha/hora dinámica.
- [x] Implementar memoria conversacional persistente en SQLite (`norberto.db`) con ventana activa de **50 a 100 mensajes**.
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
- [x] Implementar gestor de vida de Obsidian (`norberto/system/obsidian.py`):
  - [x] Detección de disponibilidad del puerto REST.
  - [x] Capacidad de levantar Obsidian en la sesión gráfica (`DISPLAY=:0 flatpak run md.obsidian.Obsidian &`).
- [x] Implementar el **Permission Gate**:
  - [x] Clasificación estricta (🟢 `auto`, 🟡 `confirm`, 🟠 `confirm_destructive`, 🔴 `deny`).
  - [x] Interceptación y renderizado de teclados inline en Telegram con los argumentos reales.
  - [x] Flujo de doble confirmación destacada para acciones destructivas (`obsidian_delete_file`, `hevy_delete_routine`).
- [x] Defensas contra Prompt Injection (encapsulación XML `<untrusted_external_content>`, validación canónica de rutas en Vault y tests de red-team).
- **Criterio de éxito:** Norberto consulta datos reales de tus herramientas y exige confirmación explícita con botón antes de escribir o borrar cualquier archivo o evento.


---

### Fase 3b: Métodos Aditivos en Segundo-Cerebro (Hevy)
- [x] Realizar copia de seguridad local con timestamp en `~/.gemini/config/backups/`.
- [x] Implementar en `hevy_db.py` y exponer en `segundo_cerebro_mcp.py` **exclusivamente métodos nuevos**:
  - `hevy_check_new_workouts()`: comprobación ligera de nuevos entrenos sin mutar base de datos ni Vault.
  - `hevy_sync_incremental(limit=15)`: sincroniza entrenos y gestiona el contador `pending_dashboards_count` en la tabla `sync_metadata` de `hevy_workouts.sqlite` (regenerando dashboards cada 10 entrenos).
  - `hevy_regenerate_dashboards()`: regeneración manual y puesta a cero del contador.
- [x] Actualizar la documentación técnica en [`~/SegundoCerebro/AGENTS.md`](AGENTS.md) (Sección 5).
- **Criterio de éxito:** Los métodos nuevos funcionan de forma aislada sin afectar las funciones originales que utiliza Antigravity.

---

### Fase 4: Motor de Proactividad y Resumen Financiero Semanal
- [ ] Configurar `APScheduler` con tolerancia a suspensión (`misfire_grace_time=3600`, `coalesce=True`).
- [ ] Implementar el *Morning Briefing* (08:00):
  - Recolección de Google Calendar y notas de `00_Inbox`.
  - Síntesis y envío push a Telegram.
- [ ] Implementar el vigilante post-entreno (18:00–22:00, cada 30 min):
  - Consulta silenciosa (`hevy_check_new_workouts`).
  - Envío de felicitación con récords (PRs) y botón de sincronización.
- [ ] Implementar el *Resumen Financiero Semanal* (Sábados 10:00):
  - Ingesta de la columna `cost_basis` en `finance.sqlite`.
  - Comparativa semanal contra el snapshot del sábado previo.
  - Desglose por posición contra precio medio de compra real.
- [ ] Implementar la *Evening Review* (21:30).
- **Criterio de éxito:** Norberto te envía automáticamente el resumen matutino y el resumen financiero semanal completo sin intervención manual.

---

### Fase 5: Empaquetado como Servicio Daemon (`systemd`) y Control de Ciclo de Vida
- [x] Crear el fichero unitario de servicio de usuario (`~/.config/systemd/user/norberto.service`).
- [x] Endurecimiento con `UMask=0077`, `NoNewPrivileges=yes` y `PrivateTmp=yes`.
- [x] Configurar inicio automático con sesión (`systemctl --user enable norberto`).
- [x] Configurar `SuccessExitStatus=1 130 143` para evitar reinicios cíclicos de systemd tras `/shutdown`.
- [x] Control remoto de ciclo de vida en Telegram: modo hibernación (`/sleep`), despertar (`/wake`), wake-on-message y apagado confirmado (`/shutdown`).
- [x] Scripts rápidos locales `bin/norberto-start`, `bin/norberto-stop`, `bin/norberto-status`.
- **Criterio de éxito:** Norberto opera de forma fiable como servicio de usuario de systemd y permite control remoto desde Telegram.

