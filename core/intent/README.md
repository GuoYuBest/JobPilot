# 意图识别与角色路由

本模块根据本轮原话和调用方提供的历史消息选择开发角色。只有候选角色和能力全部符合[注册表](../roles/role_prompts.py)时才分配任务。找不到合适角色时直接回复“暂时找不到能处理这项需求的 Agent。”项目经理只处理职责范围内的需求。

## 调用方式

在项目根目录运行 `uv sync --locked`。下面的示例使用 LangChain 模拟模型，依次提供识别结果、角色答复和未匹配结果，用来验证分派逻辑。

```python
import json

from langchain_core.language_models.fake_chat_models import FakeListChatModel

from core.intent import get_router

decision = {
    "intent": "discussion",
    "summary": "讨论岗位查询接口的分页设计",
    "targets": [{"role": "backend_developer", "capability": "backend"}],
    "question": None,
}
unsupported = {"intent": "unsupported", "summary": "设计品牌图标", "targets": [], "question": None}
model = FakeListChatModel(
    responses=[json.dumps(decision), "建议采用游标分页。", json.dumps(unsupported)]
)
router = get_router(model)
print(router.route("只讨论岗位查询接口的分页设计").message)
print(router.route("请设计一个品牌 Logo").message)
```

实际调用时，传入支持结构化输出或能按要求返回 JSON 的 LangChain 聊天模型。进程内 `get_router(model)` 复用首次绑定的模型。使用 `router.route(text, history=..., context=..., role_models=...)` 可为本次请求指定以下参数。

- `history` 接受与本次请求相关的 `HumanMessage` 和 `AIMessage` 序列。调用方负责选择历史，路由器不保存会话。只有历史能明确解释“按刚才的方案做”时才应继续匹配。
- `context` 使用 [ProjectContext](../roles/README.md#按任务选择项目资料) 指定目标项目和模块。识别只使用角色简介、原话及历史。选中的角色按自己的规则读取项目资料，收到用户原话，不把模型生成的摘要当作新的授权或任务。
- 默认由同一模型识别并回答，因此该模型须获准接收项目资料。若识别模型只用于分类，必须显式传入 `role_models`，例如 `{Role.BACKEND_DEVELOPER: backend_model}`。所有匹配角色都须有对应模型，其中每个模型对象须与该角色已绑定的实例一致。配置不完整时不会改用识别模型。
- 实际执行使用[开发入口](../development/README.md)。通用路由默认 `allow_execution=False`。可信宿主只有在本次请求已获授权，且明确提供能处理执行回执的 `role_models` 时才可启用。所有目标角色都必须在注册表中允许执行。通过 LangChain 的 `configurable` 传递分类开始时的请求编号，只有 `execution` 请求向对应角色传递本次执行标识。分派执行前核对本轮开发日志，缺失时不调用角色。角色返回后发现监测中断则停止后续执行。

## 结果与边界

[RouteResult](intent_router.py) 的 `message` 可直接展示。`roles` 是通过核验的候选角色，不能作为实际调用或执行证明。成功时 `summary` 保存模型对需求的简述，`intent` 区分讨论 `discussion`、草案 `draft` 和执行 `execution`。[开发入口](../development/README.md)负责附上日志关联编号 `request_id` 和本机监测链接 `monitor_url`，直接调用通用路由器时这两个字段为空。

| status | 处理方式 |
| --- | --- |
| `routed` | 全部匹配角色已独立答复。按首次出现顺序去重，每个角色只调用一次，不把前一个角色的答复传给后一个 |
| `clarify` | 输入为空或需要澄清时返回问题，不调用角色 |
| `unsupported` | 任务超出职责、没有目标、角色不存在或能力不符时返回固定提示。多角色中有一项不符也不分派 |
| `unavailable` | 缺少指定模型、授权不足、开发入口关闭或角色报告执行受阻 |
| `error` | 识别或调用失败、执行失败或回执无效。不会改派或自动重试，先前角色可能已执行部分操作 |

## 执行回执

执行模型按 [ExecutionReport](execution_report.py) 返回完整 JSON。`message` 说明实际改动、验证结果和未完成项。只有 `completed` 且 `reuse_review` 通过校验才能继续下一角色。下例为虚构回执。

```json
{
  "status": "completed",
  "message": "已复用现有加载器，模拟文档用例通过。",
  "reuse_review": {
    "checks": [
      {
        "source": "langchain",
        "interface": "langchain_core.document_loaders.BaseLoader.lazy_load",
        "decision": "reused",
        "reason": "已选加载器支持按需迭代文档，无需再次实现批量读取。",
        "verification": "模拟加载两篇文档，按顺序读取并核对了元数据。"
      }
    ],
    "langchain_not_applicable_reason": null
  }
}
```

- `checks` 至少一项。每项写明来源、具体接口、取舍、理由和验证依据。来源可选 `langchain`（含相关集成）、`project`、`stdlib`、`dependency`。取舍可选 `reused`（直接复用）、`extended`（仅补缺口）、`rejected`（不采用）。后两者须说明接口与约束之间的差距。
- 只要核对过 LangChain 候选，即使未采用也列出该候选，`langchain_not_applicable_reason` 填 `null`。无对应场景时填写具体原因，并列出实际核对过的其他接口。仅运行测试可列出复用的测试入口及结果。
- `blocked` 和 `failed` 分别返回 `unavailable` 和 `error`，证据不全时 `reuse_review` 填 `null`。旧版这两种回执可省略该字段。旧版仅含状态与说明的完成回执、缺项、空白、常见占位符、矛盾的适用性说明及截断 JSON 均按无效回执处理，返回 `error`。上述异常均停止后续角色，不自动重试。
- `RouteResult.reuse_reviews` 按角色标识返回已校验的复用记录。中途失败保留此前的记录，讨论和草案返回空映射。记录只交给调用方核实，不进入日志或下一角色的提示词。程序检查字段与一致性，真实接口、取舍和验证结论仍由入口结合代码与测试核查。

## 实现说明

[意图识别](intent_recognition.py)通过 `ChatPromptTemplate` 和 `MessagesPlaceholder` 组织输入，优先使用 `with_structured_output`。模型未实现该接口时使用 `PydanticOutputParser` 生成格式说明，配合 `StrOutputParser` 和 Pydantic 的 `model_validate_json` 严格解析完整对象，避免截断数据被补全后错误分派。识别失败不会切换模型重试。

执行回执沿用 LangChain 角色调用和 Pydantic 校验。锁定版 `langchain-core` 的 `PydanticOutputParser.parse_result` 会经过允许补齐截断内容的 `parse_json_markdown`，执行结果必须以完整 JSON 为准，因此继续使用 `ExecutionReport.model_validate_json`。用同一模型生成 CLI 所需的序列化模式，额外校验完成状态与复用记录、候选来源与不适用理由的关系，无需额外模型调用。

[路由器](intent_router.py)在调用 [get_agent](../roles/role_agents.py) 前逐项核对角色和能力。它能拒绝虚构标识和不匹配的组合，不能保证模型对每句话的语义判断正确。增加角色时按[角色注册说明](../roles/README.md#角色注册)修改注册表即可，无需增加路由分支。
