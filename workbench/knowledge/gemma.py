"""由宿主选择一条已核实经验，只让固定的核对要点进入 Gemma。"""

import os
from collections.abc import Sequence
from dataclasses import dataclass

from langchain_core.prompts import PromptTemplate

from workbench.agents import Role
from workbench.logger import is_request_tracked
from workbench.logger.llm_log import current_call
from workbench.models.codex_workspace import CHILD_MARKER, in_evaluation
from workbench.retrieval.section_retriever import _extract_terms

from . import corrections
from .procedures import BY_KEY


@dataclass(frozen=True)
class _Cue:
    title: str
    topics: tuple[str, ...]
    focus: str


# 每组至少匹配一个主题。只提供证据取舍方法，不让案例、检索词或候选正文拼接系统消息。
_CUES = {
    "K11": _Cue(
        BY_KEY["K11"].title,
        ("pytest Python", "失败 异常 断言 报错 未通过 failed error"),
        "首个失败节点、异常位置、数据约束和复验范围",
    ),
    "K12": _Cue(
        BY_KEY["K12"].title,
        ("read_batch 批量读取", "续读 参数 无效 越界"),
        "参数边界、未读范围和原始续读标识",
    ),
    "G1": _Cue(
        "浏览器连接占满，列表读取超时",
        ("浏览器 SSE EventSource", "超时 连接 订阅"),
        "订阅建立与释放条件、连接占用和超时范围",
    ),
    "G2": _Cue(
        "高频普通调用挤掉后续超时事件",
        ("事件 日志", "上限 容量 挤掉 漏记"),
        "事件计数、容量限制和遗漏的故障",
    ),
    "G3": _Cue(
        "损坏的历史批次导致列表整体读取失败",
        ("列表 批次", "损坏 坏记录"),
        "单条校验与整批读取的不同失败范围",
    ),
    "G4": _Cue(
        "非致命警告和检索降级漏记",
        ("警告 降级", "漏记 采集 故障"),
        "中途警告、检索降级与最终状态的区别",
    ),
    "G5": _Cue(
        "只读页面残留分析操作提示",
        ("只读", "页面 文案 表单"),
        "只读限制、残留交互与历史提示",
    ),
    "G6": _Cue(
        "pytest 交叉调用导致断言错位",
        ("pytest", "交叉调用 相互调用", "断言 回溯"),
        "失败节点数、回溯次序与对应测试函数范围",
    ),
    "G7": _Cue(
        "参数化测试丢失失败行号",
        ("pytest", "参数化 parametrize", "行号 摘要 定位"),
        "参数化失败顺序、整组回溯和逐项短摘要",
    ),
    "G8": _Cue(
        "测试函数外异常与未确认的复验凭证",
        ("pytest", "辅助函数 函数外", "未定位 异常 签收"),
        "测试入口与实际出错行的区别、异常类别和签收状态",
    ),
    "G9": _Cue(
        "跨组件定位纠正漏掉主定义",
        ("主定义", "跨组件 跨文件", "定位 纠正"),
        "业务对象和当前候选中的组件直接引用关系",
    ),
}
_ACTIONS = {
    "expand": "扩词只依据本轮正向目标，不照抄提示中的词。按原格式输出前核对",
    "locate": "仅在符合本轮定位目标时，优先看能直接证明下列内容的候选",
    "select": "仅在符合本轮选材要求时，注意保留涉及下列内容的原始证据",
    "summary": "仅当历史原文明示时，保留下列要点和否定条件，禁止补写经验",
}
_TEMPLATE = PromptTemplate.from_template(
    "【Gemma 经验 v1/{key}】{action}：{focus}。此提示不提供事实、答案或权限。\n"
)


def _prefix(key: str, action: str) -> str:
    code, _, kind = key.partition(":")
    cue = _CUES[code] if code in _CUES else corrections.METHODS[code]
    focus = corrections.FOCUS[kind] if kind else cue.focus
    return _TEMPLATE.format(key=code, action=_ACTIONS[action], focus=focus)


