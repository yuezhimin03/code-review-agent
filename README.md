# code-review-agent：代码审查与自愈 CI Agent

> 个人项目声明：本项目由 2026 届应届毕业生独立开发，用于学习与求职展示。文中示例代码、评测集均为虚构/自建，不涉及任何真实生产系统、真实用户或生产数据；评测指标只代表自建评测集上的表现，不宣称对真实代码库的泛化效果。

一个真实可运行的代码审查 Agent：先用自建静态规则（基于 Python `ast`）扫描代码，再对高风险片段做 LLM 语义复核（DeepSeek，无 Key 时离线 mock），区分 diff 新增问题与存量问题；对可自动修复的问题生成 patch，经**显式确认**后写入，在沙箱副本中跑目标项目测试，失败自动重试更安全的修复子集，仍失败则回滚到备份。

纯 Python 标准库实现，零第三方依赖，Python ≥ 3.10。

## 架构

```
输入（目录 / 单文件 / git diff）
        │
        ▼
┌─────────────────┐   ┌──────────────────┐
│ 静态规则引擎     │   │ diff 分析         │
│ analyzer.py     │   │ diff.py          │
│ ast + 行规则     │   │ git subprocess   │
└────────┬────────┘   │ 失败降级全量扫描  │
         │            └────────┬─────────┘
         ▼                     │ 新增 vs 存量分类
┌─────────────────┐            │
│ LLM 语义复核     │◄───────────┘
│ llm.py          │  高风险片段 → DeepSeek / 离线 mock
│ 合并去重         │
└────────┬────────┘
         ▼
┌─────────────────┐   确认门（默认只读）
│ 自愈修复 fixer   │──► 备份 → 写入 → 沙箱跑测试 sandbox.py
│ 3 类可修复问题   │        ├─ 通过：保留
└────────┬────────┘        ├─ 失败：仅安全修复重试
         ▼                 └─ 仍失败：回滚备份
┌─────────────────┐
│ 报告 report.py   │  Markdown / HTML / JSON（汇总、按文件分组、修复与轨迹）
└─────────────────┘
评测 eval_harness.py：自建带已知问题的示例集，一键跑指标
```

| 模块 | 职责 |
|---|---|
| `code_review_agent/analyzer.py` | 静态规则集（ast 访问器 + 行规则）、圈复杂度估算 |
| `code_review_agent/diff.py` | `git diff --unified=0` 解析、变更行±上下文分类、失败降级 |
| `code_review_agent/llm.py` | DeepSeek 客户端（环境变量）、离线 mock 复核、结果合并去重 |
| `code_review_agent/fixer.py` | patch 生成（unified diff）、确认门、备份/恢复 |
| `code_review_agent/sandbox.py` | 临时副本跑测试（超时控制）、自愈重试与回滚 |
| `code_review_agent/report.py` | Markdown/HTML 报告 |
| `code_review_agent/eval_harness.py` | 评测集指标：检出率、误报、修复成功率、回滚正确性 |
| `code_review_agent/cli.py` | `review` / `fix` / `eval` 子命令 |

## 功能

### 静态检查规则（问题分级 error/warning/info，带文件/行号/证据/修复建议）

| 规则 | 级别 | 说明 | 可自动修复 |
|---|---|---|---|
| `unused-import` | warning | 导入后未使用的名字（识别 `__all__` 再导出、`__future__` 指令） | ✅ 删除（支持 from-import 部分删除） |
| `wildcard-import` | warning | `from x import *` | |
| `bare-except` | warning | 裸 `except:`（连 KeyboardInterrupt 一起吞） | ✅ 改 `except Exception:` |
| `mutable-default-arg` | error | 可变默认参数跨调用共享 | ✅ 改 `None` + 函数内初始化 |
| `hardcoded-secret` | error | 密钥类变量名被赋字符串字面量（环境变量读取不报） | |
| `sql-string-concat` | error | SQL 用拼接/f-string/`%`/`.format()` 构建（参数化查询不报） | |
| `eval-exec` | error | `eval()` / `exec()` 动态执行 | |
| `high-complexity` | warning/error | 圈复杂度估算 >10 警告、>15 错误 | |
| `long-function` | info | 函数 >50 行 | |
| `missing-type-annotation` | info | 参数/返回值缺类型标注（`__init__` 返回值豁免） | |
| `todo-fixme` | info | TODO/FIXME/XXX/HACK 注释 | |
| `syntax-error` | error | 文件无法解析 | |

