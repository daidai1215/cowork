# Routing Preferences (Max 20 Rules, Human-Editable)

> Append 1 concise line whenever you correct a model-routing decision. Keep `<=20` active rules.

- GPT 唯一模型统一为 `gpt-6.3-astra`（默认 `high`, Fast）；涉及复杂数学推导、控制律/优化求解或稳定性证明时，优先 T=0 后台异步调用 `gpt-6.3-astra` (`-Preset math`, `high`, Fast，必要时显式 `--effort xhigh`)。
- 涉及 `.pptx`/`.docx`/`.xlsx` 制作修复或原生生图时，直接走 `gpt-6.3-astra` (`-Preset office` / `-Preset image`)，不手写原始 OOXML。
- 内部调试工具/简单管理页面免调 Opus 审 UI；对外展示/汇报/高颜值页面在本地出终稿截图后单次异步调用 Opus (`-Preset ui`，强制只读)。
- 当前主控为 `Neon` 但接到长篇论文/学术润色/深度综述任务时，先用 1 句提醒建议切普通 `Gemini 4 Carbon (High)`。
- 同一 Bug、单测或数值发散问题本地连续修 2 轮仍未收敛时，自动用行号切片 (`path:start-end`) + `<=20` 行报错日志唤 `gpt-6.3-astra` (`high`) 定位根因。
- 日常小改动（`<100` 行常规代码/简单问答/编译报错）全部本地秒解，不触发外部 CLI。
- 调用 Codex 前或长会话推进中，主智能体自主调用 `scripts/quota-check.py` 查看 5h/7d 额度并结合任务复杂度评估是否够用；若判定不够或余量偏紧，无需询问用户，直接自主执行 `--auto-switch` / `--switch-to` 提前切号（切号前自动检测并等待正在运行的 `codex exec` 任务结束，绝不中途打断；满血号优先均衡最高 7d 余量；全局余量紧缺时保持 `high` 不降智并自动退回 `default` tier 保续航）。
