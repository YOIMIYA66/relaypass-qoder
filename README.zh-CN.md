<div align="center">

<img src="docs/assets/icon.svg" alt="relaypass-qoder icon" width="80" height="80" />

# relaypass-qoder

**将 Qoder CLI 编程任务自动路由到三模型（`DeepSeek-Flash`、`GLM-5.4`、`Qwen4-Max`），内置跨家只读复核、容灾回退与原生 transcript 推理强度校验。**

作为独立开源伴生扩展构建在严格中立的 [`relaypass`](https://github.com/YOIMIYA66/relaypass) 之上，零污染上游主仓。

<p>
  <a href="https://github.com/YOIMIYA66/relaypass-qoder/actions/workflows/ci.yml"><img src="https://github.com/YOIMIYA66/relaypass-qoder/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI" /></a>
  <a href="https://github.com/YOIMIYA66/relaypass"><img src="docs/assets/badges/relaypass-2-4.svg" alt="relaypass >= 2.4.1" height="20" /></a>
  <img src="docs/assets/badges/qoder-3-models-6-routes.svg" alt="Qoder: 3 Models · 6 Routes" height="20" />
  <img src="docs/assets/badges/python-3-11.svg" alt="Python 3.11+" height="20" />
  <img src="docs/assets/badges/platform-windows-macos-linux.svg" alt="Platforms" height="20" />
  <a href="LICENSE"><img src="docs/assets/badges/license-mit.svg" alt="MIT License" height="20" /></a>
</p>

[English](README.md) · **简体中文**

[为什么做 relaypass-qoder](#为什么做-relaypass-qoder) · [三阶段工作流](#三阶段六路由协作与门禁架构) · [三剑客与六路由](#三剑客模型池与六路由矩阵) · [实测输出与耗费](#实测输出与遥测数据) · [安装](#安装) · [快速上手](#快速上手) · [常见问题](#常见问题-faq) · [退出码](#退出码与-relayreport) · [Agent Skill](skills/relaypass-qoder/SKILL.md)

</div>

```bash
pip install git+https://github.com/YOIMIYA66/relaypass-qoder.git
relaypass-qoder run --cwd /path/to/repo --allow "src/app.py" --allow "tests/test_app.py" \
  --verify-cmd "python -B -X utf8 -m pytest -q tests/test_app.py" \
  --brief "修复 parse_config() 的边界异常并补充回归测试。" --pretty
```

---

<table>
  <tr>
    <td width="50%" valign="top">
      <strong>严格三剑客模型池 + 推理强度核验</strong><br />
      仅放行 <code>DeepSeek-Flash</code>、<code>GLM-5.4</code>、<code>Qwen4-Max</code>，执行前拦截黑盒档位（<code>Auto</code> / <code>Ultimate</code> / <code>Fast</code>），并在每轮结束后核验 Qoder 原生 transcript 里的 <code>reasoningEffort</code>，检出不一致或降档立即 Fail-Loud 报错。
    </td>
    <td width="50%" valign="top">
      <strong>工具受限只读跨家复核 + 防自审熔断</strong><br />
      阶段 2 复核仅开放 <code>Read,Glob,Grep</code> 并叠加 SHA-256 零改动 git 门禁；按配置策略强制执行 <code>actual_reviewer != actual_executor</code>，双重回退撞车时立即熔断（退出码 <code>7</code>）交回总控。
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <strong>v0.7.x 返修与非交付止血包</strong><br />
      Fix 轮过滤非阻塞 <code>P3</code>/<code>LOW</code>（仅 <code>P3</code>/<code>LOW</code> 建议直接免返修交总控）；二审 <code>--resume</code> 暖复用增量复检；尾注补票每次尝试默认限 <code>1</code> 轮 / <code>90s</code>（瞬时断网允许 1 次恢复重试）；Verify 后自动同步工作区与门禁；支持 <code>reply &lt;run_id&gt;</code> 热续跑 <code>NEED_INPUT</code>。
    </td>
    <td width="50%" valign="top">
      <strong>原生互通 <code>relaypass &gt;= 2.4.1</code> + 6 并发槽</strong><br />
      默认 <code>max_concurrent = 6</code>，接入 <code>--block-secrets</code> / <code>--max-files-changed</code> / <code>--max-diff-lines</code> 内容门禁、<code>--stream-events</code> NDJSON 进度流与完整 <code>job.json</code>，直连 <code>relaypass apply</code>、<code>watch --job</code>、<code>report --format sarif</code> 与 <code>revert</code>。
    </td>
  </tr>
</table>

---

## 为什么做 `relaypass-qoder`？

主仓 [`relaypass`](https://github.com/YOIMIYA66/relaypass) 坚持 100% 厂商与模型中立、零第三方依赖；而实战里高频使用本地 `qodercli` 时，你会立刻遇到模型倍率差异悬殊、部分档位静默降级为 `null`、返修把 `P3` 建议全塞给执行模型烧干额度、二审冷启动重读全仓等具体工程痛点。**`relaypass-qoder`** 作为独立伴生扩展，把这些实测沉淀的路由策略与降本护栏彻底工程化，同时零污染上游内核：

| 对比维度 | 直接裸用 `qodercli` | 中立 [`relaypass`](https://github.com/YOIMIYA66/relaypass) | **`relaypass-qoder`** |
| :--- | :--- | :--- | :--- |
| **模型与思考强度护栏** | 任意模型/档位；不支持的强度常静默降为 `null` | 后端中立，由用户自行指定模型与档位 | **三剑客白名单 + 事后原生 transcript 强度核验**（异常立即 Fail-Loud） |
| **路由与容灾策略** | 每次手工拼参数 | 自行维护 `.relaypass.toml` | **冻结六路由矩阵** + 带着已有改动无缝 Fallback 交棒 + 防自审熔断 |
| **返修成本控制** | 手工二次发问 | 将整份评审全文喂回自动修复 | **仅阻塞项（`P0–P2`）返修**（剥离 `P3`）、Stage 1 前置 `--verify-cmd`、Fix 重申作用域 |
| **二审复检效率** | 手动重新全量审阅 | 冷启动零上下文重审 | **暖会话 `--resume` 只读复检**（仅看增量 diff）+ 反门柱移动 + 一轮廉价尾注补票 |
| **机械安全门禁** | 仅靠交互权限确认 | allow/deny、git/日志哈希门禁、内容门禁 | **完整继承 `relaypass >= 2.4.1` 门禁** + `GATE_FAILED` 输出白名单内外文件明细 |
| **遥测与并发槽** | 仅有原始会话 JSONL | `JobStore`（默认 4 槽）+ `stats` | **加锁 `trial_metrics.jsonl` + `JobStore` 双轨统计 + 默认 6 并发槽** |

---

## 三阶段六路由协作与门禁架构

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/workflow-zh-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/workflow-zh-light.svg" />
    <img alt="relaypass-qoder 三阶段六路由协作与门禁工作流" src="docs/assets/workflow-zh-light.svg" width="100%" />
  </picture>
</p>

<p align="center">
  <sub>带源码锚点校验的交互式流程图：<a href="docs/assets/workflow-zh.html">docs/assets/workflow-zh.html</a>（自动适配 GitHub 亮色 / 暗色主题）。</sub>
</p>

---

## 三剑客模型池与六路由矩阵

### 实测模型档位约束（`relaypass_qoder/profiles/qoder-cn-flagships.toml`）

| 模型 | 定位 | 默认档位 | `--hard` 档位 | 允许档位 | 超时 / `max_turns` | 实战说明 |
| :--- | :--- | :---: | :---: | :--- | :---: | :--- |
| **`DeepSeek-Flash`** | 日常绝对主力执行 | `high` | `max` | `["high", "max"]` | `900s`（`--hard` `1200s`） / `95` | 性价比极高；默认 `high` + `400K` 上下文窗口防止中途 `auto-compact`，复杂状态机/难缠 Bug 再加 `--hard` |
| **`GLM-5.4`** | 重度重构、性能、科研与安全审计 | `high` | `high` *(锁死)* | `["high"]` | `1200s` / `95` | 严格锁死 `high`（保持默认 `200K` 窗口）防长考超时；`max_turns=95` 保护深水大重构不被腰斩 |
| **`Qwen4-Max`** | 主力纯只读复核与大仓调研 | `high` | `xhigh` | `["high", "xhigh"]` | `480s` / `45` | 审代码稳准省，配合 `400K` 上下文窗口防大 diff 压缩，`--reviewer-hard` 可按需升至 `xhigh` |

> [!NOTE]
> 任何白名单外的模型、黑盒档位（`Auto` / `Ultimate` / `Fast` / `Efficient` 等）或原生 transcript 中核验发现静默降档为 `null` 的情况，都会直接 Fail-Loud 中止（`model_not_allowed` / `unsupported_effort` / `effort_downgraded`）。

### 冻结六路由矩阵

| 路由（`--task-type`） | 权限模式 | 执行主力 | 执行回退 | 复核主力（纯只读） | 复核回退 | 允许跳过复核 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`backend_and_debug`** *(默认)* | `edit` | `DeepSeek-Flash` | `GLM-5.4` | `Qwen4-Max` | `GLM-5.4` | `--skip-review` |
| **`frontend_and_scripts`** | `edit` | `DeepSeek-Flash` | `Qwen4-Max` | `Qwen4-Max` *(执行回退时自动切 `GLM-5.4`)* | `GLM-5.4` | `--skip-review` |
| **`perf_and_greenfield`** | `edit` | `GLM-5.4` | `DeepSeek-Flash` | `Qwen4-Max` | `DeepSeek-Flash` | `--skip-review` |
| **`scientific_core`** | `edit` | `GLM-5.4` | `DeepSeek-Flash` | `Qwen4-Max` | `GLM-5.4` | **严禁跳过** |
| **`security_and_review`** | `read_only` | `GLM-5.4` | `DeepSeek-Flash` | `Qwen4-Max` | `GLM-5.4` | **严禁跳过** |
| **`explore_and_spec`** | `read_only` | `Qwen4-Max` | `DeepSeek-Flash` | *无（直接交回总控）* | — | — |

<details>
<summary>展开查看无歧义六路由派单决策树</summary>

```text
是否需要修改仓库文件？
├─ 否（纯只读 · 工具层仅开放 Read/Glob/Grep + git SHA-256 零改动门禁）
│   ├─ 安全审计 / 重大改动双模型深度 Code Review ───────────────► security_and_review
│   └─ 仓库调研 / 读规范 / 方案前置评估（含科研代码调研）─────────► explore_and_spec
│
└─ 是（写路由 · allow/deny/verify/内容门禁全链路护航）
    ├─ 涉及实验有效性核心（评测指标、Gold 标签、防泄漏、实验协议）──► scientific_core
    ├─ 涉及前端 UI / 可视化 / 常规数据脚本 / 独立轻量模块 ────────► frontend_and_scripts
    ├─ 涉及量化性能优化 / 复杂多文件后端新子系统 / 多语文档 ───────► perf_and_greenfield
    └─ 其余所有现有仓库改动、修 Bug、修漏洞与重构（默认兜底）──────► backend_and_debug
```

</details>

---

## `v0.7.x` 返修与非交付效率包

1. **仅阻塞项返修 + 仅 `P3`/`LOW` 免返修直交总控** — 解析层内部保留完整 findings（展示截断时优先保全部 `P0`–`P2` 阻塞项），Fix Round 严格过滤 `P3`/`LOW` 咨询建议；若显式 `CHANGES_REQUESTED` 仅含结构化 `P3`/`LOW` 建议，则跳过无效返修轮，保留原裁决与建议交总控分诊。
2. **暖会话复检（`--resume`）+ 增量 Fix Diff** — 二审复用一审的纯只读原生会话，仅发送纯标准库生成的增量 fix diff（`difflib.unified_diff`）与**反门柱移动规则**（仅允许因未解决的既有阻塞项或本次修复引入的新 `P0`/`P1` 回归打回）；若会话恢复异常，自动同模型冷启动重试一次，不消耗复核回退额度。
3. **验证命令前置注入 + Verify 后工作区门禁重核** — 自动把 `--verify-cmd` 写入 Stage 1 Prompt，并在每次本地 Verify 完成后（初审前、`--skip-review`、Fix 后）重拍快照重核机械/内容门禁（门禁违规始终优先返回 `GATE_FAILED` 并同时保留 Verify 失败详情），保证 Verify 生成或改写的文件完整同步进 `touched_files`、`changes.patch` 与二审 diff；`GATE_FAILED` 附带 `error.gate_details.{in_scope_files, out_of_scope_files}` 方便秒抢救白名单内改动。
4. **`## Findings` 作用域解析与按次限额尾注补票（`review_clarify`）** — 存在显式 `## Findings` 标题时仅从该节提取缺陷（杜绝核对摘要里的 `P0`/`P1` 编号触发矛盾 `PASS` 误杀）；漏写合法 `REVIEW_VERDICT:` 尾注时在同一只读会话补票，每次尝试默认限制为 `clarification_max_turns=1` / `clarification_timeout=90s`（瞬时网络故障允许按同预算恢复重试一次），且补票绝不覆盖既有阻塞缺陷。
5. **热续跑子命令（`relaypass-qoder reply <run_id>`）** — 针对 `NEED_INPUT` 或暂停任务沿原 `native_session_id` 续跑并走完完整复验与跨家复核流水线，累计 credits 自动去重、`round_index` 严格递增不覆盖旧轮产物。
6. **原生吃上 `relaypass >= 1.7.1` 红利** — 透传 `--block-secrets`、`--max-files-changed`、`--max-diff-lines` 内容门禁（并持久化到 `reply` 续跑），默认并发槽升至 `6`，`DeepSeek-Flash --hard` 自动放宽超时至 `1200s`。
7. **上游 `relaypass >= 1.7.1` 原生复用** — 删除重复本地实现，直接继承上游行为：
   - 安全键 `.git/config` 指纹（对并发的良性 worktree `[branch "<other>"]` 写入免疫）
   - `RELAYPASS_MAX_CONCURRENT` 支持
   - 共享上游 `extract_blocking_findings` / `capture_text_files` / `build_incremental_fix_diff` 原语
   - 原生 `QoderAdapter` 部分超时遥测（`assistant_turns` / `tool_calls` / `last_tool` / `stdout_bytes`）与 `max_turns` 流式刹车
   - `relaypass stats` 的 `start` / `reply` 返工遥测
8. **实机百单日志驱动的可靠性、全量清理与纯 CLI `ops` 效率工具**：
   - 基于真实流分布校准 `max_turns`（`DeepSeek-Flash=95`、`GLM-5.4=95`、`Qwen4-Max=45`）、按模型透传 `--context-window`（`DeepSeek-Flash` / `Qwen4-Max` 默认 `400000` 防重任务 `200K` 触顶触发 `auto-compact`，可用 `--context-window N` 覆盖或 `0` 关闭），复核 diff 上限升至 `32,000` 字符并附显式截断标记
   - 强化 `executor.md` 与 `reviewer.md`（硬禁对 `site-packages`/兄弟仓库等 `cwd` 外路径调用 `Read`/`Glob`/`Grep` 消除 `dont_ask` 拒绝链、worktree `PYTHONPATH=src` 测试卫生、单轮并行只读批处理、禁 Bash 读搜与 `sleep` 轮询）+ brief 外部路径非阻塞 preflight 告警
   - 支持 `--worktree-mode {never,auto,always}` 与 `--protect-default-branch`（默认分支或同目录并发写入时自动隔离，已在独立任务分支/worktree 时零套娃）
   - 扩展 `prune --include-qoder-transcripts` 同步清理 `projects/`（含超龄空壳目录）、孤儿 `logs/sessions/`、超龄 `logs/runs/`、`file-history/` 与 `tmp/`，并在 `auto_prune_qoder_orphans = true` 时随任务自动收口
   - 内置沙箱化纯 CLI 效率工具 `relaypass-qoder ops {read, outline, verify}`（严格工作区路径沙箱 + `--deny` 拦截、Python AST/多语大纲、自动注 `PYTHONPATH=src` 与头尾输出截断，零 MCP 进程开销）

---

## 实测输出与遥测数据

### 脱敏 `RelayReport` JSON 输出示例（`stdout`）

```json
{
  "run_id": "qoder-backend_and_debu-20261214_100537Z-3bd39e",
  "version": "0.7.7",
  "task_type": "backend_and_debug",
  "status": "READY_FOR_COORDINATOR",
  "review_status": "PASS",
  "first_pass_ok": true,
  "fix_rounds": 0,
  "executor": {"model": "DeepSeek-Flash", "effort": "high", "verified_effort": "high", "duration_ms": 127278, "credits": 1.66},
  "reviewer": {"model": "Qwen4-Max", "effort": "high", "verified_effort": "high", "duration_ms": 103146, "credits": 4.88},
  "touched_files": ["docs/REMOTE_MCP.md", "relaypass/mcp_repo_tools.py", "tests/test_mcp_repo_tools.py"],
  "verify": [{"command": "pytest -q tests/test_mcp_repo_tools.py", "passed": true}],
  "permission_denials_count": 0
}
```

### 本机 `v0.7.4` 真实任务 Credits 观测样本（`trial_metrics.jsonl`，`n=4`，`qodercli 1.1.110`）

| 实测任务（`backend_and_debug`） | 执行（`DeepSeek-Flash` · `high`） | 复核（`Qwen4-Max` · `high`） | 总 Credits | 返修轮次 | 结果 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| 只读仓库 MCP 工具 + 文档 + 21 单测 | `1.66 cr` · `127s` | `4.88 cr` · `103s` | `6.54 cr` | `0` | `READY_FOR_COORDINATOR` (`PASS`) |
| Streamable HTTP 传输 + 策略 + 28 单测 | `3.69 cr` · `440s` | `4.32 cr` · `92s` | `8.01 cr` | `0` | `READY_FOR_COORDINATOR` (`PASS`) |
| 异步委派与孤儿自愈 + 28 单测 | `3.36 cr` · `429s` | `6.03 cr` · `121s` | `9.39 cr` | `0` | `READY_FOR_COORDINATOR` (`PASS`) |
| 恢复脚本修复 + 3 项回归测试 | `3.90 cr` · `227s` | `9.95 cr` · `117s` | `13.84 cr` | `0` | `READY_FOR_COORDINATOR` (`PASS`) |

*注：以上为 `v0.7.4` 小规模观测样本（`n=4`，`backend_and_debug`，未发生回退与返修，总消耗区间 `6.54–13.84 cr`），仅作参考，不代表所有任务类型的预期成功率与成本。*

---

## 安装

环境要求：Python `>= 3.11`、[`relaypass >= 2.4.1`](https://pypi.org/project/relaypass/) 与本机已登录的 `qodercli`。

### 方式一：直接从 GitHub 安装（推荐）

```bash
pip install git+https://github.com/YOIMIYA66/relaypass-qoder.git
relaypass-qoder --version
relaypass-qoder probe --pretty
```

Wheel 包内已直接打包 `relaypass_qoder/profiles/qoder-cn-flagships.toml` 与 `relaypass_qoder/prompts/*.md`，非可编辑安装开箱即用。

### 方式二：源码可编辑安装（或 Windows 免装 `.cmd` 启动器）

```bash
git clone https://github.com/YOIMIYA66/relaypass-qoder.git
cd relaypass-qoder
pip install -e .
```

Windows 用户也可直接将 `<clone-dir>\bin` 加入用户 `PATH`，调用 `bin\relaypass-qoder.cmd`（内置 `python -P -X utf8` 与 `NoDefaultCurrentDirectoryInExePath=1` 防遮蔽启动）。

### 方式三：一键复制给 AI 助手自动安装

直接粘贴到 **Claude Code / Codex CLI / Antigravity / Cursor / Qoder CLI** 中自动安装、注册 Skill 并做零积分只读探测：

```text
请帮我在本机安装并验证 YOIMIYA66/relaypass-qoder：

1. 检查前置环境：`git --version`、Python `3.11+` 以及本机 `qodercli` 是否可用。
2. 执行 `pip install git+https://github.com/YOIMIYA66/relaypass-qoder.git`（若我希望本地自定义 profile，则先 clone 再 `pip install -e .`）。
3. 将内置 Agent Skill（`skills/relaypass-qoder/SKILL.md`）复制到我的技能目录（例如 `~/.agents/skills/relaypass-qoder/SKILL.md` 或 `~/.gemini/config/skills/relaypass-qoder/SKILL.md`）。
4. 运行零积分只读自检：`relaypass-qoder --version`、`relaypass-qoder routes --pretty`、`relaypass-qoder probe --pretty`，并汇报三剑客可用状态。
5. 安全约束：安装阶段严禁消耗模型额度，严禁修改任何 CLI 登录凭证。
```

---

## 快速上手

```bash
# 1. 零积分探测本机 qodercli 与三剑客可用性
relaypass-qoder probe --pretty

# 2. 查看冻结六路由、超时配置与并发槽上限（max_concurrent=6）
relaypass-qoder routes --pretty

# 3. 派发带内容门禁、本地复验与实时 NDJSON 阶段流的写任务
relaypass-qoder run \
  --cwd /path/to/repo \
  --task-type backend_and_debug \
  --allow "src/app.py" --allow "tests/test_app.py" \
  --block-secrets --max-files-changed 10 --max-diff-lines 400 \
  --verify-cmd "python -B -X utf8 -m pytest -q tests/test_app.py" \
  --brief "修复 parse_config() 的边界异常并补充回归测试。" \
  --stream-events --pretty

# 4. 派发纯只读双审安全审计或大仓调研
relaypass-qoder run --cwd /path/to/repo --task-type security_and_review --brief "审计鉴权与文件路径隔离边界。"
relaypass-qoder run --cwd /path/to/repo --task-type explore_and_spec --brief "梳理配置加载与 CLI 分发链路。"

# 5. 对 NEED_INPUT 任务沿原会话热续跑
relaypass-qoder reply <run_id> \
  --message "保持现有公共签名不变，遇到未知键直接 fail-closed 报错。" \
  --stream-events --pretty

# 6. 查看试运行遥测 + 联动 relaypass JobStore 耗时/门禁/花费统计
relaypass-qoder stats --include-store --days 30 --pretty
relaypass-qoder stats --store-format markdown --raw --days 30

# 7. 预览或清理历史任务目录（单次完成后默认自动按 20 条 / 7 天清理，可用 --no-auto-prune 关闭）
relaypass-qoder prune --keep-last 20 --dry-run --pretty
```

> [!NOTE]
> **默认自动清理说明**：内置配置默认开启 `auto_prune = true`（`prune_keep_last = 20`、`prune_max_age_days = 7`）与 `auto_prune_qoder_orphans = true`，单次任务结束后会自动清理超限的已完成任务目录及已确认的 `~/.qoder` 孤儿 transcript/日志。活跃并发槽、存活 worktree 以及 `need_input`/`blocked` 待处理任务默认受保护（单次跳过可加 `--no-auto-prune`，手动强制清理待处理任务可加 `prune --include-protected-states`）。

### 联动中立 `relaypass >= 2.4.1` 工具链

`relaypass-qoder` 写入的 `job.json` 与 `events.jsonl` 完全符合 `relaypass schema job`，可直接调用主仓全部监控、报告、脱敏故障导出与回滚命令：

```bash
relaypass watch --state-dir ~/.config/relaypass-qoder/state --once
relaypass watch --state-dir ~/.config/relaypass-qoder/state --job <run_id> --once
relaypass report --state-dir ~/.config/relaypass-qoder/state <run_id> --format html --output report.html
relaypass report --state-dir ~/.config/relaypass-qoder/state <run_id> --format sarif --output report.sarif.json
relaypass eval export --state-dir ~/.config/relaypass-qoder/state --summary
relaypass apply --state-dir ~/.config/relaypass-qoder/state --check-overlaps <job_a> <job_b> --pretty
relaypass revert --state-dir ~/.config/relaypass-qoder/state <run_id> --reason "gate_failed cleanup"
relaypass doctor --state-dir ~/.config/relaypass-qoder/state --backend qoder --fix-dry-run --pretty
```

---

## 环境变量与配置覆盖

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `RELAYPASS_QODER_PROFILE` | `~/.config/relaypass-qoder/qoder-cn-flagships.toml` → 内置 TOML | 覆盖 TOML 路由配置文件路径 |
| `RELAYPASS_QODER_STATE_DIR` | `~/.config/relaypass-qoder/state` | 覆盖任务状态、并发槽与 worktree 根目录 |
| `RELAYPASS_QODER_TRIAL_LOG` | `<state_dir>/../trial_metrics.jsonl` | 覆盖加锁遥测 JSONL 路径 |
| `RELAYPASS_QODER_MAX_CONCURRENT` | `6` *（读取 `[policy].max_concurrent`）* | 覆盖最大并发槽位数（须 `>= 1`） |

---

## 退出码与 `RelayReport`

`stdout` 仅输出紧凑结构化 `RelayReport` JSON（含 `diff_stat`、`patch_path`、`verify` 摘要、`review_status`、`findings`、`attempts`、`fallback_events` 与日志路径），绝不倾倒原始长日志；阶段进度通过 `stderr` 实时输出。

| Exit | `status` | 总控模型（Coordinator）动作 |
| :---: | :--- | :--- |
| `0` | `READY_FOR_COORDINATOR` | 写路由：复核 `diff_stat` / `patch_path` 与 `verify` 摘要后本地提交；`security_and_review`：直接交付双模型只读审计报告 |
| `2` | `NEED_INPUT` | 读取 `findings` 澄清问题，通过 `relaypass-qoder reply <run_id> --message "..."` 原会话续跑 |
| `3` | `BLOCKED` | 命中硬关卡，立刻停止并上报用户 |
| `4` | `ESCALATED_MAX_FIX_ROUNDS` / `ESCALATED_*_EXHAUSTED` | 达到 1 轮返修上限或容灾耗尽；直接接管 `patch_path` 与 `findings` 收尾 |
| `5` | `GATE_FAILED` | 机械门禁或内容门禁违规；查看 `error.gate_details` 区分越界文件，或用 `relaypass revert` 一键安全回滚 |
| `6` | `VERIFY_FAILED` | 复修后本地 `--verify-cmd` 仍失败；总控接手排查 |
| `7` | `ESCALATED_FALLBACK_CONFLICT` | 双重回退将触发自写自审；立即熔断交由总控终审 |
| `1` | `error` | 参数错误、模型不在白名单、推理强度不支持/静默降级或运行时异常 |

---

## 常见问题（FAQ）

- **为什么只支持三个模型？** 模型池刻意冻结在经本机 `qodercli` 实测验证过档位支持、超时可控且能形成跨家独立复核的三款模型（`DeepSeek-Flash`、`GLM-5.4`、`Qwen4-Max`）。
- **如何自定义超时、并发槽或路由配置？** 将 `relaypass_qoder/profiles/qoder-cn-flagships.toml` 复制到 `~/.config/relaypass-qoder/qoder-cn-flagships.toml`（或设置 `RELAYPASS_QODER_PROFILE`），配置加载器会对类型、档位与白名单做 Fail-Loud 校验。
- **使用子项目是否必须单独安装主项目 `relaypass`？** 不需要；`pip install` 会自动安装 `relaypass >= 2.4.1`，生成的 `job.json` 与 `events.jsonl` 可直接被 `relaypass` 全套命令消费（含 `relaypass ui` 工作台、`relaypass eval export` 脱敏故障导出、`relaypass hub` 协作中心与 `relaypass tunnel`）。
- **哪些操作会消耗额外 Credits？** `probe`、`routes`、`stats`、`prune` 与 `ops` 均为 0 消耗；仅 `run`/`reply` 中的 Stage 1 执行、Stage 2 跨家复核、最多 1 轮自动 Fix，以及漏写尾注时的尾注补票（每次尝试默认 `1` 轮 / `90s`，瞬时断网允许 1 次恢复重试）会消耗额度。
- **默认会清理哪些历史数据？** 默认按 `20` 条 / `7` 天清理已完成任务目录，并清理已确认的 `~/.qoder` 孤儿 transcript/日志；活跃槽位、存活 worktree 与 `need_input`/`blocked` 状态默认受保护，传入 `--no-auto-prune` 可关闭。
- **原地编辑和独立 Worktree 如何选择？** 推荐使用 `--worktree-mode auto --protect-default-branch`：处于 `main`/`master` 或检测到同仓并发写入时自动建独立 worktree，已在任务分支/worktree 时不重复套娃。
- **模型不可用或超时时会发生什么？** 可恢复错误会自动切换配置好的回退模型（Stage 1 会携带已有改动交棒）；若双重回退将导致自写自审，则触发熔断并立即返回退出码 `7`（`ESCALATED_FALLBACK_CONFLICT`）。
- **如何只执行修改而跳过复核？** 在允许跳过的路由（`backend_and_debug`、`frontend_and_scripts`、`perf_and_greenfield`）传入 `--skip-review`（或 `--no-review`）；`scientific_core` 与 `security_and_review` 严禁跳过复核。

---

<details>
<summary>仓库目录结构与本地开发命令</summary>

```text
relaypass-qoder/
├── .github/workflows/
│   ├── ci.yml                             # Ruff、mypy、最低依赖 relaypass==2.4.1、wheel 真实 CLI 冒烟、Ubuntu/Windows/macOS Py 3.11-3.13
│   └── release.yml                        # 基于 CHANGELOG.md 的 Tag 驱动 Draft GitHub Release 工作流
├── bin/relaypass-qoder.cmd                # Windows 防遮蔽启动器（-P -X utf8）
├── docs/assets/                           # 定制 Logo、自托管 SVG 徽章、Archify 中英双语亮/暗流程图
├── relaypass_qoder/
│   ├── cli.py                             # 纯 UTF-8 JSON CLI（probe / routes / run / reply / stats / prune / ops）
│   ├── config.py                          # 严格 TOML 配置加载与 Fail-Loud 模型/强度/并发槽校验
│   ├── context.py                         # RunContext 运行上下文、worktree 隔离与任务状态初始化
│   ├── executor.py                        # 阶段 1 执行、降级交棒与 Fix Round 复修
│   ├── ops.py                             # 沙箱化纯 CLI 效率工具（read / outline / verify）
│   ├── prompt_builder.py                  # Prompt 模板构建、diff 截断格式化与外部路径预检
│   ├── prune.py                           # Fail-Closed 任务留存与 ~/.qoder 孤儿清理器（默认保护 need_input/blocked）
│   ├── recovery.py                        # 错误分类增强、推理强度核验与瞬时断网/零轮重试恢复
│   ├── reporting.py                       # Findings 展示截断、轮次持久化与 RelayReport 终态输出
│   ├── reviewer.py                        # 复核裁决解析、阶段 2 独立复核、暖复审与尾注补票
│   ├── router.py                          # 对外公共 API、兼容重导出与三阶段顶层编排入口
│   ├── telemetry.py                       # Credits、权限拒绝、transcript 元数据与试运行统计
│   ├── verification.py                    # 本地验证命令执行与 Verify 后工作区/门禁同步
│   ├── profiles/qoder-cn-flagships.toml   # 冻结三剑客六路由配置（随 wheel 打包）
│   └── prompts/{executor,reviewer}.md     # 阶段 1 / 2 Prompt 模板（随 wheel 打包）
├── scripts/release_notes.py               # CHANGELOG.md 发布说明提取与 SemVer 校验脚本
├── skills/relaypass-qoder/SKILL.md        # 开箱即用的 Agent Skill
├── CHANGELOG.md                           # Keep a Changelog 版本变更记录
└── tests/                                 # 确定性脚手架适配器与真实子进程 CLI 冒烟测试集（142 项）
```

```bash
pip install -e . pytest ruff mypy build
ruff check relaypass_qoder tests scripts
python -B -X utf8 -m mypy --ignore-missing-imports relaypass_qoder
python -B -X utf8 -m pytest -q
```

</details>

## 开源协议

[MIT](LICENSE)