### diff 分析

`review --diff` 通过 subprocess 调 `git diff --unified=0 HEAD` 得到变更行，问题落在变更行 ±3 行上下文内标为**新增**，其余为**存量**；`--only-new` 只报新增。非 git 目录或 git 调用失败时自动降级为全量目录扫描并在轨迹中说明。

### LLM 语义复核

规则命中的高风险片段（eval/exec、SQL 拼接、硬编码密钥、裸 except、可变默认参数）连同上下文发给 DeepSeek 做语义复核，要求模型只回 JSON 数组；解析做防御处理（代码围栏、散文、坏 JSON 都不会崩）。LLM 结果与规则结果按（文件, 行, 类别）合并去重，保留高严重度并附对方佐证。网络/API 失败时跳过该片段、规则结果照常输出。

无 Key 时使用离线 mock 复核器：基于启发式模式对同样片段产出结构化结果，整条流水线可完整离线运行（CI 即如此）。

### 自愈修复与权限边界（重要）

- **默认只读**：`review`、`eval`、`fix`（不带 `--apply`）只出报告/计划，绝不写文件。
- **写修复必须显式确认**：CLI `fix --apply` 会交互询问（脚本场景用 `--apply --yes` 表示已确认）；API 层 `apply_fixes()` 不传 `confirm=True` 或 `confirm_token="APPLY"` 直接抛 `ConfirmationRequired` 且不写任何文件（有单元测试覆盖）。
- **修复前备份**：原文件备份到目标目录 `.code-review-backups/<时间戳>/`。
- **沙箱验证**：修复后把项目复制到临时目录跑测试（默认 `python -m unittest discover -s tests`，可 `--test-command` 自定义），带超时（默认 120s），不在原地跑。
- **重试与回滚**：全量修复后测试失败 → 回滚后仅用安全修复子集（未用导入、裸 except）重试 → 仍失败则完全回滚到备份并报告，绝不留破损工作树。
- **密钥边界**：DeepSeek Key 只从环境变量读取，不写入代码、README、日志或报告；Docker 镜像不烘焙 Key。

### 报告

Markdown / HTML / JSON 三种格式：问题汇总（按严重度/规则/文件）、按文件分组明细（证据+建议+新增/存量标记）、修复与沙箱测试结果、执行轨迹。`--fail-on error|warning` 可作 CI 门禁。

## 快速开始

```bash
# 审查目录（只读；无 Key 时自动用离线 mock 复核）
python -m code_review_agent review examples/demo_project

# 只看 git diff 新增问题，输出 HTML 报告
python -m code_review_agent review . --diff --only-new --format html --output report.html

# 修复计划（dry-run，只打印 patch 不写文件）
python -m code_review_agent fix examples/demo_project --show-patch

# 确认后应用修复 + 沙箱跑测试 + 失败回滚
python -m code_review_agent fix examples/demo_project --apply

# 一键评测
python -m code_review_agent eval

# 单元测试（59 个）
python -m unittest discover -s tests -v

# Docker
docker build -t code-review-agent .
docker run --rm code-review-agent review examples/demo_project
```

`examples/demo_project/` 是虚构演示项目（未用导入 + 可变默认参数 + 裸 except，测试断言默认参数不串扰）：修复前测试失败、修复后沙箱测试通过，正好演示自愈闭环。

## DeepSeek 接入说明

