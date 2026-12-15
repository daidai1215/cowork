---
name: cowork
description: Lightweight adaptive cross-platform model bridge (GPT-6.3 Astra Fast high on Codex, Claude Opus 5.5 read-only aesthetic review): single-source models.json, closed-loop slicing, safe drain-before-switch Cockpit quota management, <=3 bounded batch, and stdio MCP server. Triggers: cowork, gpt-write, gpt-review, Astra, Opus.
---
# cowork (Lite)
Root: `~/.gemini/config/skills/cowork` | Single Source of Truth: `registry/models.json` | Preferences: `registry/preferences.md` | Hard Rules: `integrations/cowork-orchestrator-plugin/rules/AGENTS.md`

## Dispatch & Execution Guide
- **主控优先 + 闭环切片**：常规小改动与构建/单测报错本地秒解；大块硬核后端/并发/数学/根因排查将目标切片 + 关键类型签名打入 `--context-files "a.py:10-90,types.py:1-40"`（10~25KB 甜点区，单轮直出），后台 `WaitMsBeforeAsync=5000` 抢跑，本地并行写外围与单测。
- **三态工具控制（免误触发）**：默认按 Prompt 意图自动挂图/查仓/联网；可通过 `--read-tools-mode off|auto|on` 与 `--web-mode off|auto|on` 精确控制（有完整切片时优先 `--read-tools-mode off` 保证 1 轮极速直出）。
- **安全查额与切号**：Codex 调用前自动走当前号快路径预检（2 次 CLI）；不足时先跨进程加锁并等待在跑 `codex exec` 结束，按 7d 水位/重置时间均衡切号并严格校验绑定；全员余量偏紧时保持 `high` 不降智并退回 `default` tier。批次调用在父进程统一预检切号，子任务禁用抢切。
- **新模型一次性标定**：仅在发新模型时跑 1 次 `"OK"` ping 确认真实 slug/耗时 + `web_search` 查公开榜单，更新 `registry/models.json`（所有脚本与 MCP Schema 自动同步，只需改一处）。

## Active Roster (defined in `registry/models.json`)
| Model | ID / Alias | Channel | Defaults | Scope |
|---|---|---|---|---|
| **GPT-6.3 Astra（唯一 GPT）** | `gpt-6.3-astra` (`best-rigor`, `best-math`, `best-image`) | `codex` | `high`, `service_tier=fast` | 重后端/并发、数学算法、根因排查、原生生图、`office_plugins` |
| **Claude Opus 5.5** | `claude-opus-5-5` (`best-aesthetic`) | `agy` | `high`, **read-only** (`--sandbox`) | 重要前端终稿截图视觉把关（`--preset ui --images <shot.png>`，`<=500`w） |
| **Gemini 4 Neon / Carbon / Hydrogen** | `gemini-4-neon`, `gemini-4-carbon`, `gemini-4-hydrogen` | `agy` | `high` | 仅 Codex 侧跨平台调用（Antigravity 内禁调） |

## CLI (`python3 ~/.gemini/config/skills/cowork/scripts/<s>.py` | Windows: `<s>.ps1`)
- **Single Invoke**：`invoke-model.py [--preset code|math|review|ui|office|image] [--model <id|alias>] --prompt <text>|--prompt-file <path> [--context-files "a.py:10-80,b.py"] [--images "ui.png"] [--access read|write] [--effort high|xhigh|max|ultra|persistent] [--read-tools-mode off|auto|on] [--web-mode off|auto|on] [--no-fast|--service-tier default|fast] [--min-quota-pct 15] [--wait-running-sec 180] [--no-pre-switch] [--work-dir <dir>] [--out-file <path>] [--allow-codex-shell] [--full-codex-config] [--timeout-sec 600] [--dry-run]`
- **Quota Check & Pre-Switch**：`quota-check.py [--preset code|math|review|office|image] [--effort high|xhigh] [--context-kb 15] [--tasks 1] [--min-hourly 15] [--refresh] [--auto-switch] [--switch-to <id|email>] [--wait-running-sec 180] [--json]`
- **Bounded Batch (`<=3`)**：`invoke-batch.py --batch-file <tasks.json>|--tasks-json <json> [--max-parallel 3] [--min-quota-pct 25] [--wait-running-sec 180] [--no-pre-switch] [--dry-run]`
- **Stdio MCP Server**：`mcp_server.py`（动态读取 `models.json`，读写工具分离且带如实 `ToolAnnotations`，超时按进程组清理）
- **Smoke Check (`<5s`)**：`smoke.py`
