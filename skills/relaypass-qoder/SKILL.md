---
name: relaypass-qoder
description: Qoder three-model (DeepSeek-Flash, GLM-5.4, Qwen4-Max) six-route companion extension built on neutral relaypass >= 2.4.1. Enforces explicit reasoning effort (fail-loud; default high, GLM-5.4 locked at high, DeepSeek-Flash max with 1200s hard timeout / Qwen4-Max xhigh on --hard), verified 400K context window for DeepSeek-Flash & Qwen4-Max, 6 concurrent slots, per-model max_turns turn brake, smart --worktree-mode + default-branch protection, tool-level read-only isolation + cwd-only prompt guards, content gates (--block-secrets/--max-files-changed/--max-diff-lines), anti-self-review + double-fallback conflict circuit breaker, blocking-only fix feedback, warm session re-review with incremental fix diffs, transient network warm-resume retry, one-turn trailer clarification, compact RelayReport handoff, trial telemetry, full ~/.qoder orphan transcript/log/tmp pruning, sandboxed pure-CLI `ops {read, outline, verify}` toolkit, and a `reply <run_id>` resume command. Use when dispatching coding, audit, research, frontend, or scientific tasks to local Qoder Chinese models.
---

# relaypass-Qoder — 本地 Qoder 三剑客六路由调度 Skill

`relaypass-qoder`（`v0.7.7`）是建立在严格中立 `relaypass >= 2.4.1`（PyPI：`pip install relaypass`，在线文档：https://yoimiya66.github.io/relaypass/ ）之上的独立开源伴生扩展（仓库：https://github.com/YOIMIYA66/relaypass-qoder ，内置配置 `relaypass_qoder/profiles/qoder-cn-flagships.toml`），绝不污染开源 `relaypass` 主仓。自动继承 `relaypass` 的 `.git/config` + `info/exclude` + `assume-unchanged` 哈希门禁、内容门禁（`--block-secrets` / `--max-files-changed` / `--max-diff-lines`）、Snapshot v2（`<= 3` 次 git 调用）、Probe 二进制指纹缓存（`--no-cache` 可绕过）、懒加载适配器注册表（含 `relaypass.adapters` 插件入口）、ignored `--deny` 检出、Windows Job Object 验证进程树清理与 `-P` + `NoDefaultCurrentDirectoryInExePath=1` 防遮蔽启动器；并写入完整通过 `relaypass schema job` 校验的 `job.json`（含 `rounds` / `last_verify` / `last_review` / 去重 `credits_summary`）及实时阶段日志 `events.jsonl`（`relaypass-qoder run --stream-events` 同步向 stderr 输出纯 NDJSON 阶段进度流），可直接用 `relaypass apply`（安全回合 / `--check-overlaps` 重叠预检）/ `relaypass report`（Markdown / 离线单页 HTML5 / SARIF 2.1.0 审计报告）/ `relaypass eval export`（脱敏故障样本 JSONL/JSON 导出）/ `relaypass validate`（静态校验 `.relaypass.toml` / `flow.toml` 与 DAG 环路检查）/ `relaypass stats`（本地耗时/门禁/花费统计，`json|markdown|csv`）/ `relaypass schema`（`.relaypass.toml` / `flow.toml` / `job.json` 纯标准库 Draft 2020-12 JSON Schema）/ `relaypass flows`（检查点查看清理 + `flows graph` + `flows run <file.toml>` 声明式 DAG + profile 复用）/ `relaypass bench`（零积分基准压测）/ `relaypass init`（初始化配置与 MCP 生成器）/ `relaypass watch`（实时终端槽位监控 + `watch --job <run_id>` 阶段追踪）/ `relaypass completions`（Bash/Zsh/PowerShell 动态补全）/ `relaypass mcp`（含 `--tool-profile {full,hub-review}`、`relaypass_flow_run` + `resources/*` + `prompts/*` + 细粒度阶段进度流）/ `relaypass revert` / `relaypass accept` / `relaypass doctor --fix --state-dir ~/.config/relaypass-qoder/state` 协同收口与体检自愈。基于 `relaypass >= 2.4.1`，原生复用上游 `resolve_worktree_decision`、安全键 `.git/config` 指纹（对并发 worktree 的良性 `[branch "<other>"]` 写入免疫）、`file_lock` 进程创建时间校验、`RELAYPASS_MAX_CONCURRENT`、共享 `extract_blocking_findings` / `capture_text_files` / `build_incremental_fix_diff` 原语、`QoderAdapter` 部分超时遥测与 `max_turns` 流式刹车，以及 `relaypass stats` 的 `start` / `reply` 返工遥测。`--deny` 是写入与机械门禁屏障，并非工作区内读取屏障；工作区外读取依赖 `qodercli` 的 `dont_ask` 权限策略。

