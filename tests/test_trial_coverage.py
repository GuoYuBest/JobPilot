"""V4 的清单完整性检查。行为和真实配置仍须由各组与宿主实际核实。"""

from collections import Counter
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_PLAN = (
    (_ROOT / "tests/acceptance.md")
    .read_text("utf-8")
    .split("## 返修治理与经验积累\n")[1]
    .split("\n## ")[0]
)
_NODES = {**dict.fromkeys(("N19", "N20", "N21", "N22"), "一"), "N23": "二", "N24": "三"}
for feature, length, node in (("F03", 4, "二"), ("F06", 8, "一"), ("F07", 5, "二")):
    _NODES.update({f"{feature}-AC{i:02}": node for i in range(1, length + 1)})
_ENTRIES = {
    "workbench/workflow/repair_evidence.py": ("N19", "F06-AC02", "F06-AC03"),
    "workbench/workflow/pilot_investigation.py": ("N20", "F06-AC05"),
    "workbench/workflow/pilot_tester.py": ("N21", "F03-AC03"),
    "workbench/workflow/pilot_codex.py": ("N22",),
    "workbench/workflow/advisory.py": ("N23", "F07-AC01", "F07-AC02", "F07-AC04"),
    "workbench/workflow/trial_outcomes.py": ("N24",),
    "tests/test_reuse_contracts.py": ("F03-AC01", "F03-AC04"),
    "workbench/workflow/task_store.py": ("F03-AC02",),
    "workbench/agents/development_check.py": ("F06-AC01",),
    "workbench/workflow/pilot_lifecycle.py": ("F06-AC04", "F06-AC06", "F06-AC08"),
    "tests/test_repair_controls.py": ("F06-AC07",),
    "workbench/knowledge/sources.py": ("F07-AC03",),
    "workbench/knowledge/usage.py": ("F07-AC05",),
}


def _gaps(plan: str) -> set[str]:
    rows = [
        [cell.strip() for cell in line.split("|")[1:-1]]
        for line in plan.splitlines()
        if line.startswith(("| N", "| F"))
    ]
    counts = Counter(row[0] for row in rows if row)
    entries = {key: _ROOT / path for path, keys in _ENTRIES.items() for key in keys}
    gaps = {key for key in set(counts) | set(_NODES) if counts[key] != 1 or key not in _NODES}
    for row in rows:
        if (
            not row
            or len(row) != 6
            or not all(row)
            or row[1] != _NODES.get(row[0])
            or row[0] not in entries
            or row[2] != entries[row[0]].name
            or not entries[row[0]].is_file()
        ):
            gaps.add(row[0] if row else "空行")
    record = next((line for line in plan.splitlines() if line.startswith("开工核实记录")), "")
    if not all(
        text in record
        for text in (
            "开工核实记录",
            "34fdf71",
            "backend.config.get_development_settings",
            "enabled=True",
            "allow_writes=True",
            "auto_route=False",
            "agent_provider=codex",
            "project_retrieval=static",
            "capture.enabled=True",
        )
    ):
        gaps.add("配置待核实")
    return gaps


def test_all_trial_cases_bound_to_explicit_node_and_entry() -> None:
    assert _gaps(_PLAN) == set()
    replaced = _PLAN.replace("F06-AC05", "F06-AC06").replace(
        "backend.config.get_development_settings", "只有文档"
    )
    assert _gaps(replaced) == {"F06-AC05", "F06-AC06", "配置待核实"}


@pytest.mark.parametrize("index", range(1, 6))
def test_missing_observation_is_visible(index: int) -> None:
    row = next(line for line in _PLAN.splitlines() if line.startswith("| N19 |"))
    cells = row.split("|")
    cells[index + 1] = " "
    assert _gaps(_PLAN.replace(row, "|".join(cells))) == {"N19"}
