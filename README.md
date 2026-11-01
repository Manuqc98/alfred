# Norberto 🎩🤖

> **Asistente personal proactivo, ubicuo y autónomo (estilo JARVIS) vía Telegram.**

Norberto es un agente personal diseñado para operar de forma continua como un servicio autónomo en segundo plano sobre tu PC local con Linux. A diferencia de un asistente reactivo de chat clásico, Norberto combina **mensajería instantánea (Telegram por Long Polling)**, **ejecución segura de herramientas (51 herramientas MCP y scripts locales)**, **memoria persistente de amplio contexto (50-100 turnos)** y un **motor proactivo basado en eventos y cron** para anticiparse a necesidades, enviar briefings matutinos, resúmenes financieros semanales y gestionar la vida digital sin necesidad de intervención manual constante.

---

## 🎯 Visión y Objetivos

1. **Ubicuo y accesible:** Accesible desde el teléfono móvil mediante Telegram (texto, notas de voz transcritas en local, botones inline y comandos rápidos).
2. **Proactivo, no solo reactivo:** No espera únicamente a que le preguntes. Te despierta con tu resumen diario de agenda y notas, te felicita tras un récord en el gimnasio, y envía resúmenes patrimoniales semanales al cierre de mercados los sábados por la mañana.
3. **Integrado con tu ecosistema actual:** Se conecta a los servidores MCP ya existentes en tu entorno (`segundo-cerebro`, `mcp-obsidian`, `markitdown`), unificando más de 50 herramientas sin reinventar integraciones:
   - 🏋️‍♂️ **Entrenamientos (Hevy)**: Consultas SQL analíticas, sincronización incremental y control de regeneración de dashboards.
   - 📅 **Calendario (Google Calendar)**: Agenda diaria y creación supervisada de eventos.
   - 🧠 **Segundo Cerebro (Vault de Obsidian)**: Acceso dual (directo a disco mediante `vault_*` y vía API REST con `mcp-obsidian`, con capacidad de auto-levantar Obsidian si está cerrado).
   - 📈 **Finanzas e inversiones (brokers, IBKR, OpenBanking)**: Seguimiento patrimonial, comparativas semanales y variaciones frente al precio medio de compra.
   - 📚 **Lectura y cine (Goodreads, Amazon Wishlist, Letterboxd)**.
4. **Seguro y privado:** Autenticación estricta (whitelist por Telegram User ID), ejecuciones locales, **Permission Gate** que exige confirmación para cualquier escritura o borrado, y defensas nativas contra *Prompt Injection*.

---

## 🏗️ Arquitectura General

```mermaid
flowchart TD
    subgraph Canales ["📱 Interfaz de Usuario"]
        TG["Telegram (Móvil / Desktop)"]
    end

    subgraph NorbertoCore ["🧠 Núcleo de Norberto (Daemon Linux)"]
        Handler["Telegram Gateway & Auth Guard (Long Polling)"]
        LLMDriver["Capa LLM Agnóstica (LLMProvider: Gemini / Claude)"]
        Memory["Memoria Persistente (SQLite 50-100 turnos)"]
        VoiceEngine["Whisper Voice Transcriber (Faster-Whisper)"]
        ObsidianManager["Gestor de Vida de Obsidian (Auto-start X11)"]
        PermGate["Permission Gate (Auto / Confirm / Destructive)"]
        ProactivityDaemon["Motor Proactivo (APScheduler Cron & Event Watcher)"]
    end

    subgraph MCPBridge ["🔌 Capa de Integraciones (51 Herramientas MCP)"]
        ObsidianMCP["mcp-obsidian (15 herramientas REST)"]
        SegundoCerebroMCP["segundo-cerebro MCP (35 herramientas: Vault, Hevy, GCal, Finanzas)"]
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
    PermGate -->|"Requiere confirmación"| Handler
    PermGate -->|"Autorizado"| MCPBridge
    
    ObsidianManager -.->|"Levantar si está inactivo"| ObsidianMCP
```

---

## 📚 Índice de Documentación

Toda la especificación técnica y de diseño se encuentra detallada en la carpeta [`docs/`](docs):

1. [**Arquitectura del Sistema (`docs/ARCHITECTURE.md`)**](docs/ARCHITECTURE.md): Diseño técnico de capas, arquitectura LLM agnóstica, Permission Gate y ciclo de vida de procesos.
2. [**Política y Arquitectura de Seguridad (`docs/SECURITY.md`)**](docs/SECURITY.md): Clasificación de herramientas (🟢/🟡/🟠/🔴), mitigación de Prompt Injection, confinamiento de rutas y auditoría.
3. [**Especificación de Telegram (`docs/TELEGRAM_SPEC.md`)**](docs/TELEGRAM_SPEC.md): Comandos, gestión de notas de voz, botones de aprobación interactivos y seguridad Zero-Trust.
4. [**Integraciones y Conectores MCP (`docs/INTEGRATIONS.md`)**](docs/INTEGRATIONS.md): Detalle técnico de los servidores MCP (`segundo-cerebro`, `mcp-obsidian`), comandos de inicio reales y catálogo completo de herramientas.
5. [**Motor Proactivo (`docs/PROACTIVITY_ENGINE.md`)**](docs/PROACTIVITY_ENGINE.md): Lógica de eventos autónomos, Morning Briefing, vigilante post-entreno inteligente y Resumen Financiero Semanal.
6. [**Plan de Implementación (`docs/ROADMAP.md`)**](docs/ROADMAP.md): Fases de desarrollo paso a paso, desde la Fase 0 hasta el empaquetado como servicio daemon de usuario.

---

## 🛠️ Stack Tecnológico

- **Lenguaje:** Python 3.12+ gestionado con `uv`.
- **Framework de Telegram:** `python-telegram-bot` en modo asíncrono (`asyncio`) mediante **Long Polling** (sin puertos abiertos ni dependencias de IP pública).
- **Capa de Razonamiento / LLM:** Arquitectura agnóstica (`LLMProvider`) con driver inicial para Google Gemini (`google-genai` Flash / Pro).
- **Audio / Transcripción:** `faster-whisper` local en GPU/CPU para procesamiento privado e instantáneo de notas de voz.
- **Protocolo de Herramientas:** Model Context Protocol (MCP) Client oficial en Python consumiendo servidores locales por `stdio`.
- **Base de Datos / Persistencia:** SQLite local (`norberto.db`) para auditoría de acciones, estado del motor proactivo y memoria conversacional de 50–100 mensajes.
- **Servicio:** `systemd --user` daemon con `loginctl enable-linger` para ejecución ininterrumpida en Linux.
