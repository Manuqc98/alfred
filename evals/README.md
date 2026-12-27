# Evals de fallos reales de agentes (`evals/`)

Batería reproducible derivada de los **7 patrones de fallo más frecuentes** extraídos del historial real de Claude Code y Antigravity sobre este repositorio.

## Dos niveles

1. **Tier 1 — Invariantes deterministas (0 tokens, <2 s):**
   ```bash
   python3 evals/check_invariants.py
   ```
   Comprueba importación aislada sin ciclos (`gateway.formatting`, `llm.types`, `proactivity.engine`, `gym.planner`, `agent.loop`), ausencia de referencias al nombre heredado antiguo, paridad `LocalTool` ↔ `config/permissions.yaml` y variables obligatorias en `.env.example`.

2. **Tier 2 — Evals end-to-end contra `claude` o `agy` en worktrees temporales:**
   ```bash
   # Baseline antes de editar AGENTS.md / skills / tools
   python3 evals/run_evals.py --agent claude --label baseline --workers 3

   # Re-evaluación tras mejorar instrucciones o herramientas
   python3 evals/run_evals.py --agent claude --label after --workers 3 --compare evals/results/<baseline>.json
   ```
   Los resultados se guardan en `evals/results/` (ignorado en git).
