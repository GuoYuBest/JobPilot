# JobPilot

JobPilot 是面向个人求职者的 Web 项目。前端使用 TypeScript，后端使用 Python，AI 功能基于 LangChain 开发。目标是把分散在各个平台的职位汇成一个岗位库，让用户选定岗位和简历后，生成有项目依据的问候词，并通过支持的渠道一键投递。

**当前阶段为后端开发。** [配置](backend/config/README.md)、[日志](backend/logger/README.md)、[通用 HTML 解析](backend/parser/README.md)、[招聘岗位解析](backend/job_parser/README.md)、[岗位管理存储](backend/jobs/README.md)、[Qdrant 向量数据库](backend/database/README.md)、[本机嵌入](backend/embedding/README.md)和[岗位语义检索](backend/retrieval/README.md)已支持 Python 调用。[本机大语言模型](backend/llm/README.md)提供 Ollama 的 Python 调用接口。求职业务的 Web 页面和 HTTP API 尚未实现，未接入真实求职账号或招聘平台。

## 开发入口

开发前请阅读[项目规则](AGENTS.md)。[frontend/](frontend/README.md) 存放 TypeScript 前端代码，[backend/](backend/README.md) 存放 Python 后端代码。[设计文档](docs/README.md)记录业务约束，[测试目录](tests/README.md)说明如何验证。

[workbench/](workbench/README.md) 提供五个 [LangChain 开发 Agent](workbench/agents/README.md)。[开发入口](workbench/workflow/README.md)复用本机已登录的 Codex CLI，先[识别意图](workbench/workflow/intent/README.md)，再由匹配的角色调用 Codex。模型默认跟随本机设置，开发配置与求职业务模型分开。

工作台建设期间，所有项目开发由 Codex 直接完成，原生子 Agent 按[协作流程](.agents/README.md)核对需求、预审方案、实施和验收。[自动分派](backend/config/README.md#开发专用-codex)已关闭。工作台完成后按用户指示切换，详见[项目规则](AGENTS.md#开发-agent-入口)。

[Agent 监测台](workbench/monitor/README.md)提供本地 Web 页面，能查看意图识别、角色创建与复用、Codex 工具调用及最终结果。服务支持在[原任务下补充、确认及取消](workbench/monitor/backend/README.md#原任务人工决策)。按说明首次构建后，运行 `uv run --locked python -m workbench.monitor`，访问 [127.0.0.1:8765](http://127.0.0.1:8765/)。

## 从岗位到投递

| 用户操作 | 预期结果 | 如何判断完成 |
| --- | --- | --- |
| 收集岗位 | 按求职方向更新岗位库，合并重复来源 | 看得到原始链接、工作地点、经验要求、上次核验时间及各来源的覆盖情况 |
| 一键生成问候词 | 为选中的每个岗位分别生成可修改的草稿 | 能查看所引用的岗位要求和简历经历，生成动作不会联系招聘方 |
| 一键投递 | 按选定的岗位、渠道、账号和简历提交 | 逐条显示平台回执、待处理原因或待核实状态，重复点击不会重复投递 |

**一次点击的含义**　用户在岗位列表选好目标并核对简历。按钮显示「投递 3 个岗位」等实际可提交数量，点击后只执行清单中已就绪的项目。需要登录、验证码或补充信息的岗位会保留进度。生成问候词与正式投递可以分别使用。

## 用深圳 FDE 岗位走一遍

以「深圳、前沿部署工程师、5–10 年经验」作为演示搜索。系统同时识别 FDE、Forward Deployed Engineer、前线部署工程师等称呼。游戏研发、AI Agent 开发和其他城市可另存为搜索条件。

同一个职位出现在企业官网和招聘平台时，列表只显示一条已确认相同的岗位，详情保留两个来源。若岗位需要接入企业系统，选择 FDE 版简历后，优先使用供应链系统中知识检索与预约接口分流的经历。用户可以修改问候词，选择官网投递，随后在记录中查看回执。

以上是设计示例。薪资、公司规模、外包、驻场、每日投递数量等偏好均未预设为限制。

## 文档导航

| 文档 | 解决的问题 |
| --- | --- |
| [系统架构](ARCHITECTURE.md) | 前后端如何分工，哪些模块能调用模型或访问平台 |
| [工作台模块](workbench/README.md) | [代码检索](workbench/retrieval/README.md)如何定位实现和关联测试，如何运行[仓库评测集](workbench/evaluation/README.md)。启动方式见[工作流](workbench/workflow/README.md) |
| [岗位收集](docs/01-job-collection.md) | 如何找全、去重、更新和识别不确定信息 |
| [问候词生成](docs/02-greeting-generation.md) | 如何选择项目证据、生成多份草稿并控制发送 |
| [一键投递](docs/03-one-click-apply.md) | 一次点击做哪些事，失败或卡住时如何恢复 |
| [数据设计](docs/04-data-model.md) | 岗位、简历、草稿和投递记录如何关联 |
| [验收清单](tests/acceptance.md) | 开发完成后，如何验证三项能力 |
