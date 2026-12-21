"""从核验过的答复差异选择固定核对方法。主题只在当前进程内比较。"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple

from workbench.monitor.backend.json_body import parse_unique_json
from workbench.retrieval.section_retriever import _extract_query_terms

if TYPE_CHECKING:
    from workbench.capture.candidate_review import Review


@dataclass(frozen=True)
class Method:
    name: str
    focus: str


METHODS = {
    "R1": Method("漏选", "容易漏掉的直接定义、调用条件和边界分支"),
    "R2": Method("多选", "直接证据与仅名称相近、重复或无关的材料之间的区别"),
    "R3": Method("选错或分组偏差", "候选所属职责、调用方向及其与当前目标的对应关系"),
    "R4": Method("答复格式异常", "有效候选编号、允许的分组和输出格式限制"),
    "R5": Method("摘要纠正", "原始限制、已验证结果、未完成项和待确认事项的区别"),
    "R6": Method("扩词纠正", "业务对象与标识符是否对应、是否排除了否定目标及词表格式是否合规"),
}

# 只输出固定的职责关系。历史和当前的符号名、引用编号均只在本机比对。
FOCUS = {
    "entry": (
        "新增页面若要求既能从导航进入又能展示内容，入口与挂载是两个独立主目标。"
        "入口看导航模块中引用多个栏目定义的集合变量，挂载看主界面中引用各面板的根组件函数。"
        "两项都要求时同时选择这两个定义，排除单个已有栏目或其他面板。仅要求一项时只选该项"
    ),
    "display": (
        "若任务要求合并跨组件的重复提醒，主页面和共享组件是两个独立的显示位置。"
        "先找主页面，再从它的引用列表中找另一文件里首字母大写的函数组件。"
        "两处均需处理时返回这一对主定义。另一页面即使也引用该组件，也不是目标。"
        "排除小写开头的辅助函数和同文件的预览。单处修改只选该处"
    ),
}

_LIMITED = re.compile(
    r"只|仅|排除|无需|不|禁止|勿|单独|已有|已完成|保留原|跳过|取消|移除|删除|去掉|忽略|"
    r"\b(?:only|not|without|except|exclude|skip|remove)\b",
    re.I,
)
_ADD = re.compile(r"新增|添加|增设|新建|增加|接入|加上")
_MERGE = re.compile(
    r"(?:合并|统一|整合)重复的?(?:来源缺口|数据缺失|错误|异常|失败|状态|操作)?(?:提醒|警告|提示|告警)|"
    r"(?:提醒|警告|提示|告警)去重|去重(?:重复的?)?(?:提醒|警告|提示|告警)"
)
_BOUNDARY = re.compile(
    r"新增|添加|增设|新建|增加|接入|加上|合并|整合|去重|重复|统一|调整|"
    r"工作台|主页面|页面|交互|独立|卡片|警告|提醒|提示|入口|导航|菜单|挂载|共享组件|组件|"
    r"配置|定位|显示|展示|两个|一条|同时|需要|设置|查看|支持|[，。；、：的在为与和及把将给]+"
)
_CARD = re.compile(
    r"(?P<key>[\w./-]+\.tsx?:[\w.$]+) (?P<kind>function|variable)"
    r"(?: 引用\[(?P<refs>[1-8](?:, [1-8])*)\])?"
)


def _anchors(text: str, kind: str) -> frozenset[str]:
    """按动作用语切出业务对象，不能只因同为新增页面或合并提醒就召回。"""
    if not 0 < len(text) <= 16000 or _LIMITED.search(text):
        return frozenset()
    target = re.split(r"[，,。；;！!？?\n]", text, maxsplit=1)[0]
    entry = _ADD.search(target) if re.search("页面|导航|菜单|入口", text) else None
    display = _MERGE.search(text)
    if bool(entry) == bool(display) or bool(entry) != (kind == "entry"):
        return frozenset()
    if entry:
        # 动作前的页面名可能是容器。新增对象为独立页面时才沿用前面的业务名。
        added = target[entry.end() :]
        if added.removeprefix("独立") == "页面":
            target = target[: entry.start()]
        else:
            # 明确新增页面，或在上层页面新增用于记录并展示数据的栏目。
            section = (
                target[: entry.start()].endswith("页面")
                and added.endswith(("库", "中心", "面板", "栏目"))
                and text[len(target) :].startswith(("，记录", ",记录"))
            )
            if not section and not added.endswith(("页面", "入口")):
                return frozenset()
            if "的" in added or "页面" in added.removesuffix("入口").removesuffix("页面"):
                return frozenset()
            target = added
        both = re.search("导航|入口|菜单", text) and re.search("挂载|路由|渲染", text)
        full_page = (
            "页面" in text
            and re.search("展示|显示|查看", text)
            and not re.search("定位|查找|找出", text)
        )
        if not both and not full_page:
            return frozenset()
    elif not (
        re.search("组件|卡片", text)
        and "页面" in text
        or re.search("交互|选择|切换", text)
        and re.search("查看|展示|显示|详情", text)
    ):
        return frozenset()
    # 只在目标短句内找业务名，防止不同页面因相同的后续操作说明而误匹配。
    return frozenset(
        word.casefold()
        for part in _BOUNDARY.split(target)
        for word in re.findall(r"[\u3400-\u9fff]{4,}|[a-zA-Z][a-zA-Z0-9_]{4,}", part)
    )


@dataclass(frozen=True, repr=False)
class Pattern:
    kind: str
    keys: tuple[str, str]
    anchors: frozenset[str]

    def matches(self, subject: str, cards: Sequence[str]) -> bool:
        names = [card.partition(" ")[0] for card in cards]
        if any(names.count(key) != 1 for key in self.keys):
            return False
        # 编号只对当前池有效，重新核实职责和引用方向。
        current = pattern_for(subject, cards, [names.index(k) + 1 for k in self.keys])
        return bool(
            current
            and current.kind == self.kind
            and current.keys == self.keys
            and self.anchors & current.anchors
        )


class _Definition(NamedTuple):
    key: str
    kind: str
    position: int
    refs: set[int]


def pattern_for(subject: str, cards: Sequence[str], picks: list[int]) -> Pattern | None:
    """从独立核验的两项主定义提取跨文件结构，拒绝含糊、断链或同名的卡片。"""
    if len(picks) != 2 or not 2 <= len(cards) <= 8:
        return None
    names = [card.partition(" ")[0] for card in cards]
    pair = []
    for index in picks:
        if type(index) is not int or not 1 <= index <= len(cards):
            return None
        m = _CARD.fullmatch(cards[index - 1])
        if not m or names.count(m["key"]) != 1:
            return None
        refs = {int(i) for i in (m["refs"] or "").split(", ") if i}
        if index in refs or any(i > len(cards) for i in refs):
            return None
        pair.append(_Definition(m["key"], m["kind"], index, refs))
    a, b = pair
    if a.key.partition(":")[0] == b.key.partition(":")[0]:
        return None
    if b.kind == "variable" or (a.kind == b.kind and a.position in b.refs):
        a, b = b, a
    if a.kind == "variable" and b.kind == "function" and a.refs and b.refs:
        kind = "entry"
    elif (
        a.kind == b.kind == "function"
        and all(key.partition(":")[2][0].isupper() for key in (a.key, b.key))
        and b.position in a.refs
        and a.position not in b.refs
    ):
        kind = "display"
    else:
        return None
    anchors = _anchors(subject, kind)
    return Pattern(kind, (a.key, b.key), anchors) if anchors else None


def topic_terms(text: str) -> set[str]:
    terms, excluded = _extract_query_terms(text[:16000])
    return terms - excluded


def _picks(answer: str) -> set[tuple[str, int]]:
    data = parse_unique_json(answer)
    groups = data if isinstance(data, dict) else {"": data}
    picks: set[tuple[str, int]] = set()
    for role, values in groups.items():
        if not isinstance(values, list) or any(type(v) is not int for v in values):
            raise ValueError
        picks.update((role, v) for v in values)
    return picks


def classify(review: "Review") -> str | None:
    """按同一调用的输出契约比较纠正内容，不从评语猜测错因。"""
    item = review.item
    original = item.original
    if original is None or not review.proposal:
        return None
    if item.candidate["stage"] == "a":
        if item.result["status"] == "failed":
            return "R6" if item.result.get("reason") in ("json", "schema") else None
        # 与实际扩词一致，词序、大小写和重复次数不改变检索词集。
        from workbench.models.query_features import _CODE_TERMS

        prior = _CODE_TERMS.validate_json(original, strict=True)
        revised = _CODE_TERMS.validate_json(review.proposal.answer, strict=True)
        return "R6" if set(map(str.casefold, prior)) != set(map(str.casefold, revised)) else None
    if item.candidate["stage"] == "i":
        return "R5"
    if item.result["status"] == "failed":
        return (
            "R4" if item.result.get("reason") in ("json", "schema", "range", "duplicate") else None
        )
    before, after = _picks(original), _picks(review.proposal.answer)
    if before == after:
        return None
    if before < after:
        return "R1"
    if after < before:
        return "R2"
    return "R3"
