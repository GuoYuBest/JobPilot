"""把已知工具失败归为独立验证的工程操作。任何来源原文都不能构造提示。"""

import re
import sqlite3
from collections import Counter
from dataclasses import dataclass

from backend.config import get_development_settings


@dataclass(frozen=True)
class Procedure:
    key: str
    name: str
    title: str
    tags: str
    body: str
    verification: str


# 修改方法或适用范围须重新验证下列工具契约，不能根据某道题的修复改写。
METHODS = (
    Procedure(
        "K11",
        "python_check",
        "Python 检查或测试失败时先核实数据契约和失败节点",
        "python 后端 断言 pytest 离线验证 独立测试 数据 模型 字段 测试数据",
        "新增测试前先对照现有通过用例和被调用定义，复用有效的最小测试数据，"
        "核实必填字段、类型、唯一性和顺序约束，每个用例只改变要验证的条件。"
        "verify_python 失败时先核对首个失败步骤及节点诊断，缺少证据不要猜改测试。"
        "仅对已定位的断言错误，核实并修补获准的生产源码后，完整复验原目标并显式包含失败节点。",
        "tests/test_check_tools.py 与 tests/test_execution_evidence.py 核验失败定位和复验。",
    ),
    Procedure(
        "K12",
        "batch_read",
        "批量读取参数无效时核对目标与续读范围",
        "read_batch 参数 续读 批量读取 读取文件 代码定位 路径",
        "核实授权范围和当前工具声明。read_batch 的 items 使用一至八个字符串，"
        "文件坐标和续读编号分开。只在目标落入缺口时原样使用返回的续读编号，"
        "一次一个，不猜编号，不把读取失败当作文件不存在。",
        "tests/test_swe_driver.py 核验批量读取边界、授权和续读限制。",
    ),
)
BY_KEY = {method.key: method for method in METHODS}
_FAILURES = {
    ("verify_python", "代码检查未通过"): "K11",
    ("run_tests", "测试未通过"): "K11",
    ("read_batch", "工具参数无效"): "K12",
}


def classify(event: str, role: str | None, tool: str | None, reason: str | None) -> str | None:
    if event == "tool.failed" and role in ("backend_developer", "frontend_developer"):
        return _FAILURES.get((tool or "", reason or ""))
    return None


def evaluation_counts() -> tuple[Counter[str], int]:
    """仅统计已结束、证据完整、未撤回的请求。最终通过也可能包含中途失败。"""
    from workbench.evaluation.issue_store import list_cases

    counts: Counter[str] = Counter()
    try:
        history = list_cases()
    except (sqlite3.Error, OSError, ValueError, RuntimeError, RecursionError):
        return counts, 1
    for case, decision in history:
        if (
            decision == "dismiss"
            or case.result == "pending"
            or case.task_status not in ("failed", "completed", "blocked")
            or not re.fullmatch("[a-f0-9]{16}", case.build or "")
            or case.timeline.gaps
        ):
            continue
        keys = {
            key
            for event in case.timeline.events
            if event.phase in ("task", "repair")
            and event.item_id
            and re.fullmatch("[a-f0-9]{32}", event.agent_call_id or "")
            and (key := classify(event.event, event.role, event.tool, event.reason))
        }
        counts.update(keys)
    return counts, 0


def freeze_methods() -> list[str]:
    """学习实验在作答前只冻结已激活的安全编号，不接触日常索引。"""
    capture = get_development_settings().capture
    if not capture.enabled or not any(capture.stages.model_dump().values()):
        raise ValueError("采集未开启，无法核实学习实验来源")
    counts, invalid = evaluation_counts()
    if invalid or not counts:
        raise ValueError("未找到可核实的工程经验，未启动学习实验")
    return sorted(counts)