## 1. 无歧义六路由匹配决策树（派单顺序）

```text
是否需要修改仓库文件？
├─ 否（纯只读 · 工具层禁用 Edit/Write/Bash/MCP + git 零改动门禁）
│   ├─ 安全审计 / 重大改动双模型深度 Code Review ───────────────► security_and_review
│   └─ 仓库调研 / 读规范 / 方案前置评估（含科研代码调研）─────────► explore_and_spec
│
└─ 是（需要写代码 / 写文档）
    ├─ 涉及实验有效性核心（评测指标、Gold 标签、防泄漏、实验协议）──► scientific_core
    ├─ 涉及前端 UI / 可视化 / 3D / 常规数据脚本 / 独立轻量模块 ────► frontend_and_scripts
    ├─ 涉及非 UI 类量化性能优化 / 复杂多文件后端新子系统 / 多语文档 ─► perf_and_greenfield
    └─ 其余所有现有仓库改动、修 Bug、修漏洞与重构（默认兜底）──────► backend_and_debug
```

## 2. 三剑客与冻结路由矩阵（`v0.7.7`）

仅允许 **`DeepSeek-Flash`**（`0.1x`）、**`GLM-5.4`**（`0.8x`）、**`Qwen4-Max`**（`0.4x`）；已下架高耗时/高倍率模型（`Kimi-K3.1-Pro`、`MiniMax-M4`）及未实测/老代/黑盒档位（`Step-5`、`MiMo-V2.6-Pro`、`DeepSeek-V4-Pro`、`Auto`/`Ultimate` 等），极端难题与双重回退直接交回主控处理。

| 路由 (`--task-type`) | 权限 | Executor | Exec Fallback | Reviewer（纯只读） | Review Fallback | 跳过复核 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `security_and_review` | `read_only` | `GLM-5.4` | `DeepSeek-Flash` | `Qwen4-Max` | `GLM-5.4` | **禁止** |
| `explore_and_spec` | `read_only` | `Qwen4-Max` | `DeepSeek-Flash` | *无（直交总控）* | — | — |
| `scientific_core` | `edit` | `GLM-5.4` | `DeepSeek-Flash` | `Qwen4-Max` | `GLM-5.4` | **禁止** |
| `frontend_and_scripts` | `edit` | `DeepSeek-Flash` | `Qwen4-Max` | `Qwen4-Max` *(自审自动切 `GLM-5.4`)* | `GLM-5.4` | 需显式 `--skip-review` |
| `perf_and_greenfield` | `edit` | `GLM-5.4` | `DeepSeek-Flash` | `Qwen4-Max` | `DeepSeek-Flash` | 仅极简文档 |
| `backend_and_debug` *(默认)* | `edit` | `DeepSeek-Flash` | `GLM-5.4` | `Qwen4-Max` | `GLM-5.4` | 仅单行微调 |

