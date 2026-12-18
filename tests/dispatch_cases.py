"""项目经理调度方案的模拟输出，任务编号与策略由用例指定。"""

from typing import Any


def make_dispatch(
    *ids: int, select_locations: bool = False, strategy: str = "single", risk: str = "low"
) -> dict[str, Any]:
    return {
        "difficulty": "L2",
        "risk": risk,
        "reason": "private-plan 现有前端可直接使用筛选结果",
        "strategy": strategy,
        "assignments": [
            {
                "task_id": i,
                "effort": "low" if i else "xhigh",
                "locations": [1 if i == 1 else 2] if select_locations else [],
            }
            for i in ids
        ],
    }
