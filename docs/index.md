# 📚 Índice de Documentación de Norberto (Context Catalog)

Este documento es el catálogo maestro de lectura progresiva (*Progressive Disclosure*) para agentes de IA y desarrolladores. Consulta la descripción de cada documento y abre únicamente aquel que corresponda a tu tarea.

---

## 🗂️ Catálogo de Documentación

| Documento | Descripción / Cuándo consultarlo |
|---|---|
| [`AGENTS.md`](AGENTS.md) | **Instrucciones para agentes de IA**: Stack técnico, comandos canónicos de verificación (`pytest`, `ruff`, `mypy`), reglas críticas e invariantes. |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | **Arquitectura del sistema**: Capas de la aplicación, orquestador, gateway Telegram, adaptador LLM agnóstico, cliente MCP y motor de memoria SQLite. |
| [`docs/SECURITY.md`](docs/SECURITY.md) | **Modelo de seguridad y privacidad**: Zero-Trust Whitelist, niveles de permiso (`auto`, `confirm`, `confirm_destructive`, `deny`), mitigación de inyección de prompts, frontera de confianza de Gemini y módulo de enmascaramiento (*data redaction*). |
| [`docs/OPERATIONS.md`](docs/OPERATIONS.md) | **Guía de operaciones**: Gestión del daemon con systemd (`norberto.service`), inspección de logs con `journalctl`, comandos de control (`/sleep`, `/wake`, `/shutdown`) y scripts auxiliares. |
| [`docs/DECISIONS.md`](docs/DECISIONS.md) | **Registro de Decisiones Arquitecturales (ADR)**: Justificación de Gemini 2.5 Flash, fijado de `av==14.2.0`, Faster-Whisper en CPU, parseo HTML nativo, fail-closed de permisos y transcripción dual con consulta proactiva del vault. |
| [`docs/LIMITATIONS.md`](docs/LIMITATIONS.md) | **"A lo que no se llega" & Gotchas**: Limitaciones conocidas, dependencias de entorno de escritorio (Flatpak Obsidian en `:0`), cuotas de APIs y restricciones de plataforma. |
| [`docs/INTEGRATIONS.md`](docs/INTEGRATIONS.md) | **Catálogo de integraciones MCP**: Las 54 herramientas activas sobre Obsidian, Hevy, Google Calendar, Libros y Finanzas personales. |
| [`docs/TELEGRAM_SPEC.md`](docs/TELEGRAM_SPEC.md) | **Especificación de Telegram**: Catálogo completo de comandos (`/start`, `/status`, `/sleep`, `/wake`, `/clear`, `/shutdown`), teclado inline de confirmación y tratamiento de audio/voz. |
| [`docs/ROADMAP.md`](docs/ROADMAP.md) | **Hoja de ruta del proyecto**: Fases completadas (Fase 1 a 3b y 5) y especificación técnica de la Fase 4 (Motor Proactivo y Cron Jobs). |
| [`docs/PROACTIVITY_ENGINE.md`](docs/PROACTIVITY_ENGINE.md) | **Diseño del motor proactivo (Fase 4)**: Planificador autónomo, triggers por eventos, monitorización de descanso y resúmenes diarios. |

---

## 🧭 Flujo Recomendado de Lectura

```mermaid
flowchart TD
    Start["Agente inicia tarea"] --> ReadAgents["1. Leer AGENTS.md (raíz)"]
    ReadAgents --> ReadIndex["2. Consultar docs/index.md"]
    ReadIndex --> RouteTask{"Tipo de tarea"}
    RouteTask -->|"Nueva herramienta o integración"| Integrations["docs/INTEGRATIONS.md + docs/SECURITY.md"]
    RouteTask -->|"Modificar bot o comandos"| Telegram["docs/TELEGRAM_SPEC.md + docs/ARCHITECTURE.md"]
    RouteTask -->|"Servicio, arranque o logs"| Ops["docs/OPERATIONS.md + docs/DECISIONS.md"]
    RouteTask -->|"Diseño de tareas autónomas"| Roadmap["docs/ROADMAP.md + docs/PROACTIVITY_ENGINE.md"]
```
