# 金睛鉴诈：多模态反诈调查原型

本地多模态反诈调查工作台：证据编号、受控 Agent 循环、三维度 RAG、MySQL 结构化落盘、视频理解与可审计外送。默认全本地，外发动作需显式确认。

聊天截图、来电录音、短视频和用户描述经常一起出现。这个项目想解决一个实际问题：收到一条线索后，系统能不能把不同来源的信息放在一起核对，遇到证据不足时继续调查或向用户追问，并留下能复查的过程？

仓库基于已有竞赛项目源码做了本地化改造。原项目的 Flutter、React、Spring Boot 等模块仍在仓库中；新增的 Agent 工作台是一个独立的本地入口，目前没有接回原客户端和 Spring 链路。

## 先跑起来

规划器默认 `auto`：设置 `JINJING_LLM_API_KEY`（或 `DEEPSEEK_API_KEY`）后使用 DeepSeek；远程失败会直接结束调查（`NEEDS_REVIEW`），**不回退本地模型**。本地模型是给**私有化部署预留的位置**（`JINJING_PLANNER=local` 可启用，权重不进 Git，见[模型资产说明](docs/model_assets.md)），不作为失败兜底。只发送脱敏后的事实文本，不发送媒体文件。Windows PowerShell 下：

```powershell
cd <仓库根目录>   # 本机：F:\intern2026\agent\antifraud
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-local.txt
python local_web.py
```

打开 `http://127.0.0.1:5050`，点击“一键体验 Agent”。演示会创建一个合成案件，不需要填写真实个人信息。没有 BGE 或 Whisper 权重时，向量召回或音视频转写会按实现降级。模型下载位置和来源记录见[模型资产说明](docs/model_assets.md)。

## 演示里发生什么

样例案件包含“退款客服”“屏幕共享”“短信验证码”和一个示例网址。程序先做媒体线索提取、隐私替换和确定性规则检查；知识检索和 URL 核验不会在案件录入时自动跑，而是交给 Agent 按当前观察决定是否调用。Agent 根据工具回执继续核验、改问或结束；例如网址工具返回 `UNKNOWN` 时，它不会把未知当成安全。

![金睛鉴诈本地工作台早期截图，当时工具目录为 19 项](docs/assets/agent-workbench.png)

这是 W6 前的首页截图，当时目录展示 19 项能力；当前目录已扩到 28 项。调查轨迹会在启动演示后生成。一次浏览器流程的记录见[W5 集成评估](reports/W5-integration-evaluation.md)。

## 为什么这里用了 Agent

媒体解码、脱敏、规则匹配和检索都由普通代码完成；这些步骤输入明确，不需要让模型自由决定。Agent 用在后续调查路径取决于新发现的地方：它读取案件状态，选择允许的工具，观察工具返回，再决定继续、换工具、追问还是结束。

LangGraph 图只负责通用的 `plan → execute → plan → report` 循环；可调工具通过注册表声明描述、适用条件、副作用和执行函数。扩展工具时不需要在 LangGraph 里加一条专用工作流分支。Planner 从当前状态可用的工具里选择动作，每轮最多 8 次，并由案件级 SQLite Checkpoint 保存调查记忆。工具回执进入下一轮观察；Agent 可调用检索、网址核验、媒体复核、止损建议、材料清单、本机视频检索和复核工单。它不会替用户冻结账户或提交报案。工具失败会写入轨迹，同参重复调用会被拦截。工具说明及调用边界见[架构与运行路径](docs/architecture.md)。

URL 默认只做本地静态预检，不访问目标网站。用户在案件页明确确认后，才可将已观察 URL 提交给外部情报服务（默认微步在线 ThreatBook，可切 urlscan）；外送前会做 PII 拦截，仍属于向第三方外送。运行守护进程也必须显式指定单一本地目录：

```powershell
cd <仓库根目录>   # 本机：F:\intern2026\agent\antifraud
python -m jinjing.ops.guardian --watch-dir "D:\anti-fraud-inbox"
```

将文件放入该目录后，守护进程等待文件稳定，完成案件提取与 Agent 调查，再将文件移至 `_jinjing_processed`；失败文件移至 `_jinjing_failed`。它不会常驻扫描其它目录。

如需使用 URL 私有扫描，可在当前 PowerShell 会话临时配置密钥 `$env:URLSCAN_API_KEY = "你的 API key"`。不要把密钥写进仓库；案件页会在每次提交前单独要求确认外送。

