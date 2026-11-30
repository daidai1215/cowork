---
name: cowork
description: Lightweight adaptive cross-platform model bridge (GPT-6.2 Astra Fast high/xhigh on Codex, Claude Opus 5.5 read-only aesthetic review): 4D triage, closed-loop context slicing, calibrated subagent tiers, stuck-escalation, <=3 bounded batch. Triggers: cowork, gpt-write, gpt-review, Astra, Opus.
---
# cowork (Lite)
Root: `~/.gemini/config/skills/cowork` | Config: `registry/models.json`, `registry/preferences.md` | Policy: `AGENTS.md`

## Adaptive Dispatch Rules (Ceiling Quality + Minimum Latency)
- **4 维语义分诊 + 透明调度卡**：复杂任务开工前即时评估「能力短板 × 35s 异步重叠 ROI × 一次通过置信度 × 多模块可拆度」，输出 1 行 `[调度] ...`；优先遵循 `registry/preferences.md`（<=20 条）。
- **零降智 + 符号闭环喂料 + 全自动开关**：绝不靠降思考档位换速度（日常锁 `high` + Fast，硬核数学/2 轮卡壳升 `xhigh` + Fast）。调 Astra 前主控优先把**目标代码切片 + 关联接口/类型签名**打入 `--context-files "a.py:10-90,types.py:1-40"`（`10~25KB` 甜点区，1 轮直出 ~20-35s）；**图片、仓内只读翻阅、外网实时搜索均已内置全自动识别开启**（Prompt 或上下文出现本地图片路径自动挂原图；未传切片或含跨模块/全仓排查意图自动开只读查仓；含 URL/最新文档/RFC/CVE/榜单自动开联网搜索，无需手动记开关）。
- **大仓探路（已标定 `subagent_tiers`，`2026-11-20`）**：陌生大仓先派只读 `research` 子智能体——默认 **`flash`**（`= gemini-4-hydrogen-tiered-high`, ~8s, AA 51 / TB 57%）；深度调研用 **`inherit`**（Neon/Carbon）；禁用 `flash_lite`，常规不用 `pro`（`= gemini-4-hydrogen-tiered-xhigh`, 思考重）。
- **主控与 `/swarm` 协同**：精密编码/前端用普通 `Neon (High)`；长文/论文用普通 `Carbon (High)`；多模块并行开 `/swarm`（写代码 `Neon`、扫描/单测 `Hydrogen`、长文档 `Carbon`）。**仅主智能体可调用 Cowork**，Worker/子智能体禁止调用。
- **T=0 抢跑 & 卡壳 2 轮升级**：确定边界后立刻以 `WaitMsBeforeAsync=5000` 后台启动 Cowork，等待期间主控本地并行推进脚手架/接口/单测，把外部耗时隐藏在流水线里；本地同 Bug/数值问题连续 2 轮未收敛时，自动用闭环切片 + `<=20` 行报错唤 Astra (`xhigh`) 破局。禁止 AGY 内 CLI 套娃调 Gemini；默认 0 外部审核。
- **新模型发布一次性标定（日常 0 测速）**：仅发新模型时跑 1 次极短实测看底层模型与耗时（子智能体读 transcript `model`，外部 CLI 跑 1 次 `"OK"` ping）+ `web_search` 查公开榜单，更新 `registry/models.json`。

## Static Roster (`registry/models.json`)
| Model | ID / Alias | Channel | Defaults | Scope |
|---|---|---|---|---|
| **GPT-6.2 Astra** | `gpt-6.2-astra` (`best-rigor`, `best-math`, `best-image`) | `codex` | `high`/`xhigh`, `service_tier=fast` | 重后端/并发、数学算法、根因排查、原生生图、`office_plugins` |
| **Claude Opus 5.5** | `claude-opus-5-5` (`best-aesthetic`) | `agy` | `high`, **read-only** (`--sandbox`) | 重要前端终稿截图视觉把关（`--preset ui --images <shot.png>`，`<=500`w，单次） |
| **Gemini 4 Neon / Carbon / Hydrogen** | `gemini-4-neon`, `gemini-4-carbon`, `gemini-4-hydrogen` | `agy` | `high` | 仅 Codex 侧跨平台调用（1M 长上下文/长文/高速批处理） |

## CLI (`python3 ~/.gemini/config/skills/cowork/scripts/<s>.py` on macOS/Linux; `powershell ... "<root>\scripts\<s>.ps1"` on Windows)
- **Single Invoke**：`invoke-model.py [--preset code|math|review|ui|office|image] [--model <id|alias>] --prompt <text>|--prompt-file <path> [--context-files "a.py:10-80,b.py"] [--images "ui.png"] [--access read|write] [--effort high|xhigh] [--allow-read-tools] [--allow-web] [--no-fast|--service-tier default|fast] [--work-dir <dir>] [--out-file <path>] [--allow-codex-shell] [--full-codex-config] [--timeout-sec 600] [--dry-run]`（兼容 `-Preset`/`-Prompt` 写法）
- **Bounded Batch (`<=3` 硬上限)**：`invoke-batch.py --batch-file <tasks.json>|--tasks-json <json> [--max-parallel 3] [--dry-run]`
- **Smoke Check (`<5s`)**：`smoke.py`