**实测档位约束（Fail-Loud · 默认全 `high`，`GLM-5.4` 锁死 `high`）**：
- 默认全部显式传 `high`；`GLM-5.4` 锁死 `["high"]`（防 Loop Transformer 开 `max` 触发马拉松长考）；`DeepSeek-Flash` 开放 `["high", "max"]`（加 `--hard` 升 `max`，`medium`/`xhigh` 在本机 `qodercli 1.1.110` 实测静默降为 `null` 已机械禁止）；`Qwen4-Max` 开放 `["high", "xhigh"]`（加 `--reviewer-hard` / `--hard` 升 `xhigh`，`max` 实测静默降为 `null` 已机械禁止）。
- 任何不支持的档位或 transcript 核验不一致都会直接报错中止（`unsupported_effort` / `effort_downgraded`），严禁静默降级。
- **实战切片、并发槽与超时最佳实践（`v0.7.0` 基于本机百单遥测与 `qodercli 1.1.110` 实测调优）**：
  - **并发槽默认 `max_concurrent = 6`**（支持 `RELAYPASS_QODER_MAX_CONCURRENT` 环境变量覆盖；单仓库多路并发仍建议 ≤ 2–3 路且 `--allow` 严格互斥，多仓库跨项目可安全吃到 6 槽）。
  - **`DeepSeek-Flash` 选档铁律**：日常 90% 任务**默认稳用 `high`**（默认 `900s` 超时 + `max_turns = 95`，足以覆盖多文件改动与测试套件）；仅在碰到复杂状态机或难缠根因 Bug 时再显式加 `--hard` 升 `max`（自动放宽至 `1200s`；超大跨模块任务仍优先 `perf_and_greenfield` 走 `GLM-5.4` `1200s` + `max_turns = 95` 预算闸门防暴走）。
  - 默认超时、轮数与上下文窗口闸门：**`GLM-5.4` `1200s` / `max_turns=95` / 默认 `200K`**、**`DeepSeek-Flash` `900s`（`--hard` 自动 `1200s`） / `max_turns=95` / `context_window=400000`**、**`Qwen4-Max` `480s` / `max_turns=45` / `context_window=400000`**（可用 `--max-turns N`、`--context-window N` 单次覆盖，传 `--context-window 0` 关闭默认覆盖；本机 `qodercli 1.1.110` 实测 `DeepSeek-Flash`/`Qwen4-Max` 传 `400000` 零额外倍率惩罚，可避免重任务 `200K` 触顶触发 `auto-compact` 断 KV Cache）；写任务单批严控 **≤ 10 个文件**。
  - 如需单独调整复核超时请使用 **`--reviewer-timeout`**（避免 `--timeout` 误把主力 Executor 的默认超时截短）。
  - 遇到 0-turn / 0-credit 上游瞬断（如 `HTTP 502` on `models.list`）会自动退避 `3s` 冷重试一次；遇到中途瞬时网络中断（如 `connect EACCES` 且 `resumable=true`）优先同模型同会话 `--resume` 热重试 1 次，避免浪费 fallback；Stage 1 超时或触达 `max_turns` 切 Fallback 时会持久化失败轮次并自动附带已有改动文件清单与 `git diff --stat` 交棒。
  - 遥测 `trial_metrics.jsonl` 加锁写入，同时记录 `primary_pass_ok`（零回退零返工）、`total_credits`、`permission_denials_count`、`unaccounted_timeout_rounds`、分阶段耗时、`inferred_verdict` 与 `version`。
  - 允许跳过复核的非核心路由同时支持 `--skip-review` 与 `--no-review`（仅在路由 `allow_skip_review=true` 时生效；`scientific_core` / `security_and_review` 仍机械禁止跳过）。

**并发与 `--verify-cmd` 避坑硬规则（实测沉淀）**：
- **Worktree 与 `git push` 时序最佳实践**：多路并发（建议 **≤ 2–3 路**且 `--allow` 文件严格互斥）前，先一次性 `git worktree add` 建好全部独立 worktree，再并发启动任务，所有任务结束后再统一推送（`relaypass >= 1.7.0` 已升级为共享 `.git/config` 安全键白名单哈希，不再因并发写无关 `[branch "<other>"]` 段误报门禁，但仍避免在任务运行中修改当前分支/安全键配置）。
- **`--verify-cmd` 预检铁律**：派单前务必确认命令里每个测试文件路径真实存在（防 `pytest` exit 4 诱发返工新建白名单外文件触发 `GATE_FAILED`）；局部白名单任务中若运行 `mypy`，务必附带 `--follow-imports=silent`（避免追踪到白名单外的已有基线错误导致诚实 `BLOCKED`/`NEED_INPUT`）。