这不是多 Agent 系统。这里的 Agent 是一个受限调查循环，工具结果也不是司法结论。

## 规划器（Planner）

- 默认 `auto`：设置 `JINJING_LLM_API_KEY` 后只使用远程模型（OpenAI 兼容协议，默认 `https://api.deepseek.com/v1` + `deepseek-chat`）；可用 `JINJING_LLM_BASE_URL`/`JINJING_LLM_MODEL` 改。未配置 key 时需显式 `local`，否则报错，不会静默换用本地模型。
- 本地（预留）：`JINJING_PLANNER=local` 时使用 Qwen2.5-1.5B/0.5B（CPU，`local_files_only`）；面向私有化部署，不作为失败兜底。
- 远程失败：重试 2 次后仍失败则异常抛给 Investigator，按 `planner_error → NEEDS_REVIEW` 收尾，**不回退本地小模型**。同一实例连续失败达到 `JINJING_LLM_MAX_FAILURES`（默认 3）会熔断，更快报错。
- 强制：`JINJING_PLANNER=local|remote|auto`。
- 边界：Planner 只看到脱敏后的事实与工具回执；原始媒体不出本机；动作仍受白名单、预算和 PII 门约束。

## 视频理解（可选）

`UNDERSTAND_VIDEO` 工具把 ASR 片段、抽帧 OCR 合成时间窗片段做检索式问答（总结 / 是否出现某物 / 细节）。
默认只使用本地线索；配置 OpenAI 兼容的视觉模型后可以看帧：

```powershell
$env:JINJING_VLM_API_KEY   = "sk-..."
$env:JINJING_VLM_BASE_URL  = "https://dashscope.aliyuncs.com/compatible-mode/v1"
$env:JINJING_VLM_MODEL     = "qwen3-vl-plus"
$env:JINJING_VLM_ALLOW_UPLOAD = "1"
```

只发送已去敏的预览帧（≤768px、最多 4 帧）；不开启开关时视觉类问题一律返回 UNKNOWN。

## 外部 URL 情报（可选）

`/api/cases/<id>/url-sandbox` 在用户显式确认后把完整 URL 发给外部情报服务，默认 provider 是**微步在线 ThreatBook**（同步查询），可用 `URL_PROBE_PROVIDER=urlscan` 切回 urlscan。外送前会做 PII 拦截和静态预检；Agent 本身只能调离线 `CHECK_URL`。

```powershell
$env:URL_PROBE_PROVIDER = "threatbook"
$env:THREATBOOK_API_KEY = "…"
```

## 风险研判：规则 + 模型并列

- 规则等级来自 `jinjing/intake/rules.py` 的 4 条确定性正则，可复现、可解释。
- 规则未命中时，`jinjing/core/risk.py` 会再让模型在**脱敏后的事实**上做一次结构化研判（`model_risk`），输出 `level / rationale / evidence_ids / confidence`。
- 两者在报告与 `/chat` 结果卡上**并列展示**，模型结论明确标注"不是规则命中，也不能替代人工确认"。
- 模型未配置或调用失败时返回 `UNKNOWN`，不影响调查主流程。

## 最终处理结果

调查结束时，报告会附带 `disposition`：结论句、已确认事实（金额/渠道/时间/凭据/联系状态）、仍缺事实、带出处的处置步骤、报警/银行材料清单与下一步。全部由确定性代码从证据和官方指引生成，不调用模型。`/chat` 结果卡会直接展示这一块。

## 上下文与运行时护栏

- **上下文压缩**（`jinjing/core/context.py`）：最近 3 条工具观察原样进入 Planner 输入，更早的按工具聚合成摘要；被后续成功覆盖的错误标记为 `superseded`，只计数、不再进入上下文。facts 最多 8 条、摘要 600 字、总预算 4000 字符（`JINJING_CONTEXT_CHARS`）。压缩是确定性的，不调用模型。
- **双层预算**：工具调用 ≤8 次、规划调用 ≤12 次（`JINJING_MAX_PLANNER_CALLS`），超限即 `BUDGET_EXHAUSTED` 收尾。
- **取消**：`POST /api/jobs/<id>/cancel` 置位事件，Agent 在每轮 plan/execute 前检查，命中后 `CANCELLED`，不再调用工具。
- **模型失败**：超时/5xx 重试 2 次，4xx 不重试；连续失败 3 次熔断快速报错。失败直接 `NEEDS_REVIEW`，**不回退本地模型**；本地模型是私有化部署的预留位（`JINJING_PLANNER=local`）。
- 报告 `metrics.context` 与 `metrics.budget` 会给出压缩条数、字符数、两层预算用量。

