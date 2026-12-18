"""GP-001 与 GP-002 的单侧、双侧报告只消费模拟回执。"""

import json
from pathlib import Path

import pytest

from workbench.evaluation.gp_report import write_report, write_workbench_report

_STAGE = {
    "role": "backend_developer",
    "phase": "task",
    "responses": 2,
    "tools": 1,
    "elapsed_ms": 10.25,
    "input_tokens": 100,
    "cached_input_tokens": 75,
    "output_tokens": 20,
}
_RECEIPT = {
    "side": "gemma",
    "model": "local",
    "request_id": "a" * 32,
    "status": "resolved",
    "reason": "完成",
    "elapsed_ms": 80,
    "input_tokens": 200,
    "output_tokens": 40,
    "stages": [_STAGE, _STAGE],
}
_DIRECT = {
    **_RECEIPT,
    "side": "direct",
    "model": "remote",
    "request_id": None,
    "elapsed_ms": 100,
    "input_tokens": 100,
    "output_tokens": 20,
    "stages": [dict(_STAGE, role="direct", phase="direct")],
}


def _save(path: Path, value: object) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


@pytest.fixture
def workbench_folder(tmp_path: Path) -> Path:
    _save(tmp_path / "baseline.json", {"new": False, "old": True})
    (tmp_path / "gemma").mkdir()
    _save(tmp_path / "gemma/checks.json", {"old": True, "new": True})
    _save(tmp_path / "gemma/receipt.json", dict(_RECEIPT, task_id="GP-002"))
    return tmp_path


@pytest.fixture
def folder(workbench_folder: Path) -> Path:
    _save(workbench_folder / "gemma/receipt.json", _RECEIPT)
    (workbench_folder / "direct").mkdir()
    _save(workbench_folder / "direct/checks.json", {"old": True, "new": True})
    _save(workbench_folder / "direct/receipt.json", _DIRECT)
    return workbench_folder


def _report(folder: Path) -> str:
    path = write_report(folder, base="abc123", title="模拟", requirement="验证模型")
    assert path == folder / "report.md"
    return path.read_text(encoding="utf-8")


def test_report_compares_by_check_name_and_combines_role_phases(folder: Path) -> None:
    _save(folder / "gemma/checks.json", {"old": False, "new": True})
    _save(
        folder / "gemma/receipt.json",
        {
            **_RECEIPT,
            "status": "unresolved",
            "reason": "回归失败",
            "stages": [
                _STAGE,
                dict(
                    _STAGE,
                    phase="repair",
                    input_tokens=0,
                    cached_input_tokens=0,
                    output_tokens=0,
                    responses=0,
                    tools=0,
                ),
                _STAGE,
            ],
        },
    )
    report = _report(folder)
    for row in (
        "基线提交 abc123",
        "模型 | local | remote",
        "状态 | 未解决 | 已解决",
        "修复通过 | 1/1 | 1/1",
        "回归通过 | 0/1 | 1/1",
        "修复 · new | 通过 | 通过",
        "回归 · old | 失败 | 通过",
        "后端开发 | 执行 | 2 | 20.5 | 4 | 2 | 200 | 150 | 40",
        "后端开发 | 返修 | 1",
        "耗时（ms） | 80 | 100 | —",
        "响应次数 | 4 | 2 | —",
        "工具次数 | 2 | 1 | —",
        "总 Token | 240 | 120 | —",
        "分词器",
        "工具协议",
        "统计显著性",
    ):
        assert row in report
    assert "http://127.0.0.1:8765/#request=" + "a" * 32 in report
    assert report.count("#request=") == 1
    assert "工作台协作诊断" not in report


def test_missing_checks_and_unknown_usage_are_not_success_or_zero(folder: Path) -> None:
    for model in ("gemma", "direct"):
        (folder / model / "checks.json").unlink()
    _save(
        folder / "gemma/receipt.json",
        {
            **_RECEIPT,
            "status": "blocked",
            "reason": "需确认 |\n[跳转](x)<tag>",
            "request_id": "bad](link)",
            "output_tokens": None,
            "stages": [_STAGE, dict(_STAGE, cached_input_tokens=None, tools=None)],
        },
    )
    _save(
        folder / "direct/receipt.json",
        {**_RECEIPT, "side": "direct", "request_id": None, "elapsed_ms": 0, "stages": []},
    )
    report = _report(folder)
    assert "状态 | 阻塞 | 未判分" in report and "已解决" not in report
    assert "修复通过 | 未判分 | 未判分" in report
    assert "其中缓存 | — | — | —" in report and "工具次数 | — | — | —" in report
    assert "总 Token | — | 240 | —" in report and "耗时（ms） | 80 | 0 | —" in report
    assert "无阶段记录" in report and "bad](link)" not in report
    assert r"需确认 \| \[跳转\](x)&lt;tag&gt;" in report


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("baseline.json", {"old": True}),
        ("gemma/receipt.json", dict(_RECEIPT, side="direct", request_id=None)),
        ("gemma/checks.json", {"old": True, "new": 1}),
        ("direct/checks.json", {"old": True}),
        ("gemma/checks.json", {"old": True, "new": False}),
        ("gemma/receipt.json", dict(_RECEIPT, elapsed_ms=-1)),
        ("gemma/receipt.json", dict(_RECEIPT, stages=[dict(_STAGE, cached_input_tokens=101)])),
    ],
)
def test_invalid_evidence_is_rejected(folder: Path, path: str, value: object) -> None:
    _save(folder / path, value)
    with pytest.raises(ValueError):
        _report(folder)
    assert not (folder / "report.md").exists()


