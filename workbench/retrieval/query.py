"""识别代码查询及明确的范围限制。路径仍须由宿主按清单核准。"""

import re

from workbench.retrieval.code_search import _LIST_HEADER, _NO_EXCERPTS, _READ_LIMIT, _RESTRICTED

from .routes import route_mentions, strip_routes

SOURCE_PATH = re.compile(
    r"(?<![\w./:\\-])(?:[\w-]+/)*[\w.-]+\.(?:py|tsx?)(?![\w./\\-])", re.ASCII | re.I
)
_WORKBENCH_PATH = re.compile(
    r"(?:workbench/monitor/frontend/src/(?:[\w-]+/)*)?[\w.-]+\.tsx?|workbench/(?:\w+/)*\w+\.py",
    re.ASCII,
)

_CODE_TASK = re.compile(
    r"定位|查找|找出|实现|新增|增加|修复|修改|优化|重构|调试|校验|接口|调用方|定义|"
    r"代码|函数|方法|缺陷|兼容|报错|测试|审查|检查|核对|分析|哪里|哪个类|入口|"
    r"\b(?:fix|edit|update|implement|test|review|find|locate|debug)\b",
    re.I,
)
_NARROW = re.compile(
    r"[/\\]|\.(?:pyi?|tsx?|jsx?|md|json|css|html|toml|ya?ml|txt|sql|vue)(?![a-z0-9_])|"
    r"只|仅|限|范围|排除|忽略|除[^。\n]*外|以外|之外|授权|无权|不(?!兼容)|无需|别|勿|避免|"
    r"跳过[^，。；\n]*(?:测试|目录|文件|模块|源码|代码|路径|tests?|core|workbench)|"
    r"\b(?:only|exclude|except|skip|never|no|not|without|avoid|limit|restricted|omit)\b",
    re.I,
)

COMPLETE_LIST = re.compile(
    r"所有|全部|完整|全量|全数|逐|每|穷举|列全|找全|一览|无遗漏|"
    r"\b(all|each|every|complete|exhaustive|full)\b",
    re.I,
)

_SYMBOL = r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*"
_LIST = re.compile(rf"{_SYMBOL}(?:\s*(?:和|与|及|、|,|，|\band\b)\s*{_SYMBOL})+", re.ASCII)


def named_targets(task: str) -> set[str]:
    """识别并列点名的目标，不能根据局部命中报告找全。"""
    return {
        name
        for group in _LIST.findall(task)
        for name in re.findall(_SYMBOL, group, re.ASCII)
        if name != "and"
    }


def can_discover(task: str, *, with_paths: bool = False) -> bool:
    """只能收窄已有读取权限，不能用任务里的路径扩大范围。"""
    remainder = strip_routes(task)
    if with_paths:
        paths = SOURCE_PATH.findall(remainder)
        if not 1 <= len(paths) <= 4 or not all(_WORKBENCH_PATH.fullmatch(p) for p in paths):
            return False
        remainder = SOURCE_PATH.sub(" ", remainder)
    return bool(_CODE_TASK.search(task) or route_mentions(task)) and not any(
        pattern.search(remainder)
        for pattern in (_NARROW, _READ_LIMIT, _LIST_HEADER, _RESTRICTED, _NO_EXCERPTS)
    )
