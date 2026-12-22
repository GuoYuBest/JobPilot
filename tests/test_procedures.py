"""只用临时错误库核对按信号归类、撤回及学习实验隔离。"""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import test_capture_desktop as desk
from test_capture_desktop import model as model
from test_issue_store import _EVENT, _case
from test_issue_store import database as database
from test_swe_api import _benefit_round

from workbench.evaluation import issue_store, swe_eval, swe_trial
from workbench.evaluation.issue_records import Finding, Timeline
from workbench.evaluation.swe_dataset import TASKS
from workbench.evaluation.trial_metrics import TrialMetrics
from workbench.knowledge import procedures, search, sources, trial, usage
from workbench.monitor.backend.swe_api import SweReport, attach_assistance


def _failure() -> Timeline:
    event = _EVENT.model_copy(
        update={
            "event": "tool.failed",
            "tool": "verify_python",
            "reason": "代码检查未通过",
            "agent_call_id": "a" * 32,
            "item_id": "private-item",
            "role": "backend_developer",
            "phase": "task",
        }
    )
    return Timeline(
        events=(event, event), findings=(Finding(source="failure", message="private-answer"),)
    )


@pytest.mark.parametrize(
    ("query", "title", "limit"),
    [
        ("Gemma 选材无响应", "Gemma 选材无响应时核验实际推理", "根因待核实"),
        ("畸形监测链接误入普通搜索", "畸形监测链接误入普通搜索时的回归检查", "修复结论待核实"),
        ("返修工具完成但回执被拒", "返修工具完成但回执被拒时核对签收证据", "未通过的原因待核实"),
    ],
)
def test_reviewed_diagnostic_guides_are_searchable(query: str, title: str, limit: str) -> None:
    with (
        patch.object(sources, "catalog", sources._guides),
        patch.object(search, "_vectors", return_value={}),
        patch.object(usage, "votes", return_value={}),
    ):
        result = search.read(query)
    assert result.skipped == 0
    hit = result.items[0]
    assert (hit.title, hit.origin, hit.revision) == (title, "guide", "0964578")
    assert limit in hit.limits


def test_activate_and_withdraw_without_prompt_or_answer(database: Path) -> None:
    with pytest.raises(ValueError):
        procedures.freeze_methods()
    item = _case(result="error", task_status="failed", timeline=_failure(), patch_sha256=None)
    issue_store.save_case(item)
    assert procedures.freeze_methods() == ["K11"]
    assert procedures.evaluation_counts() == ({"K11": 1}, 0)
    entries, skipped = sources.catalog()
    assert skipped == 0
    (row,) = [e for e in entries if e.origin == "procedure"]
    assert "private" not in row.model_dump_json() and item.case not in row.text
    assert "verify_python" in row.text
    assert trial._retrieve("新增独立测试并离线验证", ["K11"]) == "K11"
    assert trial._retrieve("查询一份无关资料", ["K11"]) is None
    assert trial._retrieve("批量读取参数不正确", ["K12"]) == "K12"
    assert trial._retrieve("批量读取参数不正确", ["K11"]) is None
    assert trial._retrieve("批量读取参数不正确") not in ("K11", "K12")
    issue_store.decide(item.request_id, "dismiss")
    with pytest.raises(ValueError):
        procedures.freeze_methods()
    assert not any(e.origin == "procedure" for e in sources.catalog()[0])


@pytest.mark.parametrize(
    "change",
    [
        {"role": "test_engineer"},
        {"phase": "review"},
        {"agent_call_id": None},
        {"item_id": None},
        {"tool": "other"},
        {"reason": "private-answer"},
        {"event": "tool.completed"},
    ],
)
def test_untrusted_and_missing_signals(database: Path, change: dict[str, str | None]) -> None:
    event = _failure().events[0].model_copy(update=change)
    issue_store.save_case(_case(timeline=Timeline(events=(event,)), result="resolved"))
    assert procedures.evaluation_counts() == ({}, 0)


