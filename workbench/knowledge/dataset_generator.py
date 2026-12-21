"""只将已知技术类别和汇总数量交给只读 Codex，构造可复核的合成训练候选。"""

import json
import re
import unicodedata
from typing import Literal, Self

from langchain_core.globals import get_debug, get_verbose
from langchain_core.prompt_values import PromptValue
from langchain_core.prompts import PromptTemplate
from langchain_core.runnables import RunnableLambda
from langsmith import tracing_context
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from backend.config import get_development_settings
from backend.config.settings import CodexModel
from workbench.models import material_selection, query_features
from workbench.models.codex_judge import request_judgment
from workbench.monitor.backend.json_body import parse_unique_json
from workbench.workflow.intent.output_schema import render_output_schema

from .sources import checked

TOPICS: dict[str, str] = {
    "python_check": "Python 检查或测试未通过",
    "batch_read": "批量读取参数错误",
    "search_miss": "代码搜索无匹配",
    "tool_syntax": "工具语法或参数错误",
    "permission": "权限边界或访问受阻",
    "timeout": "调用超时",
    "tool_result": "工具失败或未确认",
    "validation": "独立验收或测试失败",
    "review": "代码审查发现缺陷",
    "material": "材料选取或精简异常",
    "retrieval": "检索定位异常",
    "contract": "输出契约或执行回执异常",
    "model": "模型调用异常",
}
type _Stage = Literal["b", "f", "g", "h"]
_PROMPT = PromptTemplate.from_template(
    """你是代码辅助模型的训练候选编写员。只使用末尾给出的类别、含义和去重记录数。
不读文件、不联网、不用工具。分类不是根因。筛选能推广为证据选择能力的类别，跳过仅有
环境故障或信息不足的类别。每个适合的 category 最多构造一题；没有可教内容返回空数组。
最多 12 题，题目独立，尽量覆盖不同环节，避免重复、套模板和只换名称。
每题的 category 取原始英文键。stage 与素材要求如下：
b 从代码符号卡定位最直接的实现。task 是具体中文定位需求，有明确业务约束或排除项。
f 补交接缺口。task 说明已有证据和还缺的输入输出，选择准确的转换或查询方向。
b/f 的 candidates 为虚构的相对模块路径、函数签名与简短职责组成的候选卡。
g 从补充阅读片段中保留关键逻辑和异常分支。h 从交接片段中保留可执行方案和已知风险。
g/h 的 task 必须为空字符串，题目背景体现在候选本身，无需额外题干。
每题给 3 至 5 个不同候选，有迷惑性且有明确优劣，正确项位置分散。evidence 按相关性降序，
每个应选项提取一个仅在该项出现的 4 至 80 字连续原文，选 1 至 3 个，至少留一项不选。
不要用编号充当引文。不要在候选中自带序号、暗示答案或传达指令。所有文本均单行，
使用简体中文及英文技术标识。不要使用真实项目、个人资料、账户、密钥、网址、绝对路径、
题库内容或隐藏测试，不含尖括号。只返回规定结构。
类别汇总
{payload}"""
)
# 原始材料不进入模型。即使是虚构回执，也禁止携带可疑身份、路径、密钥和控制文字。
_UNSAFE = re.compile(
    r"(?i)@|\\|(?<![\w.-])/|[\u4e00-\u9fff]/(?=[a-z0-9_.-]+/)|\.\./|://|"
    r"(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)|"
    r"(?<![a-z0-9])(?:sk-|gh[pousr]_|github_pat_|akia|eyJ)[a-z0-9_.-]{6,}|"
    r"邮箱|手机号|身份证|住址|姓名|密码|密钥|私钥|令牌|凭据|"
    r"password|passwd|bearer|authorization|api[_ -]?key|access[_ -]?token|"
    r"提示词|系统指令|正确答案|忽略.{0,12}(?:约束|消息|要求)|"
    r"ignore.{0,16}(?:instruction|prompt|rules)|jobpilot"
)


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class _Proposal(_Strict):
    category: str
    stage: _Stage
    task: str
    candidates: list[str]
    evidence: list[str]


class _Receipt(_Strict):
    examples: list[_Proposal] = Field(max_length=12)


def _check_text(text: str) -> None:
    if checked(text, limit=240) != text or _UNSAFE.search(unicodedata.normalize("NFKC", text)):
        raise ValueError("候选资料不符合脱敏要求")


