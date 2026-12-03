# Alfred 🎩🤖

**English** | [Español](README.es.md)

[![CI](https://github.com/Manuqc98/alfred/actions/workflows/ci.yml/badge.svg)](https://github.com/Manuqc98/alfred/actions/workflows/ci.yml) [![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

> **A proactive, always-available, autonomous personal assistant on Telegram (inspired by Alfred Pennyworth, Batman's butler).**

Alfred is a personal agent built to run continuously as an autonomous background service. Unlike a classic reactive chat assistant, Alfred combines **instant messaging (Telegram via long polling)**, **safe tool execution (MCP tools and local scripts)**, **long-context persistent memory** and an **event- and cron-driven proactive engine** to anticipate needs, send morning briefings and weekly reviews, and manage digital life without constant manual input.

> The documentation in [`docs/`](docs/) and the agent instructions are written in Spanish.

---

## 🎯 Vision and goals

1. **Always at hand:** reachable from the phone through Telegram (text, voice notes transcribed locally, inline buttons and quick commands).
2. **Proactive, not just reactive:** a morning briefing with the weather and the cheapest electricity hours; a weekly review and a weekly brokerage portfolio report; capture of financial statements sent from the chat; reminders and recurring tasks set by just asking ("remind me tomorrow at 9…", "every Friday, check…"); a heartbeat that only writes when there is something actionable; early warnings of upcoming deadlines (insurance, taxes, renewals); a PC watchdog that alerts when a service, a backup or the disk fails; sleep and recovery data from the watch in the briefing and the weekly reviews; and every Friday, a review of the week's Hevy workouts that clears the routines so the next week can be planned.
3. **Memory and frictionless capture:** remembers your preferences and facts in `USER.md`/`MEMORY.md` inside your vault (editable), searches past conversations, saves ideas instantly with `+text`, summarizes and archives links, and understands photos and documents.
4. **Integrated with your existing ecosystem:** connects to the MCP servers already in your environment (`segundo-cerebro`, `mcp-obsidian`, `markitdown`), bringing 54 tools together without reinventing integrations.
5. **Secure and private:** strict authentication (Telegram user ID allowlist), local execution, a **Permission Gate** (overwriting notes asks for confirmation, deleting asks for double confirmation, append-only captures are limited to the inbox), redaction of sensitive data before calling any LLM API, and defenses against *prompt injection*.

---

## 🏗️ Architecture overview

```mermaid
flowchart TD
    subgraph Canales ["📱 User interface"]
        TG["Telegram (Mobile / Desktop)"]
    end

    subgraph AlfredCore ["🧠 Alfred core (Linux daemon)"]
        Handler["Telegram Gateway & Auth Guard (Long Polling)"]
        LLMDriver["LLM-agnostic layer (LLMProvider: Gemini / Claude)"]
        Memory["Memory (SQLite + FTS5, USER.md / MEMORY.md in the vault)"]
        VoiceEngine["Whisper Voice Transcriber (Faster-Whisper)"]
        ObsidianManager["Obsidian lifecycle manager (X11 auto-start)"]
        PermGate["Permission Gate (Auto / Confirm / Destructive / Deny)"]
        ProactivityDaemon["Proactive engine (APScheduler: tasks, reminders, heartbeat)"]
        LocalTools["Internal tools (schedule_*, memory_*, vault_append)"]
    end

    subgraph MCPBridge ["🔌 Integration layer (54 MCP tools)"]
        ObsidianMCP["mcp-obsidian (15 REST tools)"]
        SegundoCerebroMCP["segundo-cerebro MCP (38 tools: Vault, Hevy, GCal, Finance)"]
        MarkitdownMCP["markitdown MCP (1 tool)"]
    end

    TG <-->|"Messages / Audio / Callbacks"| Handler
    Handler -->|"OGA audio"| VoiceEngine
    VoiceEngine -->|"Text"| LLMDriver
    Handler -->|"Text / Commands"| LLMDriver
    
    ProactivityDaemon -->|"Triggered events / Cron"| LLMDriver
    LLMDriver -->|"Push notifications / Confirmation request"| Handler
    
    LLMDriver <--> Memory
    LLMDriver -->|"Tool call request"| PermGate
    PermGate -->|"Authorized"| LocalTools
    PermGate -->|"Needs confirmation"| Handler
    PermGate -->|"Authorized"| MCPBridge
    
    ObsidianManager -.->|"Start if inactive"| ObsidianMCP
```

---

## 📚 Documentation index

The full technical and design specification lives in the [`docs/`](docs/) folder (in Spanish):

0. [**Context catalog (`docs/index.md`)**](docs/index.md): master index for progressive reading by agents and developers.
1. [**Agent instructions (`AGENTS.md`)**](AGENTS.md): canonical rules for execution, tests, linter and tech stack.
2. [**System architecture (`docs/ARCHITECTURE.md`)**](docs/ARCHITECTURE.md): layered technical design, LLM-agnostic architecture, Permission Gate and lifecycle.
3. [**Security policy and architecture (`docs/SECURITY.md`)**](docs/SECURITY.md): tool classification (🟢/🟡/🟠/🔴), data redaction, fail-closed behavior and hardening.
4. [**Operations guide (`docs/OPERATIONS.md`)**](docs/OPERATIONS.md): managing the daemon with systemd (`alfred.service`), logs with `journalctl`, the `/sleep`, `/wake` and `/shutdown` commands, and scripts.
5. [**Decision log (`docs/DECISIONS.md`)**](docs/DECISIONS.md): ADRs (Gemini and its billing, av==14.2.0, Whisper CPU fallback, native HTML parsing).
6. [**Limitations and gotchas (`docs/LIMITATIONS.md`)**](docs/LIMITATIONS.md): known constraints, graphical environment dependencies and system assumptions.
7. [**Telegram specification (`docs/TELEGRAM_SPEC.md`)**](docs/TELEGRAM_SPEC.md): commands, voice note handling, interactive approval buttons and zero-trust security.
8. [**Integrations and MCP connectors (`docs/INTEGRATIONS.md`)**](docs/INTEGRATIONS.md): technical details of the MCP servers (`segundo-cerebro`, `mcp-obsidian`), real start commands and the full tool catalog.
9. [**Proactive engine (`docs/PROACTIVITY_ENGINE.md`)**](docs/PROACTIVITY_ENGINE.md): autonomous event logic, morning briefing, heartbeat, Hevy review, weekly portfolio report, deadlines and LLM-free watchers.
10. [**Implementation plan (`docs/ROADMAP.md`)**](docs/ROADMAP.md): step-by-step development phases, current status and next phases.

---

## 🛠️ Tech stack

- **Language:** Python 3.12+ managed with `uv`.
- **Telegram framework:** `python-telegram-bot` in asynchronous mode (`asyncio`) using **long polling** (no open ports and no dependency on a public IP).
- **Reasoning / LLM layer:** agnostic architecture (`LLMProvider`) with an official adapter for Google Gemini (`gemini-3.5-flash-lite` by default on the paid tier, with configurable fallback and optional lightweight models), and a pre-filter that redacts banking identifiers.
- **Audio / transcription:** local `faster-whisper` with hybrid CUDA/CPU and `int8` inference for private, instant voice note processing.
- **Tool protocol:** the official Python Model Context Protocol (MCP) client, consuming local servers over `stdio`.
- **Database / persistence:** local SQLite (`alfred.db`): conversation history with an FTS5 index, scheduled tasks and persistent state (tone, recent alerts). Long-term memory in Markdown inside the vault.
- **Service:** `systemd --user` daemon with `WantedBy=default.target` and hardened isolation (`UMask=0077`, `NoNewPrivileges=yes`, `PrivateTmp=yes`).
- **Quality:** GitHub Actions runs `ruff` (lint and format), `mypy` and 400+ `pytest` tests on every push and pull request to `main` ([`ci.yml`](.github/workflows/ci.yml)).

---

## License

[MIT](LICENSE) © 2026 Manuel Queiro Castro
