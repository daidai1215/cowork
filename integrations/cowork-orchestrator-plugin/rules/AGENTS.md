# Cowork Lite Rules

> 硬约束摘要（完整命令与模型表见 `~/.gemini/config/skills/cowork/SKILL.md` 与 `registry/models.json`，个人偏好见 `registry/preferences.md`）。

1. **角色边界与探路**
   - 仅主智能体（Coordinator）可调用 Cowork；Worker 与子智能体禁止调用。
   - Antigravity 内禁止通过 CLI 调用 `agy` 通道的 Gemini 模型（禁止同平台套娃）。
   - 陌生大仓先派只读 `research` 子智能体摸底：默认 `flash`，深度调研用 `inherit`，禁用 `flash_lite`，常规不用 `pro`。
   - 复杂任务首行输出 1 行透明调度卡 `[调度] ...`；精密编码用 `Neon (High)`，长文/论文提醒切 `Carbon (High)`，多模块并行用 `/swarm`。

2. **高质量 × 低延迟调用纪律**
   - **唯一 GPT 模型**：`gpt-6.3-astra`（Codex，默认 `high` + `fast`，绝不降到 `low`/`medium`；硬核难题可显式 `xhigh`/`max`/`ultra`/`persistent`）。
   - **视觉把关**：仅对外重要前端终稿截 1 次图调 `claude-opus-5-5`（`--preset ui --images <png>`，强制只读 `--sandbox`）。
   - **闭环切片 + T=0 抢跑**：调 GPT 前优先传闭环行号切片（`--context-files "a.py:start-end"`，10~25KB 甜点区），`WaitMsBeforeAsync=5000` 后台启动，主控本地并行推进脚手架与单测；同 Bug 连续 2 轮未收敛时自动切片 + `<=20` 行报错唤 GPT 破局。
   - **受控并发**：`invoke-batch.py` 硬上限 `<=3`，仅限低频独立重任务。

3. **自主配额与安全切号**
   - 主智能体可随时调 `scripts/quota-check.py` 自主评估 5h/7d 额度并决定切号，无需请示；`invoke-model.py` 已内置当前号快路径预检（2 次 CLI），不足时自动跨进程加锁等待在跑 `codex exec` 结束，按 7d 余量均衡择优并严格校验绑定；全局余量偏紧时保持 `high` 不降智并自动退回 `default` tier 保续航。
   - 本地编译/单测/语法报错 100% 本地秒解；默认 0 外部审核；仅改脚本后跑 `scripts/smoke.py`（`<5s`）。