## 3. v0.7.0 返工与非交付效率包（Rework & Non-Delivery Efficiency Pack）

- **仅阻塞项返工**：复核发现按严重度过滤，`P0/P1/P2/BLOCKER/HIGH/MEDIUM` 构成阻塞清单；`P3` 咨询项绝不写入 fix feedback，fix prompt 明确 `Fix ONLY the blocking P0/P1/P2 defects above; do NOT spend turns refactoring or addressing non-blocking P3 advisory suggestions.`。完整 `findings` 仍保留在 `RelayReport` / `job.json`，仅“返工输入”收窄。
- **暖会话复检（Warm Re-Review）**：同一 reviewer 模型/档位在 fix 后自动恢复上一轮复核会话（`resume`），只发送“阻塞项清单 + fix 摘要 + 增量 fix diff + 复验结果 + 反门柱移动规则”，不再整仓冷启动重审；`review_started` 事件透出 `resuming=true/false`。暖恢复失败（`qoder_session_mismatch` / `qoder_session_invalid` / 可恢复错误）自动同模型冷启动重试一次，不消耗 reviewer fallback。
- **反门柱移动**：暖复检只允许因“未解决的既有阻塞项”或“本次 fix 引入的新 P0/P1 回归”判 `CHANGES_REQUESTED`；Round 1 漏掉的既有 P2 必须降级为 P3 并给 `PASS` 交总控分诊。
- **Stage 1 验证命令前置注入**：编辑路由的 executor prompt 新增 `## Local Verification Commands (Run Before Finishing)`，并要求先做 1-2 回合只读预检再编辑；fix prompt 重新声明 allow/deny/audit/forbid_commit/verify 全部作用域。
- **越界门禁明细**：`GATE_FAILED` 的 `error.gate_details` 新增 `in_scope_files` / `out_of_scope_files`，总控可一眼区分白名单内改动与越界文件。
- **按次限额尾注补票（Trailer Clarification）**：复核漏写合法 `REVIEW_VERDICT` 尾部时，用同一 reviewer 会话追加只读澄清（每次尝试默认限制为 `clarification_max_turns=1`、`clarification_timeout=90s`，瞬时网络故障允许按同预算恢复重试一次，job round `kind="review_clarify"`），仅要求补 trailer；内部完整保留全部 findings（绝不因 20 条截断丢失尾部阻塞项），若澄清输出 `PASS` 但原复核含任何 P0/P1/P2，仍机械回退 `CHANGES_REQUESTED`（fail-closed）；澄清遭遇可恢复错误或仍无 trailer 时保留原始推断结论，不浪费 fallback。
- **仅 `P3`/`LOW` 建议免返工直交总控**：若写路由复核给出显式 `CHANGES_REQUESTED` 但所有结构化 findings 均为非阻塞 `P3`/`LOW`，跳过无效 Fix Round，保留 `review_status="CHANGES_REQUESTED"` 与完整建议直交总控分诊。
- **Verify 后工作区同步与门禁优先裁决**：每次本地 `--verify-cmd`（初审前、`--skip-review`、Fix 复修后）执行完毕后重新拍摄工作区快照并重跑机械/内容门禁，门禁违规始终优先于 Verify 失败立即返回 `GATE_FAILED`（不进入额外 Fix Round，同时保留 Verify 失败详情与 `gate_details`）；Verify 合法生成或改写的文件完整进入 `touched_files` / `changes.patch` / 二审 diff。
- **`reply` 续跑子命令**：`relaypass-qoder reply <run_id> --message "..."` 恢复 job 记录的 executor 原生会话并复用完整 verify/review/fix/finalize 流水线（`completed` 事件 `operation="reply"`）；累计 credits 按会话去重，不重复计费，且严格递增 `round_index` 保留历史轮次产物。
- **接入 `relaypass v1.7.1` 内容门禁**：`run` 新增 `--block-secrets`（检测新增行高置信度密钥/Token 泄露）、`--max-files-changed N` 与 `--max-diff-lines N`，并持久化进 `job.json` 在 `reply` 续跑时自动继承（纯只读路由传内容门禁直接 `conflicting_args` fail-loud）。
- **上游 `relaypass >= 1.7.1` 原生复用**：删除重复的阻塞项筛选、文本快照与增量 diff 实现，直接复用上游 `extract_blocking_findings` / `capture_text_files` / `build_incremental_fix_diff`；`QoderAdapter` 原生提供部分超时遥测（`assistant_turns` / `tool_calls` / `last_tool` / `stdout_bytes`）与 `max_turns` 流式刹车，`relaypass stats` 记录 `start` / `reply` 返工遥测。

