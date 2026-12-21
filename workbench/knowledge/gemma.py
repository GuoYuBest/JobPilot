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
}
_ACTIONS = {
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


def is_definition_message(text: str) -> bool:
    """旧快照没有提示类型标记，只认可实际主定义模板和已知定位前缀。"""
    from workbench.models.query_features import _DEFINITION_PROMPT

    base = _DEFINITION_PROMPT.format_messages(text="")[0].text
    if not text.endswith(base):
        return False
    prefix = text.removesuffix(base)
    return not prefix or any(
        prefix == _prefix(key, "locate")
        for key in (
            *_CUES,
            "R1",
            "R2",
            "R3",
            "R4",
            "R1:display",
            "R3:entry",
            "R1:entry",
            "R3:display",
        )
    )


def matches_summary(text: str, expected: str) -> bool:
    """允许历史原模板和逐字匹配的摘要参考，不依赖当前是否仍可检索该经验。"""
    return text == expected or any(
        text == _prefix(key, "summary") + expected for key in (*_CUES, "R5")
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
    if (
        stage not in ("b", "c", "d", "e", "de", "f", "g", "h", "i")
        or CHILD_MARKER in os.environ
        or in_evaluation()
        or (desktop and stage != "b")
        or (not desktop and not is_request_tracked(request))
    ):
        return ""
    call = current_call()
    if call and call[0] not in (
        Role.PROJECT_MANAGER,
        Role.BACKEND_DEVELOPER,
        Role.FRONTEND_DEVELOPER,
    ):
        return ""
    if stage in ("g", "h", "i"):
        if not candidates:
            return ""
        text = " ".join(candidates)
        action = "summary" if stage == "i" else "select"
    else:
        text = subject
        action = "locate" if stage in ("b", "c", "d") else "select"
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
    matches = [
        key
        for key, cue in _CUES.items()
        if all(
            any(_extract_terms(word, expand_context=False) <= terms for word in group.split())
            for group in cue.topics
        )
    ]
    if len(matches) != 1:
        return ""
    key = matches[0]
    origin = "procedure" if key in BY_KEY else "guide"
    entries, _ = sources.catalog()
    if any(e.origin == origin and e.title == _CUES[key].title for e in entries):
        return _prefix(key, action)
    return ""