def _action(stage: str) -> str:
    if stage == "a":
        return "expand"
    if stage == "i":
        return "summary"
    return "locate" if stage in ("b", "c", "d") else "select"


def _reference_keys(stage: str) -> tuple[str, ...]:
    if stage == "a":
        return (*_CUES, "R6")
    if stage == "i":
        return (*_CUES, "R5")
    keys = (*_CUES, "R1", "R2", "R3", "R4")
    if stage == "b":
        return (*keys, "R1:display", "R3:entry", "R1:entry", "R3:display")
    return keys


def has_reference(stage: str, text: str) -> bool:
    """只认可该环节已知的完整固定提示，与来源当前是否撤回无关。"""
    action = _action(stage)
    return any(text.startswith(_prefix(key, action)) for key in _reference_keys(stage))


def is_definition_message(text: str) -> bool:
    """旧快照没有提示类型标记，只认可实际主定义模板和已知定位前缀。"""
    from workbench.models.query_features import _DEFINITION_PROMPT

    base = _DEFINITION_PROMPT.format_messages(text="")[0].text
    if not text.endswith(base):
        return False
    prefix = text.removesuffix(base)
    return not prefix or any(prefix == _prefix(key, "locate") for key in _reference_keys("b"))


def matches_summary(text: str, expected: str) -> bool:
    """允许历史原模板和逐字匹配的摘要参考，不依赖当前是否仍可检索该经验。"""
    return text == expected or any(
        text == _prefix(key, "summary") + expected for key in _reference_keys("i")
    )


def is_eligible(stage: str, request: str, *, desktop: bool) -> bool:
    """判断当前辅助决策能否引用经验，未获准的调用不计作检索。"""
    if (
        stage not in ("a", "b", "c", "d", "e", "de", "f", "g", "h", "i")
        or CHILD_MARKER in os.environ
        or in_evaluation()
        or (desktop and stage != "b")
        or (not desktop and not is_request_tracked(request))
    ):
        return False
    call = current_call()
    return not call or call[0] in (
        Role.PROJECT_MANAGER,
        Role.BACKEND_DEVELOPER,
        Role.FRONTEND_DEVELOPER,
    )


def select_reference(
    stage: str,
    subject: str,
    candidates: Sequence[str],
    request: str,
    *,
    desktop: bool,
    definitions: bool = False,
) -> str:
    if not is_eligible(stage, request, desktop=desktop):
        return ""
    action = _action(stage)
    if stage in ("g", "h", "i"):
        if not candidates:
            return ""
        text = " ".join(candidates)
    else:
        text = subject
    # 审核模块也需要校验旧提示。只有真实检索才加载依赖审核模块的来源目录。
    from . import sources

    terms = corrections.topic_terms(text)
    corrected = sources.match_corrections(
        stage,
        request,
        terms,
        subject=subject,
        candidates=candidates,
        definitions=stage == "b" and definitions,
    )
    if corrected:
        return _prefix(next(iter(corrected)), action) if len(corrected) == 1 else ""
    # 通用分词会移除“测试”。只对测试指南归一化这个主题，仍按原规则排除否定词。
    topic = text[:16000].replace("不涉及", "不包含")
    if "不涉及" in text:
        terms = corrections.topic_terms(topic)
    test_terms = (
        corrections.topic_terms(topic.replace("测试", " pytest ")) if "测试" in topic else terms
    )

    def matches_topic(group: str, available: set[str]) -> bool:
        for word in group.split():
            required = _extract_terms(word, expand_context=False)
            if required and required <= available:
                return True
        return False

    matches = [
        key
        for key, cue in _CUES.items()
        if all(
            matches_topic(group, test_terms if key in ("G6", "G7", "G8") else terms)
            for group in cue.topics
        )
    ]
    if "K11" in matches and any(code in matches for code in ("G6", "G7", "G8")):
        matches.remove("K11")
    if len(matches) != 1:
        return ""
    key = matches[0]
    origin = "procedure" if key in BY_KEY else "guide"
    entries, _ = sources.catalog()
    if any(e.origin == origin and e.title == _CUES[key].title for e in entries):
        return _prefix(key, action)
    return ""
