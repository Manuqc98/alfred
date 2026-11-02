# Arquitectura de Norberto

Este documento describe la arquitectura modular y desacoplada del sistema Norberto, diseñado para operar de forma continua y desatendida como un servicio daemon en tu PC local con Linux.

---

## 1. Principios de Diseño

1. **Desacoplamiento Canales-Lógica:** El bot de Telegram es exclusivamente una interfaz de transporte e interacción (I/O). El núcleo del agente no depende de Telegram; interactúa mediante interfaces abstractas.
2. **Capa LLM Agnóstica del Proveedor:** El núcleo del agente, la memoria y el gestor de herramientas operan sobre tipos de datos neutros (`Message`, `ToolSpec`, `ToolCall`, `LLMResponse`). Los modelos de lenguaje se conectan mediante adaptadores (`LLMProvider`). Cambiar de Gemini a Claude o incorporar LiteLLM no modifica la lógica del agente.
3. **MCP-First y Control Dual de Obsidian:** Norberto no implementa APIs directas de Hevy, Google Calendar o plataformas financieras; actúa como un cliente MCP estándar por `stdio`. Para Obsidian soporta acceso dual: acceso directo a disco (`vault_*`) y API REST avanzada (`mcp-obsidian`), con capacidad de auto-arrancar Obsidian si está cerrado.
4. **Permission Gate Estricto:** Toda llamada a herramientas es auditada. Las lecturas son libres, pero cualquier mutación o sincronización (🟡) o borrado (🟠) es interceptada por código antes de ejecutarse y requiere autorización interactiva vía Telegram.
5. **Seguridad Zero-Trust:** Solo interactúa con el ID único configurado en `TELEGRAM_ALLOWED_USER_ID`. Los mensajes de cualquier otro remitente se descartan silenciosamente en el gateway.
6. **Long Polling Nativo:** Se utiliza Long Polling bidireccional contra los servidores de Telegram, eliminando la necesidad de abrir puertos entrantes, configurar dominios o certificados SSL en el router doméstico.

---

## 2. Diagrama de Capas

```mermaid
graph TD
    subgraph Layer1 ["1. Capa de I/O y Transporte (Telegram Long Polling)"]
        TGIn[Telegram Listener: Texto / Audio / Callbacks]
        TGOut[Telegram Dispatcher: Mensajes / Markdowns / Teclados]
    end

    subgraph Layer2 ["2. Seguridad y Middleware"]
        AuthFilter[Filtro de Autorización: Telegram ID Whitelist]
        RateLimiter[Control de Flujo & Anti-Spam]
        VoiceTranscriber[Procesador de Voz: Faster-Whisper Local]
    end

    subgraph Layer3 ["3. Orquestador del Agente y Capa LLM Agnóstica"]
        AgentLoop[Bucle ReAct / Tool-Use sobre Tipos Neutros]
        LLMFactory[LLM Factory & Registry]
        LLMAdapter[Adaptador de Proveedor: GeminiProvider]
        MemoryManager[Gestor de Memoria: Historial 50-100 turnos en SQLite]
    end

    subgraph Layer4 ["4. Seguridad de Ejecución (Permission Gate)"]
        PermGate{Permission Gate: config/permissions.yaml}
        ApprovalQueue[Cola de Acciones Pendientes en SQLite]
        DestructiveGuard[Guardia de Borrado: Doble Confirmación]
    end

    subgraph Layer5 ["5. Motor Autónomo y Proactivo (Background)"]
        Scheduler[Planificador Cron: APScheduler]
        EventBus[Bus de Eventos Internos]
        BriefingWorker[Worker: Morning Briefing 08:00]
        HevyWatcher[Watcher: Detección Silenciosa de Entrenos]
        FinanceWorker[Worker: Resumen Semanal Sábados 10:00]
    end

    subgraph Layer6 ["6. Capa de Integración MCP y Sistema"]
        MCPClient[Cliente MCP Local stdio]
        ObsidianManager[Gestor de Ciclo de Vida de Obsidian: X11/Flatpak]
        ToolSegundoCerebro[segundo-cerebro MCP: Vault, Hevy, GCal, Finanzas]
        ToolObsidianREST[mcp-obsidian MCP: REST API]
        ToolMarkitdown[markitdown MCP]
    end

    TGIn --> AuthFilter
    AuthFilter --> RateLimiter
    RateLimiter -->|Audio| VoiceTranscriber
    VoiceTranscriber --> AgentLoop
    RateLimiter -->|Texto / Comandos| AgentLoop

    AgentLoop <--> MemoryManager
    AgentLoop <--> LLMFactory
    LLMFactory <--> LLMAdapter

    AgentLoop -->|Solicita ejecutar Tool| PermGate
    PermGate -->|🟢 Lectura auto| MCPClient
    PermGate -->|🟡 Escritura confirm| ApprovalQueue
    PermGate -->|🟠 Borrado destructivo| DestructiveGuard
    ApprovalQueue --> TGOut
    DestructiveGuard --> TGOut
    TGIn -->|Callback de aprobación| ApprovalQueue
    ApprovalQueue -->|Aprobado por usuario| MCPClient

    Scheduler --> EventBus
    EventBus --> BriefingWorker
    EventBus --> HevyWatcher
    EventBus --> FinanceWorker
    BriefingWorker --> AgentLoop
    HevyWatcher --> AgentLoop
    FinanceWorker --> AgentLoop

    MCPClient --> ToolSegundoCerebro
    MCPClient --> ToolObsidianREST
    MCPClient --> ToolMarkitdown
    ObsidianManager -.->|Verificar salud / Levantar| ToolObsidianREST

    AgentLoop --> TGOut
```

