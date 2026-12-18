"""GP-001 离线报告只消费模拟回执。"""

import json
from pathlib import Path

import pytest

from workbench.evaluation.gp_report import write_report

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


def _save(path: Path, value: object) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    _save(tmp_path / "baseline.json", {"new": False, "old": True})
    for model in ("gemma", "direct"):
        (tmp_path / model).mkdir()
        _save(tmp_path / model / "checks.json", {"old": True, "new": True})
    _save(tmp_path / "gemma/receipt.json", _RECEIPT)
    _save(
        tmp_path / "direct/receipt.json",
        {
            **_RECEIPT,
            "side": "direct",
            "model": "remote",
            "request_id": None,
            "elapsed_ms": 100,
            "input_tokens": 100,
            "output_tokens": 20,
            "stages": [_STAGE],
        },
    )
    return tmp_path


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
