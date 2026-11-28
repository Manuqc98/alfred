# 📚 Índice de Documentación de Alfred (Context Catalog)

Este documento es el catálogo maestro de lectura progresiva (*Progressive Disclosure*) para agentes de IA y desarrolladores. Consulta la descripción de cada documento y abre únicamente aquel que corresponda a tu tarea.

---

## 🗂️ Catálogo de Documentación

| Documento | Descripción / Cuándo consultarlo |
|---|---|
| [`AGENTS.md`](../AGENTS.md) | **Instrucciones para agentes de IA**: Stack técnico, comandos canónicos de verificación (`pytest`, `ruff`, `mypy`), reglas críticas e invariantes. |
| [`docs/ARCHITECTURE.md`](ARCHITECTURE.md) | **Arquitectura del sistema**: Gateway Telegram, orquestador y tareas de fondo, capa LLM, herramientas internas y MCP, memoria (SQLite + vault) y motor proactivo. |
| [`docs/SECURITY.md`](SECURITY.md) | **Modelo de seguridad y privacidad**: Zero-Trust Whitelist, niveles de permiso (`auto`, `confirm`, `confirm_destructive`, `deny`), mitigación de inyección de prompts, frontera de confianza de Gemini y módulo de enmascaramiento (*data redaction*). |
| [`docs/OPERATIONS.md`](OPERATIONS.md) | **Guía de operaciones**: Gestión del daemon con systemd (`alfred.service`), inspección de logs con `journalctl`, comandos de control (`/sleep`, `/wake`, `/shutdown`) y scripts auxiliares. |
| [`docs/DECISIONS.md`](DECISIONS.md) | **Registro de Decisiones Arquitecturales (ADR)**: Gemini, `av==14.2.0`, Faster-Whisper, HTML nativo, fail-closed, transcripción dual, modelo de permisos (ADR-009), tareas programadas (ADR-010), memoria en el vault (ADR-011), borrados sin confirmación (ADR-012), Gemini de pago con Flash-Lite (ADR-013), ahorro de tokens (ADR-014), `/pensar` con Antigravity (ADR-015), finanzas sin LLM con extractos (ADR-016), revisión semanal de Hevy (ADR-017), vigilantes locales sin LLM y briefing ampliado (ADR-018), datos del reloj con app propia y receptor HTTPS (ADR-019), duchas del termo tras entreno (ADR-020), cuotas SM1 (ADR-021), planificador de gimnasio con Argon (ADR-022), determinismo Fases A/B/C (ADR-023..025), reinicio systemd salvo `/shutdown` (ADR-026) y contrato común de vigilantes con lecturas JSON seguras (ADR-027). |
| [`docs/LIMITATIONS.md`](LIMITATIONS.md) | **"A lo que no se llega" & Gotchas**: Limitaciones conocidas, dependencias de entorno de escritorio (Flatpak Obsidian en `:0`), cuotas de APIs y restricciones de plataforma. |
| [`docs/INTEGRATIONS.md`](INTEGRATIONS.md) | **Catálogo de herramientas**: MCP (Obsidian, Hevy, Google Calendar/Tasks, libros, finanzas, web) y herramientas internas de Alfred, con su nivel de permiso. También Open-Meteo y el contrato v1 de la app «Alfred Salud». |
| [`docs/TELEGRAM_SPEC.md`](TELEGRAM_SPEC.md) | **Especificación de Telegram**: Comandos (`/briefing`, `/reminders`, `/nota`, `/leer`, `/tone`, `/status`, `/clear`…), captura `+texto`, enlaces, fotos, documentos, voz y teclados de confirmación. |
| [`docs/ROADMAP.md`](ROADMAP.md) | **Hoja de ruta del proyecto**: Fases 0–9 completadas e ideas pendientes. |
| [`docs/PROACTIVITY_ENGINE.md`](PROACTIVITY_ENGINE.md) | **Motor proactivo**: Tareas de sistema, recordatorios por chat, heartbeat silencioso, revisión semanal de Hevy, informe de IBKR, bloque «Casa y día» del briefing, vencimientos, vigilantes sin LLM, datos del reloj y ejecución en segundo plano. |
| [`docs/LLM.md`](LLM.md) | **Política multi-modelo del equipo de agentes**: niveles (`sencilla`/`media`/`complicada`), asignación por rol (`orchestrator`, `architect`, `implementer`, `qa`, `security-reviewer`) y diversidad de proveedor en revisión. |
| [`docs/glosario.md`](glosario.md) | **Glosario canónico del kit de agentes**: estados, circuitos, puerta de riesgo, replanteo, plan de reversión y escalera de simplicidad. |
| [`docs/patrones/diseno.md`](patrones/diseno.md) | **Catálogo de patrones de diseño** y guías anti-sobreingeniería para el equipo de agentes (`docs/patrones/`, `docs/plantillas/`, `docs/mcp/`). |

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
