"""GP 题目的材料隔离与判分边界，模拟历史仓库和判分结果。"""

import io
from dataclasses import replace
from unittest.mock import patch
from zipfile import ZipFile

import pytest

from workbench.evaluation import gp_case
from workbench.evaluation.gp_case import (
    GP_HIDDEN,
    GP_LIMIT_HIDDEN,
    GP_LIMIT_REFERENCE,
    GP_LIMIT_TASK,
    GP_REFERENCE,
    GP_TASK,
    calibrate_gp,
    gp_checks,
    gp_materials,
)
from workbench.evaluation.swe_dataset import HIDDEN_CHECKS, TASKS, Task
from workbench.retrieval.query import can_discover


@pytest.mark.parametrize("task", [GP_TASK, GP_LIMIT_TASK])
def test_gp_case_is_separate_and_uses_the_public_workbench_layout(task: Task) -> None:
    hidden, reference = gp_materials(task)
    assert task not in TASKS and len(TASKS) == 5
    assert task.reference == TASKS[0].reference and hidden != HIDDEN_CHECKS
    assert task.production_paths == ("workbench/monitor/backend/quiz_models.py",)
    text = "\n".join((task.requirement, *task.production_paths))
    assert can_discover(text, with_paths=True)
    assert "先梳理" in task.prompt and "拆分" in task.prompt
    assert "执行测试" in task.prompt and "审查" in task.prompt
    assert "新增独立离线测试" in task.prompt
    assert all(
        value not in task.prompt
        for value in (task.reference, task.suite, hidden.name, reference.name)
    )
    assert f"class {task.suite}:" in hidden.read_text(encoding="utf8")


def test_questions_do_not_share_answers_or_grading_materials() -> None:
    assert GP_TASK.id == "GP-001" and GP_LIMIT_TASK.id == "GP-002"
    assert "note" in GP_TASK.prompt and "80" in GP_TASK.prompt
    assert "note" not in GP_LIMIT_TASK.prompt
    assert all(term in GP_LIMIT_TASK.prompt for term in ("sdk_version", "40", "64", "去首尾空白"))
    assert gp_materials(GP_TASK) == (GP_HIDDEN, GP_REFERENCE)
    assert gp_materials(GP_LIMIT_TASK) == (GP_LIMIT_HIDDEN, GP_LIMIT_REFERENCE)
    assert GP_HIDDEN != GP_LIMIT_HIDDEN and GP_REFERENCE != GP_LIMIT_REFERENCE
    assert "+    sdk_version:" in GP_LIMIT_REFERENCE.read_text(encoding="utf8")


@pytest.mark.parametrize(
    "task", [TASKS[0], replace(GP_LIMIT_TASK, requirement=GP_TASK.requirement)]
)
def test_other_or_altered_task_stops_before_grading(task: Task) -> None:
    with patch.object(gp_case, "base_commit") as base, pytest.raises(ValueError):
        calibrate_gp(task=task)
    base.assert_not_called()


def test_gp_checks_only_passes_the_candidate_to_the_frozen_base() -> None:
    with (
        patch.object(gp_case, "base_commit", return_value="frozen"),
        patch.object(gp_case, "checks", return_value={"one": False}) as check,
    ):
        assert gp_checks(b"candidate") == {"one": False}
    check.assert_called_once_with(GP_TASK, "frozen", b"candidate", hidden_checks=GP_HIDDEN)


def test_limit_case_calibrates_both_versions_with_its_own_materials() -> None:
    old = {"range": False, "required": True}
    with (
        patch.object(gp_case, "base_commit", return_value="frozen"),
        patch.object(gp_case, "_reference_patch", return_value=b"limit") as reference,
        patch.object(gp_case, "checks", side_effect=[old, dict.fromkeys(old, True)]) as checks,
    ):
        assert calibrate_gp(task=GP_LIMIT_TASK) == old
    reference.assert_called_once_with(GP_LIMIT_TASK)
    assert [call.args for call in checks.call_args_list] == [
        (GP_LIMIT_TASK, "frozen", b""),
        (GP_LIMIT_TASK, "frozen", b"limit"),
    ]
    assert all(call.kwargs == {"hidden_checks": GP_LIMIT_HIDDEN} for call in checks.call_args_list)


@pytest.mark.parametrize("task", [GP_TASK, GP_LIMIT_TASK])
@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_reference_patch_matches_archive_line_endings(newline: bytes, task: Task) -> None:
    archive = io.BytesIO()
    with ZipFile(archive, "w") as files:
        files.writestr("core/monitor/backend/quiz_models.py", b"old" + newline)
    with (
        patch.object(gp_case, "base_commit", return_value="frozen"),
        patch.object(gp_case, "command", return_value=archive.getvalue()),
    ):
        raw = gp_case._reference_patch(task)
    assert b"+++ b/core/monitor/backend/quiz_models.py\n" in raw
    assert (b"+    sdk_version:" in raw) == (task == GP_LIMIT_TASK)
    for line in raw.splitlines(keepends=True):
        if line.startswith((b" ", b"+ ", b"- ")):
            assert line.rstrip(b"\r\n") + newline == line


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ({}, {}),
        ({"a": True}, {"a": True}),
        ({"a": False}, {"a": True}),
        ({"a": True, "b": False}, {"a": True, "b": False}),
        ({"a": True, "b": False}, {"a": True, "c": True}),
    ],
)
def test_calibration_rejects_unusable_scores(old: dict[str, bool], new: dict[str, bool]) -> None:
    with (
        patch.object(gp_case, "_reference_patch", return_value=b"reference"),
        patch.object(gp_case, "gp_checks", side_effect=[old, new]),
        pytest.raises(ValueError, match="校准失败"),
    ):
        calibrate_gp()


def test_calibration_returns_baseline_not_reference_scores() -> None:
    old = {"fix": False, "retain": True}
    with (
        patch.object(gp_case, "_reference_patch", return_value=b"reference"),
        patch.object(gp_case, "gp_checks", side_effect=[old, dict.fromkeys(old, True)]) as check,
    ):
        assert calibrate_gp() == old
    assert [call.args for call in check.call_args_list] == [(), (b"reference",)]