---

## 3. Componentes Clave

### 3.1. Telegram Gateway (`src/norberto/gateway/`)
- Implementado con `python-telegram-bot` en modo asíncrono con **Long Polling**.
- Responsabilidades:
  - **Recepción segura:** Valida el `update.effective_user.id` contra `TELEGRAM_ALLOWED_USER_ID`. Si no coincide, aborta inmediatamente sin respuesta.
  - **Gestión de voz:** Descarga el fichero OGG de la nota de voz y lo canaliza a `faster-whisper`.
  - **Formateo y fragmentación:** Trocea respuestas que superen los 4096 caracteres respetando saltos de párrafo y escapando caracteres especiales de HTML/Markdown.
  - **Callbacks de confirmación:** Procesa los toques en botones inline para aprobar o rechazar ejecuciones interceptadas por el Permission Gate.

### 3.2. Capa LLM Agnóstica (`src/norberto/llm/`)
Para garantizar que Norberto no quede acoplado a un único proveedor ni SDK:
- **Tipos Neutros:**
  - `Message`: Rol (`user`, `assistant`, `system`, `tool`), contenido textual, llamadas a herramientas asociadas y metadatos opacos del proveedor (`provider_meta`).
  - `ToolSpec`: Definición neutra de nombre, descripción y parámetros en formato JSON Schema estándar.
  - `ToolCall` y `ToolResult`: Representación desacoplada de la invocación y retorno de herramientas.
  - `LLMResponse`: Respuesta normalizada que incluye texto generado, llamadas a herramientas solicitadas y métricas de uso de tokens.
- **Interfaz `LLMProvider`:**
  - `generate(messages: list[Message], tools: list[ToolSpec], options: GenerateOptions) -> LLMResponse`
- **Adaptadores:**
  - `GeminiProvider`: Implementa la conexión mediante el SDK oficial `google-genai`, traduciendo los tipos neutros al formato nativo de Gemini y limpiando los esquemas JSON de herramientas a la sintaxis soportada.
  - Futuros adaptadores (`AnthropicProvider`, `LiteLLMProvider`) implementarán la misma interfaz sin alterar el bucle del agente.
- **Configuración:** Selección en tiempo de arranque mediante `LLM_PROVIDER` (ej. `gemini`) y `LLM_MODEL` (ej. `gemini-2.5-flash` o `gemini-2.5-pro`).

