"""让聊天模型识别本轮意图，候选角色仍须由程序核对。"""

from typing import Any, Literal

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from langchain_core.runnables import Runnable, RunnableLambda
from langchain_core.runnables.config import set_config_context
from pydantic import BaseModel, ConfigDict, StrictBool

from workbench.agents import ROLE_REGISTRY, Role
from workbench.logger import log_chain_end, log_chain_start

from .output_schema import render_output_schema
from .work_plan import DEVELOPERS

type Intent = Literal["discussion", "draft", "execution", "clarify", "unsupported"]


class Target(BaseModel):
    """保留模型给出的标识，使未知角色能得到明确的未匹配回复。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    role: str
    capability: str
    optional: StrictBool


class IntentDecision(BaseModel):
    """只描述用户意图和候选角色，不携带工具参数或项目路径。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, str_strip_whitespace=True)
    intent: Intent
    summary: str
    targets: list[Target]
    question: str | None = None

    @property
    def optional_developers(self) -> frozenset[Role]:
        """仅允许收窄明确标注的候选开发角色。重复建议中必需项优先。"""
        if self.intent != "execution":
            return frozenset()
        optional = {target.role for target in self.targets if target.optional}
        optional.difference_update(target.role for target in self.targets if not target.optional)
        return frozenset(role for role in DEVELOPERS if role in optional)


# 仅当适配器改为注入更窄的同一分类契约时，才可按整个后缀移除。
INTENT_FORMAT_SUFFIX = (
    "仅返回一个符合下列契约的完整 JSON 对象，不复述契约，不加代码围栏。\n"
    + render_output_schema(IntentDecision, mode="validation")
)

_INSTRUCTIONS = """仅做软件开发意图识别，不回答或执行。以本轮原话为准，历史仅解指代。
summary 简述目标、范围、限制和否定条件。禁止补充需求、变更清单或授予权限。
以下每行依次为 role、capability、适用范围、职责。targets 按需求顺序选必要角色，同一行配对。
{catalog}

- discussion 咨询、需求分析、方案讨论或基于已有材料只读审查。讨论不授权执行。
- draft 代码、页面或测试用例等草案，可多角色。
- execution 明确要求实际修改、运行测试等工具操作，不降为草案。
  execution 目标仅限：{executors}。targets 只列执行目标，不列流程步骤。
  要求修改并测试、验收或审查时，只选所需开发角色。宿主安排需求整理、独立测试和测试通过后的只读审查。
  例如修改页面并独测、审查，targets 仅选 frontend_developer。单独运行测试只选 test_engineer。
  单独只读审查归 discussion。project_manager、code_reviewer 禁止列入 execution。
  optional 默认 false。仅范围明确、须经理核实实现后才能确定是否需要的开发角色填 true。
  用户指定或交付必需的角色必填 false。不得扩大授权。
- clarify 目标不明、缺关键材料或指代不清。仅明确的历史方案可解释“就按这个做”。
- unsupported 任一必要任务超出全部职责（如缺品牌设计却要求独立设计 Logo）。
后两类 targets 留空。仅 clarify 在 question 问一个必要问题，其他填 null。
{format_instructions}"""


def build_recognizer(model: BaseChatModel) -> Runnable[dict[str, Any], IntentDecision]:
    """只向识别模型提供职责摘要。优先使用模型的原生结构化输出。"""
    catalog = "\n".join(
        f"{role.value} | {entry.capability} | {'可执行' if entry.can_execute else '只读'} | "
        f"{entry.description}"
        for role, entry in ROLE_REGISTRY.items()
        if entry.is_routable
    )
    executors = "、".join(
        role.value
        for role, entry in ROLE_REGISTRY.items()
        if entry.is_routable and entry.can_execute
    )
    instructions = ""
    try:
        structured = model.with_structured_output(IntentDecision)
    except NotImplementedError:
        instructions = INTENT_FORMAT_SUFFIX
        # 拒绝截断的 JSON，避免自动补齐后遗漏多角色请求中的后续目标。
        output = model | StrOutputParser() | RunnableLambda(IntentDecision.model_validate_json)
    else:
        output = structured | RunnableLambda(IntentDecision.model_validate)
    prompt = ChatPromptTemplate.from_messages(
        [
            ("system", _INSTRUCTIONS),
            # 保留历史原文及来源编号。由开发模型按最终输入统一核算预算、选用摘要。
            MessagesPlaceholder("history"),
            ("human", "{text}"),
        ]
    ).partial(catalog=catalog, executors=executors, format_instructions=instructions)
    return (prompt | output).with_listeners(
        on_start=log_chain_start, on_end=log_chain_end, on_error=log_chain_end
    )


def recognize_intent(
    recognizer: Runnable[dict[str, Any], IntentDecision],
    *,
    text: str,
    history: list[HumanMessage | AIMessage],
    request_id: str,
) -> IntentDecision:
    """只读分类与摘要共用本轮请求编号，不继承外层链的会话、阶段或执行授权。"""
    # with_listeners 合并配置时还会读取外层 Runnable 的配置，仅传 invoke(config=...) 不够。
    with set_config_context({"configurable": {"jobpilot_request_id": request_id}}) as context:
        return context.run(recognizer.invoke, {"text": text, "history": history})
