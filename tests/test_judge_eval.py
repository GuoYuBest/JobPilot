"""用模拟 CLI 和真实的 LangSmith 离线回放验证开放题评审。"""

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
from langsmith import Client

from backend.config import DevelopmentSettings
from workbench.evaluation.judge_eval import evaluate_judge
from workbench.evaluation.quiz_models import Question, Result, Run, score_answer
from workbench.models.codex_workspace import CHILD_MARKER


@pytest.fixture(autouse=True)
def settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CHILD_MARKER, raising=False)
    monkeypatch.setattr(
        "workbench.evaluation.judge_eval.get_development_settings",
        lambda: DevelopmentSettings(
            enabled=True, judge_model="review-only", role_model="not-judge", timeout_seconds=23
        ),
    )


def _row(index: int, *, exact: bool = False, length: int = 0) -> Result:
    item = Question(
        id=f"private-id-{index}",
        question=f"私有定式题{index}" if exact else f"整理文件要求{index}，明确禁止修改接口。",
        answer="保持接口不变",
        keywords=[] if exact else ["不改接口|保持接口不变"],
        source="私有来源",
        category="私有分类",
    )
    actual = "私有标签" if exact else "原回答" + "甲" * length + "：接口保持原状。"
    score, missing = score_answer(item, actual)
    return Result(
        **item.model_dump(),
        actual=actual,
        score=score,
        missing=missing,
        passed=score == 1,
        elapsed_ms=12,
    )


def _run(*items: Result) -> Run:
    return Run(
        id="private-id",
        model="hidden-model",
        bank_id="old",
        bank_name="测试快照",
        revision=6,
        sdk_version="fixture",
        prompt_version=2,
        elapsed_ms=123,
        started="2026-12-17T00:00:00+00:00",
        results=list(items),
    )


def _mark(index: int = 1, **changes: object) -> dict[str, object]:
    return dict({"index": index, "score": 1, "reason": "保留限制", "citation": 1}, **changes)