### 3.1 v0.7.0 日志驱动优化与 Coordinator 预检铁律

- **Reviewer 32K diff 上限 + 严禁跨出工作区读文件**：Stage 2 初次复核与暖会话复检的 diff 摘要上限统一提升到 `32000` 字符（向上游取 `max_chars + 1` 以准确判断截断）；超限时追加 `... [diff truncated: showing 32,000 / N chars — inspect remaining touched files directly via Read]`，绝不静默截断。同时在 `reviewer.md` 与 `executor.md` 中硬禁止对 `cwd` 以外路径（含 `site-packages`、兄弟仓库、外部盘符目录）调用 `Read`/`Glob`/`Grep`，彻底消除 `dont_ask` 越界拒绝链导致的审校超时。
- **并行只读批处理**：Executor 检查多个独立文件/符号时，应在同一回合并行发起 `Read`/`Grep`/`Glob` 调用以压缩轮次；禁止在 Bash 中 `cat`/`grep`/`sed`/`head`/`tail`，也禁止后台任务或 `sleep`/`tail`/`ps`/临时任务文件轮询（`dont_ask` 会直接拦截）。
- **Worktree 与 `src` 布局测试卫生**：在仓库或 git worktree 中运行 Python 测试且项目为 `src/` 布局时，务必前置 `PYTHONPATH=src`（如 `PYTHONPATH=src python -X utf8 -m pytest -q <targeted-test>`），避免 editable install 解析到另一份 checkout；迭代期只跑定向测试，收尾最多跑一次全量测试。
- **Coordinator 预检铁律**：
  - `--brief` 中绝不引用工作区外路径（如 `.gemini/.../scratch/...`、`/tmp/...`、`C:\...`）；`run` 会对检测到的外部绝对路径发出非阻塞 `external_brief_paths_warning` 阶段事件并写入 `RelayReport.preflight_warnings`，但引用本身仍应避免。
  - `--verify-cmd` 中的 `ruff`/`mypy` 必须收敛到 `--allow` 白名单文件（`mypy` 追加 `--follow-imports=silent`），避免追踪到白名单外基线与 `GATE_FAILED` 返工。
  - 单模块绿地功能 + 单元测试优先 `backend_and_debug`（`DeepSeek-Flash`，疑难加 `--hard`）；`perf_and_greenfield`（`GLM-5.4`）仅留给真正跨模块重型重构 / 性能优化。
  - **派单语言**：默认用英文编写技术派单 brief、代码与 PR（涉及中文 UI 文案时直接用引号附精确原文；纯中文文档/业务讨论除外），与用户沟通和验收汇总一律用中文。
