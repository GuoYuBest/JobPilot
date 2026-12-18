"""GP-001 的题面隔离与判分边界，模拟历史仓库和判分结果。"""

import io
from unittest.mock import patch
from zipfile import ZipFile

import pytest

from workbench.evaluation import gp_case
from workbench.evaluation.gp_case import GP_HIDDEN, GP_REFERENCE, GP_TASK, calibrate_gp, gp_checks
from workbench.evaluation.swe_dataset import HIDDEN_CHECKS, TASKS
from workbench.retrieval.query import can_discover


def test_gp_case_is_separate_and_uses_the_public_workbench_layout() -> None:
    assert GP_TASK.id == "GP-001" and GP_TASK not in TASKS and len(TASKS) == 5
    assert GP_TASK.reference == TASKS[0].reference and GP_HIDDEN != HIDDEN_CHECKS
    assert GP_TASK.production_paths == ("workbench/monitor/backend/quiz_models.py",)
    text = "\n".join((GP_TASK.requirement, *GP_TASK.production_paths))
    assert can_discover(text, with_paths=True)
    assert "note" in GP_TASK.prompt and "80" in GP_TASK.prompt
    assert "先梳理" in GP_TASK.prompt and "拆分" in GP_TASK.prompt
    assert "执行测试" in GP_TASK.prompt and "审查" in GP_TASK.prompt
    assert "新增独立离线测试" in GP_TASK.prompt
    assert all(
        value not in GP_TASK.prompt
        for value in (GP_TASK.reference, GP_TASK.suite, GP_HIDDEN.name, GP_REFERENCE.name)
    )
    assert f"class {GP_TASK.suite}:" in GP_HIDDEN.read_text(encoding="utf8")


def test_gp_checks_only_passes_the_candidate_to_the_frozen_base() -> None:
    with (
        patch.object(gp_case, "base_commit", return_value="frozen"),
        patch.object(gp_case, "checks", return_value={"one": False}) as check,
    ):
        assert gp_checks(b"candidate") == {"one": False}
    check.assert_called_once_with(GP_TASK, "frozen", b"candidate", hidden_checks=GP_HIDDEN)


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_reference_patch_matches_archive_line_endings(newline: bytes) -> None:
    archive = io.BytesIO()
    with ZipFile(archive, "w") as files:
        files.writestr("core/monitor/backend/quiz_models.py", b"old" + newline)
    with (
        patch.object(gp_case, "base_commit", return_value="frozen"),
        patch.object(gp_case, "command", return_value=archive.getvalue()),
    ):
        raw = gp_case._reference_patch()
    assert b"+++ b/core/monitor/backend/quiz_models.py\n" in raw
    for line in raw.splitlines(keepends=True):
        if line.startswith((b" ", b"+ ")):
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