def test_unfinished_or_broken_evidence(database: Path) -> None:
    item = _case(timeline=_failure())
    with patch.object(
        issue_store,
        "list_cases",
        return_value=[
            (item, "keep"),
            (item.model_copy(update={"result": "error", "task_status": "unconfirmed"}), "keep"),
            (
                item.model_copy(
                    update={
                        "result": "resolved",
                        "timeline": _failure().model_copy(update={"gaps": ("missing_end",)}),
                    }
                ),
                "pending",
            ),
        ],
    ):
        assert procedures.evaluation_counts() == ({}, 0)
    with patch.object(issue_store, "list_cases", side_effect=OSError):
        assert procedures.evaluation_counts() == ({}, 1)
        with pytest.raises(ValueError):
            procedures.freeze_methods()


def test_desktop_category_only(model: Mock, database: Path) -> None:
    body = {"task": "修复模拟读取", "real_task": True}
    text = {"stage": "development", "message": "private-message verify_python 代码检查未通过"}
    desk._call("report", body | {"errors": [text]})
    assert not any(e.origin == "procedure" for e in sources.catalog()[0])
    desk._call(
        "report",
        body | {"task": "修复其他读取", "errors": [text | {"category": "other"}]},
        deny=True,
    )
    desk._call(
        "report", body | {"task": "修复文件读取", "errors": [text | {"category": "batch_read"}]}
    )
    (entry,) = [e for e in sources.catalog()[0] if e.origin == "procedure"]
    assert "read_batch" in entry.text and "private" not in entry.model_dump_json()
    assert not model.called
    # 日常报告不能开启隔离实验。
    with pytest.raises(ValueError):
        procedures.freeze_methods()


def test_learning_mode_requires_rag_and_new_platform(tmp_path: Path) -> None:
    with (
        patch(
            "sys.argv",
            [
                "swe",
                "run",
                "swe-demo",
                "--case",
                "JP-005",
                "--arm",
                "platform",
                "--runtime-policy",
                "--rag-learning",
                "--execute",
            ],
        ),
        pytest.raises(SystemExit) as exc,
    ):
        swe_eval.main()
    assert exc.value.code == 2
    with patch.object(swe_trial, "base_commit", return_value="a" * 40):
        options: list[tuple[swe_trial.Arm, bool]] = [("platform", False), ("direct", True)]
        for arm, rag in options:
            with pytest.raises(ValueError):
                swe_trial.attempt(
                    TASKS[-1],
                    "a" * 40,
                    "gpt-test",
                    arm,
                    tmp_path / "example",
                    runtime_policy=True,
                    rag=rag,
                    rag_learning=True,
                )
    assert not (tmp_path / "example").exists()


def test_archive_keeps_experiment_identity_without_metrics(tmp_path: Path) -> None:
    report = _benefit_round(
        tmp_path, "swe-learning", exclusive=True, total=500, tools=[("file_read", 100)]
    )
    side = report.cases[0].platform
    assert side
    side.rag_learning = True
    path = tmp_path / report.id / "JP-001-platform/metrics.json"
    metrics = TrialMetrics.model_validate_json(path.read_bytes())
    attach_assistance([report], tmp_path)
    assert side.rag_learning and side.rag_assist is None
    direct = report.model_dump()
    direct["cases"][0]["direct"] = side.model_dump()
    with pytest.raises(ValueError):
        SweReport.model_validate(direct)
    metrics.conditions.rag_methods = ["K11"]
    metrics.conditions.rag = trial.knowledge_version(["K11"])
    path.write_text(metrics.model_dump_json(), encoding="utf8")
    attach_assistance([report], tmp_path)
    assert side.gemma_assist and side.gemma_assist.comparison is None
    assert side.model_dump()["rag_assist"]["status"] == "unavailable"
    with pytest.raises(ValueError):
        trial.knowledge_version(["K11", "K11"])