def test_only_completed_pairs_show_ratios(folder: Path) -> None:
    assert "总 Token | 240 | 120 | 200.0%" in _report(folder)
    _save(folder / "gemma/receipt.json", dict(_RECEIPT, request_id=None))
    with pytest.raises(ValueError):
        _report(folder)


def _workbench_report(folder: Path) -> str:
    path = write_workbench_report(folder, base="abc123", title="模拟", requirement="修改版本校验")
    assert path == folder / "report.md"
    return path.read_text(encoding="utf-8")


def test_workbench_report_needs_only_gemma(workbench_folder: Path) -> None:
    report = _workbench_report(workbench_folder)
    for row in (
        "# GP-002 · 模拟",
        "基线提交 abc123",
        "修改版本校验",
        "| 项目 | 工作台 Gemma |",
        "| 模型 | local |",
        "| 状态 | 已解决 |",
        "修复通过 | 1/1",
        "回归通过 | 1/1",
        "修复 · new | 通过",
        "回归 · old | 通过",
        "http://127.0.0.1:8765/#request=" + "a" * 32,
        "耗时（ms） | 80",
        "响应次数 | 4",
        "工具次数 | 2",
        "总 Token | 240",
        "后端开发 | 执行 | 2 | 20.5 | 4 | 2 | 200 | 150 | 40",
        "调用方",
        "测试夹具",
        "`sdk_version` 修改前后的单行声明",
        "测试数据和预期",
        "定向替换",
        "组装 pytest",
        "开发测试首次覆盖问题数 | —",
        "工作台返修轮数 | —",
    ):
        assert row in report
    assert "Codex" not in report and "直连" not in report and "%" not in report
    assert "空白断言修正次数" not in report


@pytest.mark.parametrize("fixes", [0, 2])
def test_padding_assistance_is_disclosed_and_disables_ratios(
    workbench_folder: Path, fixes: int
) -> None:
    diagnostics = dict(developer_padding_fixes=fixes, tester_padding_fixes=0)
    _save(
        workbench_folder / "gemma/receipt.json",
        dict(_RECEIPT, task_id="GP-002", diagnostics=diagnostics),
    )
    report = _workbench_report(workbench_folder)
    assert "Codex 编写的本地空白断言辅助规则" in report
    assert "不计为 Gemma 独立完成" in report and "无远端调用" in report
    assert f"空白断言修正次数 · 开发 | {fixes}" in report
    assert "空白断言修正次数 · 独立测试 | 0" in report
    direct = workbench_folder / "direct"
    direct.mkdir()
    _save(direct / "receipt.json", dict(_DIRECT, task_id="GP-002"))
    _save(direct / "checks.json", {"old": True, "new": True})
    report = _workbench_report(workbench_folder)
    assert "总 Token | 240 | 120 | —" in report and "%" not in report


def test_collaboration_diagnostics_are_separate_from_hidden_checks(workbench_folder: Path) -> None:
    diagnostics = dict(
        manager_files=1,
        developer_files=4,
        first_gaps=2,
        final_gaps=0,
        independent_cases=11,
        review_limit=True,
        review_duplicate=False,
        review_clean=None,
    )
    _save(
        workbench_folder / "gemma/receipt.json",
        dict(_RECEIPT, task_id="GP-002", diagnostics=diagnostics, repair_rounds=1),
    )
    report = _workbench_report(workbench_folder)
    for row in (
        "状态 | 已解决",
        "## 工作台协作诊断",
        "项目经理选取文件数 | 1",
        "后端开发选取文件数 | 4",
        "开发测试首次覆盖问题数 | 2",
        "开发测试最终覆盖问题数 | 0",
        "独立设计并通过的用例数 | 11",
        "审查判断 · 上限错误 | 正确",
        "审查判断 · 边界重复且漏测 | 错误",
        "审查判断 · 无缺陷对照 | —",
        "工作台返修轮数 | 1",
    ):
        assert row in report


@pytest.mark.parametrize(
    "data",
    [
        {"manager_files": 0},
        {"developer_files": 5},
        {"first_gaps": -1},
        {"independent_cases": True},
        {"review_limit": 1},
        {"review_duplicate": "false"},
        {"raw": "不得记录原文"},
    ],
)
def test_invalid_diagnostics_rejected(workbench_folder: Path, data: dict[str, object]) -> None:
    _save(
        workbench_folder / "gemma/receipt.json",
        dict(_RECEIPT, task_id="GP-002", diagnostics=data),
    )
    with pytest.raises(ValueError):
        _workbench_report(workbench_folder)
    assert not (workbench_folder / "report.md").exists()