- **智能 worktree 与默认分支保护**：`--worktree-mode {never,auto,always}`（默认读 profile，当前为 `never`）；`auto` 在默认分支（`main`/`master`/`origin/HEAD`）或检测到同一 cwd 活跃 peer worker 时自动隔离，已在非默认任务分支或 linked worktree 时绝不重复嵌套。`--protect-default-branch` 在解析为“默认分支原地编辑”时直接以 `default_branch_protected` 失败。
- **扩展 `~/.qoder` 清理**：`prune --include-qoder-transcripts` 现在同时清理孤儿项目 transcript（含 0 个 `.jsonl` 的空壳目录，按保守的 `empty_min_age_seconds`）以及 `logs/sessions`、`logs/runs`、`file-history`、`tmp`；新增 `--qoder-config-dir` 与 `--keep-last-runs`（默认 50）。当 `policy.auto_prune_qoder_orphans = true` 时，任务完成后的自动清理钩子会一并触发，且清理异常绝不影响已完成任务。
- **沙箱纯 CLI 效率工具（`relaypass-qoder ops`）**：内置零依赖纯标准库 CLI 子命令，无需额外 MCP 常驻进程或系统提示词工具表膨胀：
  - `relaypass-qoder ops read [--cwd .] [--deny GLOB] path[:start-end] ...`：一次批量读取多个文件行段（严格路径沙箱 + `--deny` 拦截 + 字节预算截断）。
  - `relaypass-qoder ops outline [--cwd .] [--deny GLOB] path ...`：Python AST + TS/JS/Go/Rust/PS1 符号大纲提取，免去盲目全文件读/搜。
  - `relaypass-qoder ops verify [--cwd .] [--verify-cmd ...] [-- <cmd...>]`：自动注入 worktree `PYTHONPATH`（同时兼容 `src/` 与平铺 `pyproject.toml` 布局）与 `PYTHONUTF8=1`，并对超长 stdout/stderr 做头尾摘要截断。

## 4. 标准调度命令

```bash
# 探测三剑客可用性 & 一键体检状态目录（需 relaypass >= 0.9.0；加 --no-cache 强制实时重探）
relaypass-qoder probe --pretty
relaypass doctor --state-dir ~/.config/relaypass-qoder/state --backend qoder --pretty
relaypass probe --backend qoder --no-cache --pretty

# 独立 worktree 补丁安全回合、审计报告（HTML/SARIF）、配置校验、遥测统计、JSON Schema、flow DAG、实时阶段监控、体检自愈与 Shell 补全（relaypass >= 1.7.1）
relaypass apply --state-dir ~/.config/relaypass-qoder/state --check-overlaps <job_a> <job_b> --pretty
relaypass apply --state-dir ~/.config/relaypass-qoder/state <job_id> --check --pretty
relaypass report --state-dir ~/.config/relaypass-qoder/state <run_id> --format html --output report.html
relaypass report --state-dir ~/.config/relaypass-qoder/state <run_id> --format sarif --output report.sarif.json
relaypass eval export --state-dir ~/.config/relaypass-qoder/state --summary
relaypass validate --pretty
relaypass stats --state-dir ~/.config/relaypass-qoder/state --days 30 --format markdown --raw
relaypass schema config --pretty
relaypass flows list --state-dir ~/.config/relaypass-qoder/state --pretty
relaypass watch --state-dir ~/.config/relaypass-qoder/state --once
relaypass watch --state-dir ~/.config/relaypass-qoder/state --job <run_id> --once
relaypass doctor --state-dir ~/.config/relaypass-qoder/state --fix-dry-run --pretty
relaypass completions powershell | Out-String | Invoke-Expression
relaypass bench --runs 3 --format markdown --raw

# 查看当前六路由、并发槽（max_concurrent=6）与冻结参数
relaypass-qoder routes --pretty

# 派发常规任务（默认 backend_and_debug + DeepSeek-Flash high，最多 1 轮自动复修；可按需开启 v1.7.1 内容门禁与 --stream-events）
relaypass-qoder run \
  --cwd "<repo-path>" \
  --task-type backend_and_debug \
  --allow "src/foo.py" --allow "tests/test_foo.py" \
  --block-secrets --max-files-changed 10 \
  --verify-cmd "python -X utf8 -m pytest -q --tb=line tests/test_foo.py" \
  --brief-file "<brief.md>" \
  --stream-events

# 派发纯只读安全审计或大仓调研
relaypass-qoder run --cwd "<repo-path>" --task-type security_and_review --brief "..."
relaypass-qoder run --cwd "<repo-path>" --task-type explore_and_spec --brief "..."

# 智能 worktree 隔离 / 默认分支保护 / 沙箱纯 CLI 效率工具（ops read / outline / verify）
relaypass-qoder run --cwd "<repo-path>" --brief-file "<brief.md>" --worktree-mode auto --protect-default-branch
relaypass-qoder ops outline --cwd "<repo-path>" src/foo.py src/bar.py
relaypass-qoder ops read --cwd "<repo-path>" src/foo.py:1-60 src/bar.py:10-40
relaypass-qoder ops verify --cwd "<repo-path>" -- python -X utf8 -m pytest -q tests/test_foo.py

# 对 NEED_INPUT 任务继续下发 Coordinator 回复（恢复同一 executor 原生会话；也支持 --message-file）
relaypass-qoder reply <run_id> \
  --message "Use addition, not subtraction." \
  --state-dir ~/.config/relaypass-qoder/state \
  --stream-events

# 查看试运行统计，或联动 relaypass v1.7.1 JobStore 遥测（耗时/p95/门禁/花费）
relaypass-qoder stats --pretty
relaypass-qoder stats --include-store --days 30 --pretty
relaypass-qoder stats --store-format markdown --raw --days 30

# 手动清理任务目录（及可选清理 ~/.qoder 孤儿 transcript / 会话日志 / run 日志 / file-history / tmp）：先预览，再执行
relaypass-qoder prune --keep-last 20 --include-qoder-transcripts --qoder-config-dir ~/.qoder --keep-last-runs 50 --dry-run --pretty
relaypass-qoder prune --older-than-days 7 --include-qoder-transcripts

# 单次关闭任务完成后的自动清理
relaypass-qoder run --cwd "<repo-path>" --brief "..." --no-auto-prune
```

