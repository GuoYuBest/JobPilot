"""监测台的提交和响应声明必须与后端同步。"""

from workbench.monitor.backend.monitor_contracts import TARGET, render_contracts


def test_pilot_contracts_match_pydantic() -> None:
    assert TARGET.read_text(encoding="utf-8") == render_contracts()
