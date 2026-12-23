# JobPilot

JobPilot 是一个本机 AI 开发工作台，用于编排 Codex 开发任务、查找代码和测试、跟踪 Agent 执行，以及复盘开发质量。桌面 Web 界面按请求编号关联执行流程、工具日志和交付回执。原有求职业务由独立项目 **JobHarbor** 维护。

[界面截图](#界面截图) · [快速启动](#快速启动) · [项目架构](#项目架构) · [验证与评测](#验证与评测)

## 核心能力

| 能力 | 可以做什么 |
| --- | --- |
| [任务编排](workbench/workflow/README.md) | 按意图和授权规划工作，安排项目经理、前端开发、后端开发、测试工程师和代码审查员。开发完成后先独立测试，再只读审查。 |
| [执行监测](workbench/monitor/README.md) | 查看角色调用、工具事件、耗时和 Token 用量。需要人工介入时，在原请求下补充、确认或取消。 |
| [代码检索](workbench/retrieval/README.md)与[开发知识库](workbench/knowledge/README.md) | 在授权范围内定位定义、直接调用方与相关测试，按需查询已核验的开发经验和来源。 |
| [质量评测](workbench/evaluation/README.md) | 用离线基准、自建 SWE 任务和 Gemma 辅助题库检查执行质量、检索准确性与用量。 |

## 界面截图

### Agent 监测台

从请求历史打开执行流程，点选角色节点可查看对应的工具调用、耗时和用量。下图使用示例任务。[打开本机监测台](http://127.0.0.1:8765/)

![JobPilot Agent 监测台，展示请求历史、角色执行流程与节点用量](workbench/docs/screenshots/agent-monitor.png)

### Gemma 评测

对照静态检索、Gemma 辅助和 Codex 直连，按题组查看通过率、准确性指标和 Token 用量。下图为页面内置的模拟对照。[打开本机 Gemma 评测](http://127.0.0.1:8765/#gemma)

![JobPilot Gemma 评测，展示三组检索方式的模拟对照](workbench/docs/screenshots/gemma-evaluation.png)

## 快速启动

在项目根目录使用 **Python 3.12、uv、Node.js 24 和 npm**。首次使用或更新依赖后执行以下命令。[监测台启动说明](workbench/monitor/README.md#启动)

```powershell
uv sync --locked
npm --prefix workbench/monitor/frontend ci
npm --prefix workbench/monitor/frontend run build
uv run --locked python -m workbench.monitor
```

启动后访问 [http://127.0.0.1:8765/](http://127.0.0.1:8765/)。浏览器可查看监测和已有评测记录，启动页面无需运行模型。服务只监听本机回环地址。[页面导航](workbench/monitor/frontend/README.md#页面导航)

日常开发由桌面 Codex 直接完成，仓库配置保持 `development.auto_route=false`。显式使用工作台时，从 `uv run --locked python -m workbench.workflow` 进入，默认只读。Codex 模式复用本机 CLI 登录，Gemma 主 Agent 支持只读与受控测试。开始开发前请阅读 [项目规则](AGENTS.md)和[工作流入口说明](workbench/workflow/README.md#直接调用)。

## 项目架构

```mermaid
flowchart LR
    request["显式工作台请求"] --> workflow["Python 工作流<br/>意图识别、授权与调度"]
    workflow --> roles["LangChain 开发角色"]
    roles --> runtime["模型适配<br/>Codex CLI 或本机 Gemma"]
    roles --> tools["工具宿主<br/>代码检索与上下文"]
    workflow --> records["任务快照与脱敏事件"]
    roles --> records
    browser["桌面浏览器<br/>React / TypeScript"] --> monitor["FastAPI 监测服务"]
    monitor -->|读取| records
    monitor -->|人工决策关联原任务| records
    monitor -->|读取| evaluation["离线评测归档"]
```

工作流宿主检查本轮授权并按依赖调度角色，同一工作区串行写入。监测服务将浏览器中的人工决定绑定到原请求和当前版本，由执行入口核对后接手。任务中断或结果待核实时保留已有证据。详情见[工作台架构](workbench/ARCHITECTURE.md)与[共享模块架构](ARCHITECTURE.md)。

| 目录 | 职责 |
| --- | --- |
| [`workbench/workflow/`](workbench/workflow/README.md) · [`workbench/agents/`](workbench/agents/README.md) | 请求入口、意图识别、角色注册、调度与原任务恢复 |
| [`workbench/tools/`](workbench/tools/README.md) · [`workbench/retrieval/`](workbench/retrieval/README.md) · [`workbench/context/`](workbench/context/README.md) | 工具权限、代码定位与上下文隔离 |
| [`workbench/monitor/`](workbench/monitor/README.md) | 桌面页面、同源 API、任务与事件展示 |
| [`workbench/knowledge/`](workbench/knowledge/README.md) · [`workbench/capture/`](workbench/capture/README.md) | 开发经验检索、本机案例和待审核样本 |
| [`workbench/evaluation/`](workbench/evaluation/README.md) | 题库、隔离评测、判分与报告 |
| [`backend/`](backend/README.md) | 共享配置、应用日志、向量编码和本机模型访问 |

## 验证与评测

- **改动验收**按 [测试说明](tests/README.md)选择离线回归，按[验收场景](tests/acceptance.md)核对执行、恢复、证据和页面行为。
- **历史评测**可在本机查看[代码评测](http://127.0.0.1:8765/#swe)、[Gemma 评测](http://127.0.0.1:8765/#gemma)和 [RAG 效果](http://127.0.0.1:8765/#rag-effects)。评测结果按题库、版本和统计口径解读。[评测说明](workbench/evaluation/README.md)
- **历史代码定位题**使用本仓拆分前的[固定 Git 版本](workbench/evaluation/README.md#本地代码理解与定位评测)复现输入。
