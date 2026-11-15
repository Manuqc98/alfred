# Alfred 🎩🤖

> **Asistente personal proactivo, ubicuo y autónomo (inspirado en Alfred Pennyworth, mayordomo de Batman) vía Telegram.**

Alfred es un agente personal diseñado para operar de forma continua como un servicio autónomo en segundo plano sobre tu PC local con Linux. A diferencia de un asistente reactivo de chat clásico, Alfred combina **mensajería instantánea (Telegram por Long Polling)**, **ejecución segura de herramientas (herramientas MCP y scripts locales)**, **memoria persistente de amplio contexto** y un **motor proactivo basado en eventos y cron** para anticiparse a necesidades, enviar briefings matutinos y revisiones semanales y gestionar la vida digital sin necesidad de intervención manual constante.

---

## 🎯 Visión y Objetivos

1. **Ubicuo y accesible:** Accesible desde el teléfono móvil mediante Telegram (texto, notas de voz transcritas en local, botones inline y comandos rápidos).
2. **Proactivo, no solo reactivo:** Morning briefing con el tiempo y las horas baratas de luz, revisión semanal e informe de rentabilidad de Interactive Brokers cada viernes; extractos financieros que guardas enviándolos con `#extracto`; recordatorios y tareas recurrentes que le pides hablando ("recuérdame mañana a las 9…", "cada viernes revisa…"); un heartbeat que solo te escribe si hay algo accionable; avisos con antelación de vencimientos (seguros, impuestos, renovaciones); un vigilante del PC que avisa si falla un servicio, una copia de seguridad o el disco; el sueño y la recuperación del reloj en el briefing y en las revisiones semanales; y cada viernes, un repaso de tus entrenos de Hevy que deja libres las rutinas de la semana para planificar la siguiente; y los fines de semana de liga, un aviso en cuanto Winamax y 1xBet publican las cuotas de la SM1 de voleibol.
3. **Memoria y captura sin fricción:** Recuerda tus preferencias y hechos en `USER.md`/`MEMORY.md` dentro de tu vault (editables), busca en conversaciones pasadas, guarda ideas al instante con `+texto`, resume y archiva enlaces, y entiende fotos y documentos.
4. **Integrado con tu ecosistema actual:** Se conecta a los servidores MCP ya existentes en tu entorno (`segundo-cerebro`, `mcp-obsidian`, `markitdown`), unificando 54 herramientas sin reinventar integraciones:
   - 🏋️‍♂️ **Entrenamientos (Hevy)**: Consultas SQL analíticas, sincronización incremental y control de regeneración de dashboards.
   - 📅 **Calendario (Google Calendar)**: Agenda diaria y creación supervisada de eventos.
   - 🧠 **Segundo Cerebro (Vault de Obsidian)**: Acceso dual (directo a disco mediante `vault_*` y vía API REST con `mcp-obsidian`, con capacidad de auto-levantar Obsidian si está cerrado).
   - 📈 **Finanzas e inversiones (Plataformas de inversión, OpenBanking / PSD2)**: Seguimiento patrimonial consolidado, comparativas periódicas y métricas de cartera.
   - 📚 **Lectura y cine**: Seguimiento de biblioteca personal, listas de deseos y valoraciones culturales.
5. **Seguro y privado:** Autenticación estricta (whitelist por Telegram User ID), ejecuciones locales, **Permission Gate** (sobrescribir notas pide confirmación, borrar pide doble confirmación, las capturas append-only se limitan al inbox), anonimización de datos sensibles (*data redaction*) antes de invocar la API de Gemini y defensas contra *Prompt Injection*.

---

## 🏗️ Arquitectura General

```mermaid
flowchart TD
    subgraph Canales ["📱 Interfaz de Usuario"]
        TG["Telegram (Móvil / Desktop)"]
    end

    subgraph AlfredCore ["🧠 Núcleo de Alfred (Daemon Linux)"]
        Handler["Telegram Gateway & Auth Guard (Long Polling)"]
        LLMDriver["Capa LLM Agnóstica (LLMProvider: Gemini / Claude)"]
        Memory["Memoria (SQLite + FTS5, USER.md / MEMORY.md en el vault)"]
        VoiceEngine["Whisper Voice Transcriber (Faster-Whisper)"]
        ObsidianManager["Gestor de Vida de Obsidian (Auto-start X11)"]
        PermGate["Permission Gate (Auto / Confirm / Destructive / Deny)"]
        ProactivityDaemon["Motor Proactivo (APScheduler: tareas, recordatorios, heartbeat)"]
        LocalTools["Herramientas internas (schedule_*, memory_*, vault_append)"]
    end

    subgraph MCPBridge ["🔌 Capa de Integraciones (54 Herramientas MCP)"]
        ObsidianMCP["mcp-obsidian (15 herramientas REST)"]
        SegundoCerebroMCP["segundo-cerebro MCP (38 herramientas: Vault, Hevy, GCal, Finanzas)"]
        MarkitdownMCP["markitdown MCP (1 herramienta)"]
    end

    TG <-->|"Mensajes / Audio / Callbacks"| Handler
    Handler -->|"Audio OGA"| VoiceEngine
    VoiceEngine -->|"Texto"| LLMDriver
    Handler -->|"Texto / Comandos"| LLMDriver
    
    ProactivityDaemon -->|"Eventos disparados / Cron"| LLMDriver
    LLMDriver -->|"Notificaciones Push / Petición de Confirmación"| Handler
    
    LLMDriver <--> Memory
    LLMDriver -->|"Petición de Tool Call"| PermGate
    PermGate -->|"Autorizado"| LocalTools
    PermGate -->|"Requiere confirmación"| Handler
    PermGate -->|"Autorizado"| MCPBridge
    
    ObsidianManager -.->|"Levantar si está inactivo"| ObsidianMCP
```