### 3.3. Gestor de Memoria Persistente (`src/norberto/memory/`)
- Base de datos local SQLite (`norberto.db`).
- **Historial conversacional:**
  - Almacena el historial íntegro estructurado en los tipos neutros de Norberto.
  - Al generar un nuevo turno, recupera una **ventana activa configurable de 50 a 100 mensajes** (o presupuesto equivalente a ~64.000 tokens), garantizando contexto amplio y continuidad conversacional.
- **Comando `/clear`:** Permite archivar la sesión activa y comenzar una conversación limpia sin borrar el histórico de auditoría.

### 3.4. Permission Gate y Seguridad (`src/norberto/security/`)
- Intercepta toda llamada a herramientas devuelta por el LLM antes de enviarla al cliente MCP.
- Consulta las reglas definidas en `config/permissions.yaml`:
  - 🟢 **auto**: Se ejecuta al instante.
  - 🟡 **confirm**: Genera un ID efímero de acción en SQLite, detiene la ejecución del agente y despacha un mensaje con teclado inline a Telegram mostrando los parámetros reales. Al pulsar `[Aprobar]`, la acción se ejecuta y el agente reanuda su respuesta.
  - 🟠 **confirm_destructive**: Flujo de confirmación reforzado en dos toques con alerta visual de borrado (`obsidian_delete_file`, `hevy_delete_routine`).
  - 🔴 **deny**: La herramienta jamás es registrada en los esquemas enviados al modelo.

### 3.5. Gestor de Ciclo de Vida de Obsidian (`src/norberto/system/obsidian.py`)
- Monitorea periódicamente la disponibilidad del plugin Local REST API en `http://127.0.0.1:27124`.
- Si Obsidian no está en ejecución:
  - Las herramientas `vault_*` (acceso directo a disco) permanecen siempre operativas.
  - Norberto puede arrancar Obsidian en la sesión gráfica del usuario (`DISPLAY=:0 flatpak run md.obsidian.Obsidian &`), esperar a la apertura del socket y habilitar dinámicamente las herramientas de `mcp-obsidian`.

### 3.6. Motor Proactivo (`src/norberto/proactivity/`)
- Bucle autónomo mediante `APScheduler` (`AsyncIOScheduler`) acoplado al loop de `asyncio`.
- Tareas programadas principales:
  - **08:00 (Diario):** *Morning Briefing* (Google Calendar, pendientes de Obsidian).
  - **18:00–22:00 (Cada 30 min):** *Vigilante de Hevy* (comprobación ligera no invasiva vía `hevy_check_new_workouts`; solo alerta si hay entreno completado).
  - **Sábados 10:00:** *Resumen Financiero Semanal* (evolución semanal consolidada de posiciones y rentabilidad acumulada contra el precio medio de compra).
  - **21:30 (Diario):** *Evening Review*.
- **Restricción de seguridad:** Las tareas autónomas solo tienen acceso a herramientas de nivel 🟢. Cualquier propuesta de modificación requiere confirmación del usuario.

### 3.7. Capa de Integración MCP (`src/norberto/mcp/`)
- Conexión cliente mediante el SDK oficial de Python `mcp` vía subprocesos `stdio`.
- Servidores integrados:
  - `segundo-cerebro`: 35 herramientas que cubren Vault, Hevy, Google Calendar, Finanzas y Cultura.
  - `mcp-obsidian`: 15 herramientas de manipulación de notas vía REST API.
  - `markitdown`: 1 herramienta de conversión de documentos.

---

## 4. Despliegue y Ciclo de Vida (`systemd`)

Norberto opera como un servicio de usuario en Linux:
- **Unidad de servicio:** `~/.config/systemd/user/norberto.service`.
- **Persistencia sin sesión activa:** Se habilita la persistencia del gestor de usuario mediante:
  ```bash
  loginctl enable-linger $USER
  ```
  Esto permite que el servicio arranque con el sistema operativo y continúe ejecutándose en segundo plano aunque no haya una sesión gráfica iniciada.
- **Reinicio ante fallos:** `Restart=on-failure`, `RestartSec=5s`.
- **Logs unificados:** Consulta centralizada mediante `journalctl --user -u norberto -f`.
