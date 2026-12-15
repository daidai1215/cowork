# cowork (Lite)

Lightweight, stateless adaptive cross-platform CLI bridge between **Antigravity (`agy`)** and **Codex CLI (`codex`)** across **macOS / Linux (`python3`)** and **Windows (`powershell`)**, designed to pair cleanly with standalone **Gemini 4 Neon**, **Gemini 4 Carbon**, and **`/swarm`**.

## Highlights
- **3-Layer Adaptive Dispatch**: Zero-overhead 4D semantic triage with transparent 1-line routing card, closed-loop context slicing (`10~25KB` sweet spot), calibrated native `research` subagent recon (`flash` = `gemini-4-hydrogen-tiered-high`, `inherit` = flagship Neon/Carbon), automatic 2-round stuck escalation to GPT-6.3 Astra (`high`), and human-editable `registry/preferences.md`.
- **Ceiling Quality + Fast Execution (Zero Downgrade)**: Keeps flagship reasoning tiers (`high`/`xhigh` + Codex official `service_tier="fast"`) while stripping non-reasoning bloat — direct macOS Mach-O `CodexCLI` binary discovery, desktop noise-feature slimming (`browser_use`/`computer_use`/`multi_agent`/`shell_snapshot`/`notify`), AGY `stream-json` stdin transport (zero temp prompt files, `--sandbox` read-only guard), and zero-filler output contracts.
- **Zero-Config Auto-Detection**: Automatically attaches local images mentioned in prompts/context (`-i` on Codex, `view_file` on AGY), auto-enables read-only repo inspection when called without slices or on cross-repo queries, and auto-enables live web search when URLs/RFCs/CVEs/latest docs are requested.
- **Host-Only & No Same-Platform CLI Hop**: Only the primary coordinator invokes Cowork (workers/subagents never call it). Inside Antigravity, never invoke Gemini via CLI — reserve Cowork for **GPT-6.3 Astra** (sole GPT model, `high`) and **Claude Opus 5.5** (forced read-only final UI screenshot review).
- **Zero Overhead**: No `state.json`, no file locks, no slot leases, no telemetry, `<1s` offline smoke check (`scripts/smoke.py` / `scripts/smoke.ps1`).

## Structure
- `SKILL.md` — adaptive dispatch guide, calibrated roster, presets, and CLI cheat sheet
- `registry/models.json` — single source of truth for models, aliases, presets, and calibrated `subagent_tiers`
- `registry/preferences.md` — human-editable routing preferences (`<=20` rules)
- `scripts/invoke-model.py` & `scripts/invoke-model.ps1` — stateless one-shot runner (`approval_policy="never"`, 3-state tool controls, segmented timings, fast-path Cockpit quota check)
- `scripts/invoke-batch.py` & `scripts/invoke-batch.ps1` — bounded parallel batch wrapper (`<=3` cap, batch-level quota check & process-group cleanup)
- `scripts/quota-check.py` — Codex 5h/7d quota inspector & safe drain-before-switch helper (official Cockpit CLI)
- `scripts/mcp_server.py` — zero-dependency stdio MCP server (dynamic schema from `models.json`, read/write split with truthful `ToolAnnotations`, process-tree timeout cleanup)
- `scripts/smoke.py` & `scripts/smoke.ps1` — `<5s` offline AST + config + preset + slice + auto-detect + quota/ranking + batch cap check
- `scripts/lib/common.py` & `scripts/lib/common.ps1` — shared helpers (proxy discovery, binary discovery, cross-process switch lock, fast-path Cockpit quota & 7d-balanced ranking)
- `integrations/cowork-orchestrator-plugin/` — global Antigravity `AGENTS.md` rule bundle

## Quick Usage

### macOS / Linux (`python3`, zero external dependencies)
```bash
# Offline smoke check (<1s)
python3 ~/.gemini/config/skills/cowork/scripts/smoke.py

# One-shot GPT-6.3 Astra Fast (high) with line-range context slice
python3 ~/.gemini/config/skills/cowork/scripts/invoke-model.py --preset code --context-files "src/ctrl.py:120-260" --prompt "Verify concurrency edge cases."

# UI screenshot aesthetic review via Claude Opus 5.5 (read-only sandbox)
python3 ~/.gemini/config/skills/cowork/scripts/invoke-model.py --preset ui --images "ui-final.png" --prompt "Audit visual hierarchy and spacing."

# Bounded parallel batch (<=3 tasks)
python3 ~/.gemini/config/skills/cowork/scripts/invoke-batch.py --batch-file tasks.json
```

### Windows (`powershell`)
```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$HOME\.gemini\config\skills\cowork\scripts\smoke.ps1"
powershell -NoProfile -ExecutionPolicy Bypass -File "$HOME\.gemini\config\skills\cowork\scripts\invoke-model.ps1" -Preset code -ContextFiles "src\ctrl.py:120-260" -Prompt "Verify concurrency edge cases."
powershell -NoProfile -ExecutionPolicy Bypass -File "$HOME\.gemini\config\skills\cowork\scripts\invoke-batch.ps1" -BatchFile tasks.json
```
