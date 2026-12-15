# Routing Preferences (Max 20 Rules, Human-Editable)

> Append 1 concise line whenever you correct a model-routing decision. Keep `<=20` active rules.

- GPT 唯一模型为 `gpt-6.3-astra`（默认 `high` + `fast`，必要时显式 `--effort xhigh`）；复杂数学推导、优化/稳定性证明或 `.pptx`/`.docx`/`.xlsx`/原生生图优先 T=0 后台异步调用它。
- 内部调试工具/简单管理页面免调 Opus 审 UI；对外展示/汇报/高颜值页面在本地出终稿截图后单次调用 Opus（`-Preset ui`，强制只读）。
- 当前主控为 `Neon` 但接到长篇论文/学术润色/深度综述任务时，先用 1 句提醒建议切普通 `Gemini 4 Carbon (High)`。
- 同一 Bug、单测或数值发散问题本地连续修 2 轮仍未收敛时，自动用行号切片（`path:start-end`）+ `<=20` 行报错日志唤 `gpt-6.3-astra` 定位根因。
- 日常小改动（`<100` 行常规代码/简单问答/编译报错）全部本地秒解，不触发外部 CLI。
- 主智能体自主评估 5h/7d 额度并决定提前切号（无需请示，切号前等待在跑 `codex exec` 结束，满血号按 7d 余量均衡选取，全员偏紧时保持 `high` 不降智并退回 `default` tier）。