def test_workbench_report_blocked_without_usage(workbench_folder: Path) -> None:
    (workbench_folder / "gemma/checks.json").unlink()
    _save(
        workbench_folder / "gemma/receipt.json",
        dict(
            _RECEIPT,
            task_id="GP-002",
            status="blocked",
            reason="待确认",
            request_id=None,
            elapsed_ms=None,
            input_tokens=None,
            output_tokens=None,
            stages=[],
        ),
    )
    report = _workbench_report(workbench_folder)
    assert "状态 | 阻塞" in report and "修复通过 | 未判分" in report
    assert "耗时（ms） | —" in report and "总 Token | —" in report and "无阶段记录" in report


@pytest.mark.parametrize("fault", ["wrong_side", "missing_id", "wrong_checks"])
def test_workbench_report_rejects_invalid_evidence(workbench_folder: Path, fault: str) -> None:
    if fault == "wrong_checks":
        _save(workbench_folder / "gemma/checks.json", {"other": True})
    else:
        side = "direct" if fault == "wrong_side" else "gemma"
        _save(
            workbench_folder / "gemma/receipt.json",
            dict(_RECEIPT, task_id="GP-002", side=side, request_id=None),
        )
    with pytest.raises(ValueError):
        _workbench_report(workbench_folder)
    assert not (workbench_folder / "report.md").exists()


def test_reject_foreign_or_contradictory_engineering(folder: Path) -> None:
    data = dict(_RECEIPT, engineering={})
    _save(folder / "gemma/receipt.json", data)
    with pytest.raises(ValueError, match="仅适用于 GP-002"):
        write_report(folder, base="a" * 40, title="字段", requirement="修改")
    _save(folder / "gemma/receipt.json", dict(data, task_id="GP-002"))
    with pytest.raises(ValueError, match="工程计量"):
        write_workbench_report(folder, base="a" * 40, title="字段", requirement="修改")


def test_wrong_case_cannot_be_reported(folder: Path) -> None:
    with pytest.raises(ValueError, match="评测题号"):
        _workbench_report(folder)


def test_gp002_adds_direct_comparison_to_workbench_report(workbench_folder: Path) -> None:
    assert "Codex" not in _workbench_report(workbench_folder)
    direct = workbench_folder / "direct"
    direct.mkdir()
    _save(direct / "receipt.json", dict(_DIRECT, task_id="GP-002"))
    _save(direct / "checks.json", {"old": True, "new": True})
    report = _workbench_report(workbench_folder)
    for text in (
        "# GP-002",
        "| 项目 | 工作台 Gemma | Codex 直连 |",
        "| 模型 | local | remote |",
        "修复通过 | 1/1 | 1/1",
        "回归通过 | 1/1 | 1/1",
        "总 Token | 240 | 120 | 200.0%",
        "## Codex 直连 角色阶段明细",
        "从白名单选取文件",
        "定向替换原上限数字",
        "独立设计并执行用例",
        "sdk_version",
    ):
        assert text in report
    assert report.count("#request=") == 1
    assert all(s not in report for s in ("GP-001", "只评测工作台", "编写字段声明", "字段插入位置"))
    _save(direct / "receipt.json", dict(_DIRECT, task_id="GP-002", status="unresolved"))
    _save(direct / "checks.json", {"old": True, "new": False})
    report = _workbench_report(workbench_folder)
    assert "修复通过 | 1/1 | 0/1" in report and "总 Token | 240 | 120 | —" in report


@pytest.mark.parametrize(
    "fault",
    ["empty", "pending", "wrong_task", "missing_id", "no_checks", "wrong_side", "diagnostics"],
)
def test_gp002_rejects_incomplete_or_mismatched_direct(workbench_folder: Path, fault: str) -> None:
    previous = _workbench_report(workbench_folder)
    direct = workbench_folder / "direct"
    direct.mkdir()
    data = dict(_DIRECT, task_id="GP-002")
    if fault == "wrong_task":
        data["task_id"] = "GP-001"
    elif fault == "missing_id":
        data.pop("task_id")
    elif fault == "wrong_side":
        data["side"] = "gemma"
    elif fault == "pending":
        data["status"] = "pending"
    elif fault == "diagnostics":
        data["diagnostics"] = {"manager_files": 2}
    if fault != "empty":
        _save(direct / "receipt.json", data)
    if fault in ("wrong_task", "missing_id", "wrong_side", "diagnostics"):
        _save(direct / "checks.json", {"old": True, "new": True})
    with pytest.raises(ValueError):
        _workbench_report(workbench_folder)
    assert (workbench_folder / "report.md").read_text(encoding="utf-8") == previous
