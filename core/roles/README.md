# 开发角色

本目录定义可跨项目复用的开发 Agent 角色。具体技术栈、目录范围和检查命令由目标项目规定。在 JobPilot 中遵循[项目规则](../../AGENTS.md)。

## 角色与提示词

[prompts/](prompts/README.md) 分别维护五份专属提示词和共享规则。[角色配置](role_prompts.py)按职责选取共享规则，例如 `ROLE_PROMPTS[Role.PROJECT_MANAGER]` 只包含项目经理的专属指令和公共规则。调用时，LangChain 的 `dynamic_prompt` 中间件将本次读取的项目资料拼入同一条系统消息。修改项目文档后，再次调用已有 Agent 即可生效。

| 角色 | 调用标识 | 能力标识 | 职责和交付内容 |
| --- | --- | --- | --- |
| 项目经理 | `project_manager` | `requirements` | 澄清需求，明确验收标准、任务依赖和建议分工 |
| 后端开发工程师 | `backend_developer` | `backend` | 设计服务接口、业务逻辑和存储，说明错误语义、兼容性和自测情况 |
| 前端开发工程师 | `frontend_developer` | `frontend` | 设计页面交互和接口对接，检查加载、空结果、异常和重试状态 |
| 测试工程师 | `test_engineer` | `testing` | 独立设计测试用例，报告执行情况和缺陷复现步骤 |
| 代码审查员 | `code_reviewer` | `review` | 只读审查给定改动，按影响列出问题、位置、证据和修复建议 |

## 角色注册

只读注册表 `ROLE_REGISTRY` 以 `Role` 为键。[意图路由](../intent/README.md)使用角色标识、`capability` 和 `description` 判断职责范围。完整的 `prompt` 由对应 Agent 使用，`ROLE_PROMPTS` 从注册表生成。能力标识不授予工具权限。

新增角色时，在 [prompts/](prompts/README.md) 编写专属指令，在[角色配置](role_prompts.py)中增加 `Role` 成员和对应的 `RoleDefinition`，写明能力标识、适用范围和明确的职责边界。同步更新角色测试和说明，重启进程后路由即可读取新角色，无需额外维护角色清单。

## 离线调用

在项目根目录运行 `uv sync --locked` 后，用 `uv run python` 执行以下示例。模拟模型返回预设文本，用于验证调用方式。实际使用时传入支持系统消息的 LangChain 聊天模型实例。

```python
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from core.roles import Role, get_agent

model = FakeListChatModel(responses=["模拟答复"])
agent = get_agent(Role.PROJECT_MANAGER, model)
result = agent.invoke({"messages": [{"role": "user", "content": "梳理岗位按城市筛选的验收标准"}]})
print(result["messages"][-1].content)
```

## 按任务选择项目资料

不传 `context` 时使用 JobPilot 根目录，与启动程序时所在的工作目录无关。调用方通过 [ProjectContext](project_context.py) 为某次请求指定可信项目的绝对路径和相关模块。以下示例在 JobPilot 根目录运行。

```python
from pathlib import Path

from langchain_core.language_models.fake_chat_models import FakeListChatModel

from core.roles import ProjectContext, Role, get_agent

model = FakeListChatModel(responses=["模拟审查意见"])
reviewer = get_agent(Role.CODE_REVIEWER, model)
context = ProjectContext(root=Path.cwd(), modules=("backend/database", "backend/logger"))
result = reviewer.invoke(
    {"messages": [{"role": "user", "content": "根据现有说明，列出数据库日志审查要点。"}]},
    context=context,
)
print(result["messages"][-1].content)
```

| 项目资料 | 读取规则 |
| --- | --- |
| `AGENTS.md` | 每次完整读取根目录规则，避免漏掉跨角色约束。缺失或为空时停止调用 |
| `ARCHITECTURE.md` | 存在时默认读取。与架构无关的任务可指定 `include_architecture=False` |
| 模块 `README.md` | 后端、前端、测试角色默认分别读取已有的 `backend/`、`frontend/`、`tests/` 说明。显式传入 `modules` 会替换默认选择，传入空元组可跳过。重复目录只读一次 |
| `tests/acceptance.md` | 项目经理和测试工程师默认在文件存在时读取。其他角色可用 `include_acceptance=True` 指定读取，设为 `False` 则跳过 |

文档使用 UTF-8，支持 BOM。显式指定的模块说明和验收清单必须存在且非空。文档总量上限为 64 KiB，超限时调用失败并提示缩小范围，避免静默截断约束。模块路径不得包含上级目录或隐藏目录，文档不能经链接重定向。

## 使用边界

- [get_agent](role_agents.py) 接受 `Role` 成员或上表的调用标识。首次使用时通过 LangChain 的 `create_agent` 创建角色，使用 `with_listeners` 接入[统一日志](../../backend/logger/README.md)。Pydantic 校验请求上下文，项目代码只负责选择文档、限制读取范围和管理角色实例。
- 模块用锁保证同一进程内每个角色只初始化一次。不同角色可以共享模型，也可以分别使用不同模型。重复获取同一角色时须传入首次绑定的模型对象，换用其他对象会抛出 `ValueError`。
- 模块不在单例中保存项目文档或会话历史。对话只接受用户消息和助手历史消息，调用方按需提供代码片段与验证记录。项目资料会随系统消息交给所选模型，只能使用获准提供给该模型的资料。禁止从用户输入直接构造项目路径。
- 各角色独立调用，项目经理只建议分工。通用 Agent 不绑定文件或命令工具。[开发入口](../development/README.md)注入本机 Codex CLI 聊天模型。只有前端、后端和测试角色设置了 `can_execute=True`，还需要本次授权、执行意图和允许写入的开发配置。新角色默认只读，角色提示词不能授予执行权限。