| 环境变量 | 说明 | 默认值 |
|---|---|---|
| `DEEPSEEK_API_KEY` | API Key（必填才启用真实 LLM；不设置则离线 mock） | 无 |
| `DEEPSEEK_MODEL` | 模型名 | `deepseek-flash` |
| `DEEPSEEK_BASE_URL` | 接口地址（OpenAI 兼容 `/chat/completions`） | `https://api.deepseek.com` |

```bash
export DEEPSEEK_API_KEY=...   # 只放环境变量，不要写进代码或提交到仓库
python -m code_review_agent review path/to/project
```

开发期间已通过本地 DeepSeek helper 做过 1 次短调用验证接口可用（返回 `OK`）；本地 shell 未注入 Key 时项目走 mock 路径，报告中会标注 `Semantic review engine: mock-llm`，不会冒充真实 LLM 结果。

## 评测方法与实际结果

评测集 `examples/eval_cases/`：7 个虚构文件、人工标注 ground truth（`manifest.json`，共 16 个已知问题，含 1 个干净文件测误报）。指标：按规则类别检出率、误报数（超出标注的检出）、自动修复成功率（临时副本修复后可修复问题消失比例）、回滚正确性（构造必失败测试的项目，自愈后原文件是否逐字恢复）。

本地实际运行 `python -m code_review_agent eval` 结果（2026-12-30）：

- 总检出率 **16/16 = 1.0**，误报 **0**
- 分类别：bare-except 1/1、eval-exec 2/2、hardcoded-secret 1/1、high-complexity 1/1、long-function 1/1、missing-type-annotation 2/2、mutable-default-arg 1/1、sql-string-concat 2/2、todo-fixme 2/2、unused-import 2/2、wildcard-import 1/1
- 自动修复成功率 **4/4 = 1.0**；回滚正确性 **True**

⚠️ 诚实说明：评测集是作者自建自标的小样本（7 文件/16 问题），规则与标注同源，1.0 只证明实现与标注一致、流水线闭环可跑，**不代表**对真实代码库的检出率。真实项目上未用导入的动态引用、SQL 的跨函数拼接等都会漏检/误报。

关于示例中的"硬编码密钥"：`case_security.py` 里用的是明显假占位符 `FAKE_EXAMPLE_KEY_DO_NOT_USE_0001`，仅为演示 `hardcoded-secret` 规则按变量名+字面量检出；它不符合任何真实密钥格式，仓库密钥扫描（真实格式正则）零命中。

## 局限性

- 仅支持 Python 源码；规则是语法层启发式，不做类型推断与跨文件数据流分析（如变量经多跳赋值拼 SQL 会漏检，`getattr` 动态使用会让未用导入误报）。
- 圈复杂度为估算（分支点计数，含嵌套函数），与 radon 等工具口径不完全一致。
- 自动修复只覆盖 3 类安全问题；修复 patch 按问题逐个生成，多问题同文件时 patch 上下文为中间状态。
- LLM 复核只看高风险片段的局部上下文，结论需人工确认；mock 复核只是启发式模式匹配，不是语义理解。
- 沙箱是临时目录 + 超时，不是容器级隔离；测试命令由调用方负责可信（不要对不可信项目跑 `--apply`）。
- diff 分析以 `HEAD` 为基线，未跟踪的新文件不在 diff 内（需先 `git add` 或全量扫描）。

## 项目结构

```
code-review-agent/
├── code_review_agent/        # 核心包（analyzer/diff/llm/fixer/sandbox/report/eval/cli）
├── examples/
│   ├── demo_project/         # 虚构演示项目（自愈闭环演示）
│   └── eval_cases/           # 7 个虚构评测文件 + manifest.json 标注
├── tests/                    # 59 个 unittest 单元测试
├── .github/workflows/ci.yml  # 测试矩阵 + 评测门禁 + 用本工具自审的 job
├── Dockerfile / pyproject.toml / LICENSE (MIT) / .gitignore
└── README.md
```