def test_isolated_codex_batch_and_local_sdk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("OPENAI_API_KEY", "private-test")
    monkeypatch.setenv("CODEX_THREAD_ID", "private-thread")
    monkeypatch.setattr("workbench.models.codex_judge.gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr("workbench.models.codex_judge.resolve_codex_cli", lambda _: "codex.exe")
    run = _run(_row(0, exact=True), *[_row(i) for i in range(1, 12)])
    original = run.model_dump()
    calls = []

    def simulate(command: list[str], **options: Any) -> None:
        text = options["input"].decode()
        for forbidden in ("私有", "private-id", "hidden-model", "not-judge"):
            assert forbidden not in text
        assert "原回答" in text and "保持接口不变" in text
        assert command[-1] == "-" and command[command.index("--model") + 1] == "review-only"
        assert [arg for arg in command if arg.startswith("model_reasoning_effort=")] == [
            'model_reasoning_effort="low"'
        ]
        assert {
            "--ephemeral",
            "--ignore-user-config",
            "read-only",
            "shell_tool",
            "view_image",
            "apps",
            "hooks",
            "multi_agent",
            "memories",
            "image_generation",
            "computer_use",
            "browser_use",
            "plugins",
            "browser_use_external",
            "mcp_servers={}",
            'web_search="disabled"',
        } <= set(command)
        assert not options["shell"] and options["check"] and options["timeout"] == 23
        env = options["env"]
        assert (
            env[CHILD_MARKER] == "1"
            and "OPENAI_API_KEY" not in env
            and "CODEX_THREAD_ID" not in env
        )
        folder = Path(options["cwd"])
        assert folder.parent.parent == tmp_path
        schema = Path(command[command.index("--output-schema") + 1])
        assert json.loads(schema.read_text("utf-8"))["additionalProperties"] is False
        assert list(folder.iterdir()) == [schema]
        data = json.loads(text.split("待评数据\n", 1)[1])
        assert all(
            set(q) == {"index", "question", "reference", "criteria", "candidate"} for q in data
        )
        calls.append(len(data))
        reply = Path(command[command.index("--output-last-message") + 1])
        assert reply.parent == folder
        reply.write_text(
            json.dumps({"grades": [_mark(q["index"]) for q in reversed(data)]}), "utf-8"
        )
        options["stdout"].write(b'{"type":"turn.completed","usage":{}}\n')

    progress: list[int] = []
    with (
        patch("subprocess.run", side_effect=simulate),
        patch("requests.sessions.Session.send", side_effect=AssertionError("upload")) as sent,
        patch("socket.socket.connect", side_effect=AssertionError("TCP")) as tcp,
    ):
        report = evaluate_judge(run, progress.append)
        sent.assert_not_called()
        tcp.assert_not_called()
    assert calls == [10, 1] and progress == [10, 11] and not list(tmp_path.rglob("*.json"))
    assert report.model == "review-only" and report.version == 1
    assert [m.id for m in report.results] == [q.id for q in run.results[1:]]
    assert all(m.score == 1 and m.evidence == "原回答：接口保持原状。" for m in report.results)
    assert run.model_dump() == original and "原回答" not in caplog.text


@pytest.mark.parametrize(
    "grades",
    [
        [],
        [_mark(2)],
        [_mark(), _mark()],
        [_mark(citation=0)],
        [_mark(citation=2)],
        [_mark(index=True)],
        [_mark(score=True)],
        [_mark(score=0.8)],
        [_mark(reason="")],
        [_mark(reason="only english")],
        [_mark(tool="unexpected")],
    ],
)
def test_missing_wrong_or_ambiguous_marks_are_rejected(grades: list[dict[str, object]]) -> None:
    progress = Mock()
    with (
        patch(
            "workbench.evaluation.judge_eval.request_judgment",
            return_value=json.dumps({"grades": grades}),
        ) as cli,
        patch.object(Client, "evaluate") as sdk,
        pytest.raises(ValueError),
    ):
        evaluate_judge(_run(_row(1)), progress)
    assert cli.call_count == 1
    progress.assert_not_called()
    sdk.assert_not_called()


@pytest.mark.parametrize("event", ["turn.failed", "error", "tool", "incomplete", "timeout"])
def test_abnormal_exit_never_reuses_reply(event: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("workbench.models.codex_judge.resolve_codex_cli", lambda _: "codex.exe")

    def simulate(command: list[str], **options: Any) -> None:
        Path(command[-2]).write_text(json.dumps({"grades": [_mark()]}), encoding="utf-8")
        if event == "timeout":
            raise subprocess.TimeoutExpired("private-command", 1)
        if event == "tool":
            options["stdout"].write(
                b'{"type":"item.completed","item":{"type":"command_execution"}}\n'
            )
        elif event == "turn.failed":
            options["stdout"].write(b'{"type":"turn.failed"}\n')
        elif event == "error":
            options["stdout"].write(b'{"type":"error","message":"private-error"}\n')
        if event != "incomplete":
            options["stdout"].write(b'{"type":"turn.completed"}\n')

    with patch("subprocess.run", side_effect=simulate) as cli, pytest.raises(RuntimeError) as exc:
        evaluate_judge(_run(_row(1)), Mock())
    assert cli.call_count == 1 and "private-command" not in str(exc.value)


def test_no_open_rows_or_existing_grades_never_send() -> None:
    run = _run(_row(1))
    with patch(
        "workbench.evaluation.judge_eval.request_judgment",
        return_value=json.dumps({"grades": [_mark()]}),
    ):
        report = evaluate_judge(run, Mock())
    with patch("workbench.evaluation.judge_eval.request_judgment") as cli:
        for item in (_run(_row(0, exact=True)), run.model_copy(update={"judge": report})):
            with pytest.raises(ValueError):
                evaluate_judge(item, Mock())
    cli.assert_not_called()


def test_bounded_batches_and_excerpt_provenance() -> None:
    rows = [_row(1, length=11000), _row(2, length=11000)]
    payload = json.dumps({"grades": [_mark(citation=2, score=0.5)]})
    with patch("workbench.evaluation.judge_eval.request_judgment", return_value=payload) as cli:
        report = evaluate_judge(_run(*rows), Mock())
    assert cli.call_count == 2
    assert all(
        mark.evidence in row.actual and 0 < len(mark.evidence) <= 300 and mark.score == 0.5
        for mark, row in zip(report.results, rows, strict=True)
    )


def test_missing_sdk_receipt_stops_without_another_codex_call() -> None:
    with (
        patch(
            "workbench.evaluation.judge_eval.request_judgment",
            return_value=json.dumps({"grades": [_mark()]}),
        ) as cli,
        patch.object(Client, "evaluate", return_value=[]) as sdk,
        pytest.raises(ValueError, match="缺少结果"),
    ):
        evaluate_judge(_run(_row(1)), Mock())
    assert cli.call_count == 1
    assert (
        not sdk.call_args.kwargs["upload_runs"]
        and sdk.call_args.kwargs["disable_evaluator_tracing"]
    )