---

## 📚 Índice de Documentación

Toda la especificación técnica y de diseño se encuentra detallada en la carpeta [`docs/`](docs/):

0. [**Catálogo Director de Contexto (`docs/index.md`)**](docs/index.md): Índice maestro para lectura progresiva de agentes y desarrolladores.
1. [**Instrucciones para Agentes (`AGENTS.md`)**](AGENTS.md): Reglas canónicas de ejecución, tests, linter y stack técnico.
2. [**Arquitectura del Sistema (`docs/ARCHITECTURE.md`)**](docs/ARCHITECTURE.md): Diseño técnico de capas, arquitectura LLM agnóstica, Permission Gate y ciclo de vida.
3. [**Política y Arquitectura de Seguridad (`docs/SECURITY.md`)**](docs/SECURITY.md): Clasificación de herramientas (🟢/🟡/🟠/🔴), anonimización de datos (*data redaction*), fail-closed y endurecimiento.
4. [**Guía de Operaciones (`docs/OPERATIONS.md`)**](docs/OPERATIONS.md): Gestión del daemon con systemd (`alfred.service`), logs con `journalctl`, comandos `/sleep`, `/wake`, `/shutdown` y scripts.
5. [**Registro de Decisiones (`docs/DECISIONS.md`)**](docs/DECISIONS.md): ADRs (Gemini y su facturación, av==14.2.0, Whisper CPU fallback, parseo HTML nativo).
6. [**Limitaciones y Gotchas (`docs/LIMITATIONS.md`)**](docs/LIMITATIONS.md): Restricciones conocidas, dependencias de entorno gráfico y supuestos del sistema.
7. [**Especificación de Telegram (`docs/TELEGRAM_SPEC.md`)**](docs/TELEGRAM_SPEC.md): Comandos, gestión de notas de voz, botones de aprobación interactivos y seguridad Zero-Trust.
8. [**Integraciones y Conectores MCP (`docs/INTEGRATIONS.md`)**](docs/INTEGRATIONS.md): Detalle técnico de los servidores MCP (`segundo-cerebro`, `mcp-obsidian`), comandos de inicio reales y catálogo completo de herramientas.
9. [**Motor Proactivo (`docs/PROACTIVITY_ENGINE.md`)**](docs/PROACTIVITY_ENGINE.md): Lógica de eventos autónomos, Morning Briefing, heartbeat, revisión de Hevy, informe de IBKR de los viernes, vencimientos y vigilantes sin LLM.
10. [**Plan de Implementación (`docs/ROADMAP.md`)**](docs/ROADMAP.md): Fases de desarrollo paso a paso, estado actual y próximas fases.

---

## 🛠️ Stack Tecnológico

- **Lenguaje:** Python 3.12+ gestionado con `uv`.
- **Framework de Telegram:** `python-telegram-bot` en modo asíncrono (`asyncio`) mediante **Long Polling** (sin puertos abiertos ni dependencias de IP pública).
- **Capa de Razonamiento / LLM:** Arquitectura agnóstica (`LLMProvider`) con adaptador oficial para Google Gemini (`gemini-3.5-flash-lite` por defecto en el nivel de pago, modelo de respaldo y modelo ligero opcional configurables), con filtro previo de anonimización de identificadores bancarios.
- **Audio / Transcripción:** `faster-whisper` local con inferencia híbrida CUDA/CPU e `int8` para procesamiento privado e instantáneo de notas de voz.
- **Protocolo de Herramientas:** Model Context Protocol (MCP) Client oficial en Python consumiendo servidores locales por `stdio`.
- **Base de Datos / Persistencia:** SQLite local (`alfred.db`): historial conversacional con índice FTS5, tareas programadas y estado persistente (tono, avisos recientes). Memoria a largo plazo en Markdown dentro del vault.
- **Servicio:** `systemd --user` daemon con `WantedBy=default.target` y aislamiento endurecido (`UMask=0077`, `NoNewPrivileges=yes`, `PrivateTmp=yes`).