## 代码和项目记录

| 想看的部分 | 位置 |
|---|---|
| 本地工作台入口 | `local_web.py` |
| Agent 与案件状态 | `jinjing/core/agent.py` |
| RAG、规则与知识来源 | `jinjing/tools/retrieval.py`、`knowledge/` |
| 设计与运行路径 | [架构说明](docs/architecture.md) |
| 分阶段实现记录 | [W0–W9 报告](reports/) · [W8 业务工具说明](reports/W8-response-tools.md) · [W9 处置工具扩展](reports/W9-operations-tools.md) |
| Agent 岗位能力映射 | [Agent JD 能力映射](docs/agent-jd-playbook.md) |
| 演示讲解和证据索引 | [作品集讲解材料](docs/portfolio-evidence.md) |

## 多维 RAG 与关系库持久化

新增两个可独立降级的增量层，原有 Agent 图、工具白名单和报告结构不变：

- `jinjing/rag/`：ChromaDB 三维度（`knowledge`/`cases`/`evidence`），显式复用本地 `models/bge-small-zh-v1.5`，向量与 BM25 用 RRF 融合。BGE 权重、Chroma 或集合缺失时自动回退到 `jinjing/tools/retrieval.py` 的旧检索，行为与之前一致。向量目录默认 `data/chroma`，可用 `JINJING_RAG_DIR` 覆盖。
- `jinjing/store/`：SQLAlchemy Core 持久化。设置 `JINJING_DB_URL`（如 `mysql+pymysql://...`）时写 MySQL；未设置、驱动缺失或连接失败时打印一条提示并回退 `JINJING_DB`/`data/jinjing.db` 的 SQLite。凭据只从环境变量读取。`/api/store/stats` 返回案件数、风险等级分布、工具调用数和平均耗时。人工复核工单仍由 `jinjing/tools/review_queue.py` 的独立 SQLite 管理，本层未迁移。

```powershell
# 1) 反诈案例库 -> Chroma cases 维度；JINJING_MYSQL_URL 从环境变量读取
$env:JINJING_MYSQL_URL = "mysql+pymysql://<user>:<password>@127.0.0.1:3306/jinjingdb"
python scripts/migrate_mysql_cases.py --dry-run
python scripts/migrate_mysql_cases.py --batch-size 50 --seed-knowledge

# 2) 旧 Chroma 目录（可选）重新编码迁移
python scripts/migrate_legacy_chroma.py

# 3) 关系库：设置主库 URL；不设置即使用 SQLite 回退
$env:JINJING_DB_URL = "mysql+pymysql://<user>:<password>@127.0.0.1:3306/jinjing_agent"
python local_web.py
```

仓库不保存任何账号密码；上面的 `<user>`/`<password>` 需要由运行者通过环境变量注入。

## 目前做到哪里

已有实现包括本地媒体线索处理、PII 替换、风险规则、按需 BM25/BGE 检索、可扩展工具注册表、补问与恢复、证据时间线与引用检查、复核工单、历史相关视频检索和 opt-in 守护进程。运行工程测试：

```powershell
cd <仓库根目录>   # 本机：F:\intern2026\agent\antifraud
python -m unittest discover -s tests
```

当前套件 70 项通过。另有多模态全链路检查：`python scripts/e2e_validate.py`（文本/截图/语音/视频，28 项断言；`--skip-agent` 可跳过远程 Planner）。工程测试通过也不代表模型识诈准确率。

当前知识库规模较小，缺少足量盲测数据和 Agent 与固定工作流的对照评估。AASIST/DFDS 相关输出仍是未校准的实验信号；陌生网址可能只能标记为未知。本机视频检索仅按哈希及抽取文本找候选。隐私替换也可能漏掉 OCR 错字、面部或声纹等信息。工作台只适合本机演示，任务状态保存在进程内存中，服务重启后可能丢失；没有多用户权限或生产级工单治理。

原始项目的分工和奖项证明不在仓库里。阅读代码时可以把 `deprecated/` 下的 `APP/`、`前端/`、`Spring后端/` 视为原项目模块，把本地 Agent 工作台及 W0–W9 改造记录作为本仓库的后续工作线索；具体个人职责应以实际完成内容和可提供的证明为准。
