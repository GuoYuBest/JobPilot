"""N17 用隔离任务核对审查指令和正式签收，审查判断由虚构回执给出。"""

import json
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_pilot_acceptance import _CHECK
from test_pilot_acceptance import items as items
from test_pilot_acceptance import multiple as multiple
from test_pilot_developer import _PATH
from test_pilot_developer import developer_project as developer_project
from test_pilot_repair import _STOP
from test_pilot_workflow import _call, _fake_tester, _retry_request

from workbench.workflow import entry, pilot_workflow
from workbench.workflow.pilot_developer import PilotDeveloperRun
from workbench.workflow.pilot_review import PilotReviewRun, find_pilot_review

_SCOPE = "须覆盖即时判断和恢复入口。外部扩展不在本轮范围内。"
_LIMIT = "A1,A2 | 外部扩展明确提示未覆盖，两个必查入口均已逐行核对正常和异常断言"
_IDEA = "A1,A2 | 两个入口均已验证，仅建议调整提示顺序以便定位"
_DEFECTS = json.dumps(
    [
        {"path": _PATH, "summary": "第3行标为建议的同名调用误判会漏掉必查恢复入口"},
        {"path": _PATH, "summary": "第5行把必查缺项当作限制，会错误放行异常调用"},
    ],
    ensure_ascii=False,
    separators=(",", ":"),
)


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        pytest.param({"status": "passed", "summary": _LIMIT}, "review_passed", id="known-limit"),
        pytest.param({"status": "passed", "summary": _IDEA}, "review_passed", id="suggestion"),
        pytest.param({"status": "defects", "summary": _DEFECTS}, "stopped", id="required-caller"),
        pytest.param(
            {"status": "blocked", "summary": "evidence_unavailable"},
            "review_blocked",
            id="missing-proof",
        ),
        pytest.param(
            {"status": "passed", "summary": "A1 | 恢复入口按限制处理"},
            "review_blocked",
            id="missing-criterion",
        ),
        pytest.param(
            {"status": "passed", "summary": _IDEA, "grade": "suggestion"},
            "review_unknown",
            id="extra-grade",
        ),
    ],
)
def test_review_guidance_preserves_formal_outcomes(
    multiple: PilotDeveloperRun,
    developer_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    report: dict[str, str],
    expected: str,
) -> None:
    def review(
        task_id: str,
        *,
        run: PilotReviewRun,
        stage: str,
        message: str,
        on_started: Callable[[], None],
        **_: object,
    ) -> str:
        assert stage == "reviewer" and task_id == multiple.task_id
        instructions, scope = message.split("本轮已批准的目标与验收范围：\n")
        assert scope.startswith(_SCOPE)
        assert "A1 核对正常调用 -> fixed" in scope and "A2 核对异常调用 -> fixed" in scope
        assert "按原承诺与证据判断。核对实际断言和观察值" in instructions
        assert "合法样例通过且错误样例在预定业务断言失败才算检出" in instructions
        assert "超时、环境失败或错位失败均未验证" in instructions
        assert "报 defects，即使标为建议或限制也不得降级" in instructions
        assert "缺关键证据不得通过，按实情报 blocked，不为业务分歧伪造技术原因" in instructions
        assert "事前声明在范围外、可安全识别且有证据证明不影响承诺" in instructions
        assert "不影响要求、正确性、授权和必要证据的改进可另记收益，不强制返修" in instructions
        assert "全部核实且无阻塞才报 passed" in instructions
        on_started()
        if report.get("summary") == _LIMIT and reviewer.call_count == 1:
            return json.dumps(
                run.model_dump() | {"status": "blocked", "summary": "output_truncated"}
            )
        return json.dumps(run.model_dump() | report)

    pilot, reviewer = Mock(return_value=_STOP), Mock(side_effect=review)
    monkeypatch.setattr(entry, "_invoke_pilot", pilot)
    monkeypatch.setattr(pilot_workflow, "preflight_pilot_tester", lambda: True)
    monkeypatch.setattr(pilot_workflow, "run_pilot_native_role", reviewer)
    tester = _fake_tester(monkeypatch, developer_project)
    result = _call(multiple, checks=[_CHECK], review_scope=_SCOPE)
    if report.get("summary") == _LIMIT:
        first = find_pilot_review(multiple.task_id)
        assert first is not None and first.block_reason == "output_truncated"
        result = _call(
            multiple, checks=[_CHECK], review_scope=_SCOPE, review_retry=_retry_request(first.run)
        )
        assert result["review"]["retry_of"] == first.run.call_id
        assert find_pilot_review(multiple.task_id, call_id=first.run.call_id) == first
        assert reviewer.call_count == 2
    else:
        reviewer.assert_called_once()
    tester.assert_called_once()
    assert result["status"] == expected
    saved = find_pilot_review(multiple.task_id)
    assert saved is not None
    if expected == "stopped":
        assert saved.state == "defects" and saved.defect is not None
        assert saved.defect.diagnosis == _DEFECTS
        pilot.assert_called_once()
    else:
        pilot.assert_not_called()
        assert saved.defect is None
        if expected == "review_blocked":
            assert saved.state == "blocked" and saved.block_reason == "evidence_unavailable"
        elif expected == "review_unknown":
            assert saved.state == "started"
        else:
            assert saved.state == "passed"
