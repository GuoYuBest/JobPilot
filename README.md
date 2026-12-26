# JobPilot

JobPilot 是一个本机 AI 开发工作台。它把一条开发需求组织成可追踪的任务，将需求、角色调用、工具事件、独立测试、审查和交付证据关联到同一个请求编号。桌面 Web 界面可以回看任务走到哪一步、为何暂停，以及哪些结果已经核实。

**演示从一次开发请求开始**，依次查看 Codex 如何按授权分工、浏览器如何呈现执行证据，以及工作流、代码修复和检索辅助如何接受评测。

[界面截图](#界面截图) · [一条任务怎么走](#一条任务怎么走) · [本地演示](#本地演示) · [项目架构](#项目架构) · [验证与评测](#验证与评测)

## 界面截图

### Agent 监测台

左侧是请求历史，中间是执行流程，右侧是所选调用的用量、耗时与工具明细。下图用「展示脱敏后的需求摘要」示例任务展示项目经理、前端开发、测试工程师和审查员的调用顺序。任务数据和用量为演示数据。[打开本机监测台](http://127.0.0.1:8765/)

![JobPilot Agent 监测台，展示请求历史、角色执行流程与节点用量](workbench/docs/screenshots/agent-monitor.png)

### Gemma 评测

评测将需求语义检索、代码定位、关联代码选取和交接补全等任务分组，比较静态检索、Gemma 辅助和 Codex 直连的结果。点击题组可继续看专项指标。下图为页面内置的模拟对照。[打开本机 Gemma 评测](http://127.0.0.1:8765/#gemma)

![JobPilot Gemma 评测，展示三组检索方式的模拟对照](workbench/docs/screenshots/gemma-evaluation.png)

### 离线工作流实验

预设场景覆盖未授权、需求未定、任务取消、回执丢失和返修等情况。页面逐项列出实际状态、测试断言和预期状态是否一致。下图来自 `workflow-v1` 的一次本地运行，使用模拟角色和虚构数据，12 个场景全部通过。[打开本机评测实验](http://127.0.0.1:8765/#experiments)

![JobPilot LangSmith 本地评测，展示工作流场景、实际状态与断言结果](workbench/docs/screenshots/workflow-evaluation.png)

## 一条任务怎么走

以「在请求列表展示脱敏后的需求摘要」为例，验收可以约定展示安全摘要、缺少摘要时保留现有回退，并确保原始请求正文不进入页面或日志。

| 阶段 | 工作台如何处理 | 可以核对什么 |
| --- | --- | --- |
| 接收与澄清 | 入口识别讨论、草案或执行意图。项目经理核实现状，整理目标、范围和验收条件，按需拆分子任务。 | 原请求、需求文档、负责角色及前置依赖 |
| 授权与开发 | 核对本轮授权后调度必要角色。工具宿主在允许的源码范围内定位实现、调用方和测试，并按角色组织输入。 | 授权所对应的任务版本、实际调用和工具结果 |
| 独立测试与审查 | 开发完成后由测试工程师验证功能和回归，随后由审查员只读复核。发现有依据的缺陷时退回对应开发项，修复后重测、复审。 | 每项验收的测试回执、审查结论和返修轮次 |
| 交付与回看 | 可信入口核对当前任务、通过的检查和实际提交后确认交付。任务有疑点时保留已经取得的证据。 | 同一编号下的计划、最终回执、交付证据和提交版本 |

示例只需前端开发角色，涉及接口或存储时可加入后端开发。需要人补充信息、授权继续或取消时，监测台在原任务下操作。确认受理、执行宿主接手与最终交付分别记录。[角色定义](workbench/agents/README.md) · [原任务人工决策](workbench/monitor/backend/README.md#原任务人工决策) · [交付确认](workbench/workflow/README.md#入口确认交付)

## 本地演示

### 启动桌面页面

在项目根目录使用 **Python 3.12、uv、Node.js 24 和 npm**。首次使用或更新依赖后执行以下命令。[监测台启动说明](workbench/monitor/README.md#启动)

```powershell
uv sync --locked
npm --prefix workbench/monitor/frontend ci
npm --prefix workbench/monitor/frontend run build
uv run --locked python -m workbench.monitor
```

启动后访问 [http://127.0.0.1:8765/](http://127.0.0.1:8765/)。服务面向可信本机的桌面浏览器。页面浏览和下列演示可在没有 Codex 登录、没有本机模型的环境中完成。[页面导航](workbench/monitor/frontend/README.md#页面导航)

### 演示顺序

1. **看一条任务的执行记录。** 用 [Agent 监测台截图](#agent-监测台)讲解请求历史、角色节点和工具回执。本机已有工作台请求时，在[监测台](http://127.0.0.1:8765/)选择一条记录，切换「流程图」与「时间线」，再点击角色节点查看用量。全新环境用截图讲解这一步。
2. **比较代码检索方案。** 在 [Gemma 评测](http://127.0.0.1:8765/#gemma)打开「模拟对照」，切换任一列的检索日志，再选择「仅看通过率」。观察汇总数值和各题组的变化。初次安装即可体验。
3. **生成可回查的工作流报告。** 在另一个终端运行下方命令，再打开[评测实验](http://127.0.0.1:8765/#experiments)，刷新并查看「LangSmith 本地评测」。报告列出 12 个场景的断言和 17 个预期状态分支。这项实验在本机使用模拟角色执行，报告写入本机评测库。[离线评测说明](workbench/monitor/README.md#langsmith-本地评测)

```powershell
uv run --locked --no-cache python -m workbench.evaluation.benchmark --langsmith
```

### 接入真实 Agent

日常开发由桌面 Codex 直接完成，仓库配置保持 `development.auto_route=false`。显式使用工作台时，通过 `uv run --locked python -m workbench.workflow` 接收任务，默认只读。五个角色沿用本机 Codex CLI 登录，由工作台建立原生会话。配置本机 Ollama 后可使用 Gemma 辅助。实际执行由宿主核对本轮授权。[工作流入口](workbench/workflow/README.md#直接调用) · [本机 Gemma](workbench/workflow/README.md#本机-gemma)

## 项目架构

```mermaid
flowchart LR
    request["显式工作台请求"] --> workflow["Python 工作流<br/>意图识别、授权与调度"]
    workflow --> roles["LangChain 开发角色"]
    roles --> runtime["模型适配<br/>Codex CLI / Ollama Gemma"]
    roles --> tools["工具宿主<br/>代码检索与上下文"]
    roles -->|按需查询| knowledge["开发知识库"]
    workflow --> records["SQLite 任务快照<br/>JSONL 脱敏事件"]
    roles --> records
    browser["桌面浏览器<br/>React / TypeScript"] --> monitor["FastAPI 监测服务"]
    monitor -->|读取| records
    monitor -->|人工决策关联原任务| records
    monitor -->|读取| evaluation["离线评测归档"]
```

| 模块 | 实现与职责 |
| --- | --- |
| [监测台](workbench/monitor/README.md) | React、TypeScript 和 React Flow 展示请求、执行图及节点明细。FastAPI 提供同源 API，通过 SSE 推送开发事件。 |
| [工作流](workbench/workflow/README.md)与[角色](workbench/agents/README.md) | Python 宿主负责授权、依赖顺序和任务状态。同一工作区的受管写入串行。复用 LangChain Core 组装角色输入和记录调用，Codex 建立原生会话，Pydantic 校验结构化计划和回执。 |
| [工具](workbench/tools/README.md)、[检索](workbench/retrieval/README.md)与[上下文](workbench/context/README.md) | 宿主限制文件和工具范围，按当前源码版本定位定义与相关测试。上下文按请求和角色组织，交接只附本阶段所需资料。 |
| [知识库](workbench/knowledge/README.md)与[样本采集](workbench/capture/README.md) | 项目指南与已审核经验保留来源、版本、验证依据和适用条件。知识库支持关键词与本机向量检索，向量索引由 Qdrant 管理。待审核样本有单独入口。 |
| [评测](workbench/evaluation/README.md) | 维护题库、独立运行、判分和报告。SWE 在隔离副本上验收候选补丁，隐藏检查与作答输入隔离。 |
| [共享后端](backend/README.md) | 提供配置、应用日志、本机 BGE 向量编码和 Ollama 模型访问。工作台开发事件使用独立的日志入口。 |

任务快照保存计划、版本和回执，脱敏事件用于回放角色与工具调用。遇到监测中断或结果待核实时，工作流暂停调度，恢复时重新核对原任务、当前版本和授权。详细设计见[工作台架构](workbench/ARCHITECTURE.md)与[共享模块架构](ARCHITECTURE.md)。

## 验证与评测

| 要回答的问题 | 查看入口 | 主要判定依据 |
| --- | --- | --- |
| 工作流遇到暂停、拒绝或返修时，是否进入正确状态？ | [离线实验](http://127.0.0.1:8765/#experiments) | 固定场景的实际状态和测试断言 |
| Agent 能否修复指定缺陷并保留既有行为？ | [自建 SWE 代码评测](workbench/evaluation/README.md#自建-swe-代码评测) | 隔离副本上的修复测试和回归测试，可按阶段查看耗时与用量 |
| Gemma 找到的代码和测试是否完整？ | [Gemma 评测](http://127.0.0.1:8765/#gemma) | 匹配口径下的题组通过率、精确率、召回率与用量 |
| 开发经验有没有被检索到、提供给角色或实际采用？ | [RAG 效果](http://127.0.0.1:8765/#rag-effects) | 查询、提供和采纳分别统计，采纳按已记录的反馈或回执核对 |

解读实测报告时先核对题库、代码版本和计分范围，再比较结果。历史代码定位题可用本仓拆分前的[固定 Git 版本](workbench/evaluation/README.md#本地代码理解与定位评测)复现输入。[测试说明](tests/README.md) · [验收场景](tests/acceptance.md)

JobPilot 仓库维护开发工作台。求职业务由独立项目 **JobHarbor** 维护。参与本仓开发请先阅读[项目规则](AGENTS.md)与[开发协作流程](.agents/README.md)。