每次 `run` 释放执行槽后默认自动清理（`keep_last=20`、`max_age_days=7`，可用 `--no-auto-prune` 关闭），默认永久保护 `need_input` 与 `blocked` 待处理任务（手动强制清理可加 `--include-protected-states`）。手动 `prune` 同时省略 `--keep-last` 与 `--older-than-days` 时读取 profile 默认值；只显式提供其中一项时仅按该条件清理，`--dry-run` 只报告而不删除。

`reply` 预检会拒绝：`empty_message`、`job_not_found`、`job_gate_failed`（请先 `relaypass revert`）、终态 job（`accepted` / `cancelled` / `reverted`）、`session_unavailable`（job 无 `native_session_id`）、`skip_review_forbidden` 与失效的 `cwd`；回复始终在 job 记录的 `cwd` 内执行，不会新建或移除 worktree。

## 5. `RelayReport` 交接包与退出码处理

`stdout` 仅输出紧凑结构化 JSON 交接包（含实际模型/档位/耗时、`diff_stat`、`patch_path`、`verify` 摘要、`review_status`、`findings`、`fallback_events` 与原始日志路径），**绝不倾倒原始长日志**。

| Exit | `status` | 总控模型（Gemini / Codex / Claude）动作 |
| :---: | :--- | :--- |
| `0` | `READY_FOR_COORDINATOR` | 写路由：审阅累积 `diff_stat` / `patch_path`（含回退前改动）与 `verify` 摘要，完成协调者二度复核后再本地提交；纯只读双审路由（`security_and_review`）：无论 `review_status` 为 `PASS` 还是 `CHANGES_REQUESTED`，均直接返回双方审计日志与 `findings`（不发起无效代码 fix round）。 |
| `2` | `NEED_INPUT` | 读取 `findings` 中的澄清问题并回复或向用户确认。 |
| `3` | `BLOCKED` | 命中硬关卡，立刻停止并上报用户。 |
| `4` | `ESCALATED_MAX_FIX_ROUNDS` / `ESCALATED_*_EXHAUSTED` | 超过 1 轮返工或容灾耗尽；直接接管 `patch_path` / `findings` 由总控裁决。 |
| `5` | `GATE_FAILED` | 机械门禁违规（含只读越界修改）；可直接运行 `relaypass revert --state-dir ~/.config/relaypass-qoder/state <run_id>` 安全回滚。 |
| `6` | `VERIFY_FAILED` | 本地验证命令在复修后仍失败；总控接手排查。 |
| `7` | `ESCALATED_FALLBACK_CONFLICT` | **双重 Fallback 冲突熔断**（避免自写自审）；总控直接基于 `diff_stat` / `patch_path` 完成终审。 |
| `1` | `error` | 参数、模型白名单或推理强度校验失败；查看 `error.code` 与 `error.message`。 |
