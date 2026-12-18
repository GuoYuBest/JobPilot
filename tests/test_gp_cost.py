"""工程计量只含可核对的计数，不保存文字、路径或指纹。"""

import pytest
from langchain_core.messages import HumanMessage
from pydantic import ValidationError

from workbench.evaluation.gp_cost import GpCost
from workbench.evaluation.gp_report import _engineering


def test_cost_counts_only_previous_turns_and_successful_outputs() -> None:
    cost = GpCost()
    line = "sensitive material\n"
    cost.record_turn("document", [HumanMessage(line * 2)], 41, 5)
    cost.record_turn("task", [HumanMessage(line + "changed")], 24, 2)
    cost.record_turn("task", [HumanMessage("changed!")], 13, 1)
    assert [t.repeated_chars for t in cost.turns] == [0, len(line), 0]
    assert cost.turns[0].repeated_estimate == 0 < cost.turns[1].repeated_estimate
    cost.record_selection("manager", ["private.py"])
    cost.record_selection("manager", ["private.py"])
    cost.record_selection("developer", ["private.py", "other.py"])
    assert (cost.reads, cost.repeated_reads, cost.cross_role_reads) == (4, 2, 1)
    for _ in range(2):
        cost.record_tool("inspect_code", "目录", 2, failed=False)
    cost.record_tool("run_tests", "private", 4, failed=True)
    assert cost.tool_text_bytes == 12 and cost.repeated_catalogs == 1
    raw = cost.model_dump_json()
    report = "\n".join(_engineering(GpCost.model_validate_json(raw)))
    assert "执行 | 24 | 37 |" in report and "工具共 3 次，失败 1 次" in report
    assert all(word not in raw + report for word in ("private", "sensitive", "_lines", "_files"))
    other = GpCost()
    other.record_turn("task", [HumanMessage(line)], 12, 1)
    assert other.turns[0].repeated_chars == 0


@pytest.mark.parametrize(
    "field", ["cross_role_reads", "tool_failures", "repeated_catalogs", "catalog_reuses", "source"]
)
def test_cost_rejects_unverified_counts_or_text(field: str) -> None:
    with pytest.raises(ValidationError):
        GpCost.model_validate({field: 1})