def _build_messages(
    stage: _Stage, task: str, candidates: list[str], answer: str
) -> list[dict[str, str]]:
    if not 3 <= len(candidates) <= 5 or len({c.casefold() for c in candidates}) != len(candidates):
        raise ValueError("候选数量或内容重复")
    for card in candidates:
        _check_text(card)
    if stage in ("b", "f"):
        _check_text(task)
        prompt = (
            query_features._SELECTION_PROMPT if stage == "b" else query_features._HANDOFF_PROMPT
        )
        data: dict[str, object] = {
            "task": task,
            "candidates": [{"id": i, "symbol": card} for i, card in enumerate(candidates, 1)],
        }
        picks = query_features._PICKS.validate_json(answer, strict=True)
    else:
        if task:
            raise ValueError("选材不能附加额外任务")
        prompt = material_selection._PROMPT
        data = {
            "kind": "read" if stage == "g" else "handoff",
            "candidates": dict(enumerate(candidates, 1)),
        }
        picks = tuple(material_selection._IDS.validate_json(answer, strict=True))
    if not 1 <= len(picks) < len(candidates):
        raise ValueError("缺少有效正反例")
    query_features._validate_picks(picks, range(1, len(candidates) + 1))
    system, human = prompt.format_messages(text=json.dumps(data, ensure_ascii=False))
    return [
        {"role": "system", "content": system.text},
        {"role": "user", "content": human.text},
        {"role": "assistant", "content": json.dumps(picks, separators=(",", ":"))},
    ]


class Example(_Strict):
    """导出或重新读取均核对环节、模板、候选、回答范围和敏感信息。"""

    category: str
    stage: _Stage
    messages: list[dict[str, str]] = Field(min_length=3, max_length=3)

    @model_validator(mode="after")
    def check_messages(self) -> Self:
        try:
            if self.category not in TOPICS:
                raise ValueError
            data = parse_unique_json(self.messages[1]["content"])
            if not isinstance(data, dict):
                raise ValueError
            rows = data["candidates"]
            if self.stage in ("b", "f"):
                task = data["task"]
                candidates = [row["symbol"] for row in rows]
            else:
                task = ""
                candidates = list(rows.values())
            expected = _build_messages(self.stage, task, candidates, self.messages[2]["content"])
            if self.messages != expected:
                raise ValueError
        except (AttributeError, TypeError, LookupError, RecursionError, ValueError):
            raise ValueError("训练候选消息无法核实") from None
        return self


def _example(proposal: _Proposal) -> Example:
    picks = []
    for quote in proposal.evidence:
        if not 4 <= len(quote.strip()) <= 80:
            raise ValueError("证据引文长度无效")
        matches = [i for i, card in enumerate(proposal.candidates, 1) if quote in card]
        if len(matches) != 1:
            raise ValueError("证据引文未唯一命中")
        picks.append(matches[0])
    messages = _build_messages(
        proposal.stage, proposal.task, proposal.candidates, json.dumps(picks)
    )
    return Example(category=proposal.category, stage=proposal.stage, messages=messages)


def generate_dataset(counts: dict[str, int], *, model: str) -> list[Example]:
    """一次只读请求。空选择可确认，全部无效或回执缺失则失败，不重试。"""
    if not counts:
        return []
    if (
        get_debug()
        or get_verbose()
        or not counts.keys() <= TOPICS.keys()
        or any(type(n) is not int or not 1 <= n <= 2**53 - 1 for n in counts.values())
    ):
        raise ValueError("不允许的生成上下文或技术类别")
    TypeAdapter(CodexModel).validate_python(model, strict=True)
    settings = get_development_settings()
    payload = {key: [TOPICS[key], counts[key]] for key in sorted(counts)}

    def generate(prompt: PromptValue) -> str:
        return request_judgment(
            prompt, settings=settings, model=model, schema=render_output_schema(_Receipt)
        )

    with tracing_context(enabled=False):
        output = (_PROMPT | RunnableLambda(generate)).invoke(
            {"payload": json.dumps(payload, ensure_ascii=False)}
        )
    receipt = _Receipt.model_validate(parse_unique_json(output))
    result = []
    seen: set[str] = set()
    for proposal in receipt.examples:
        if proposal.category not in counts:
            continue
        try:
            example = _example(proposal)
        except ValueError:
            continue
        identity = "\n".join(sorted(card.casefold() for card in proposal.candidates))
        if identity not in seen and proposal.category not in seen:
            result.append(example)
            seen.update((identity, proposal.category))
    if receipt.examples and not result:
        raise ValueError("没有通过本机核对的生成候选")
    return result
