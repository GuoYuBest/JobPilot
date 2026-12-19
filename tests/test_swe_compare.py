"""仅用临时合成报告验证离线比较，不运行评测。"""

import json
import sys
from pathlib import Path

import pytest

from workbench.agents import Role
from workbench.evaluation import swe_compare
from workbench.evaluation.swe_dataset import TASKS
from workbench.evaluation.trial_metrics import RoleMetrics, TrialMetrics
from workbench.tools.tool_cache import ReadOverlap, ReadQuality, ReadRecovery, ReadStats
from workbench.workflow import task_store
from workbench.workflow.intent.dispatch import DispatchRun

_TASK = TASKS[0]


def _write(
    root: Path,
    key: str,
    inputs: int = 30,
    *,
    model: str = "fixture",
    digest: str = "d" * 64,
    is_measured: bool = True,
    is_resolved: bool = True,
    request_id: str | None = None,
    role: str = "backend_developer",
) -> None:
    folder = root / f"swe-{key}"
    folder.mkdir()
    usage = dict(responses=1, input_tokens=inputs, cached_input_tokens=12)
    stage = dict(usage, stage="mixed", elapsed_ms=10, output_tokens=3)
    call = dict(
        usage,
        role=role,
        first_elapsed_ms=10,
        first_input_tokens=inputs,
        first_cached_input_tokens=12,
        cache_write_input_tokens=None,
        prompt_chars=None,
        prefix_chars=None,
        repeated_chars=None,
    )
    tools = dict(total=1, search=0, read=1, edit=0, verify=0, other=0)
    result = dict(
        status="resolved" if is_resolved else "unresolved",
        elapsed_ms=12,
        input_tokens=inputs,
        output_tokens=3 if is_measured else None,
        fixed=int(is_resolved),
        retained=2,
        request_id=request_id or key * 32,
        reason="internal-private",
        stages=[stage] if is_measured else None,
        cache_calls=[call] if is_measured else None,
        tool_counts=tools if is_measured else None,
    )
    case = dict(
        id=_TASK.id,
        title=_TASK.title,
        requirement=_TASK.requirement,
        base="a" * 40,
        reference=_TASK.reference,
        red=1,
        green=2,
        direct=None,
        platform=result,
    )
    report = dict(
        id=folder.name, model=model, created="2026-01-01T00:00:00Z", version=1, cases=[case]
    )
    calibration = dict(digest=digest, baseline={_TASK.id: {"a": True, "b": True, "c": False}})
    (folder / "report.json").write_text(json.dumps(report), encoding="utf8")
    (folder / "calibration.json").write_text(json.dumps(calibration), encoding="utf8")


@pytest.fixture(autouse=True)
def _offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(swe_compare, "_OUTPUT", tmp_path)
    monkeypatch.setattr(task_store, "read_task_snapshot", lambda _: pytest.fail("不应读取任务库"))


def _invoke(monkeypatch: pytest.MonkeyPatch, args: str) -> None:
    monkeypatch.setattr(sys, "argv", ["compare", "--case", _TASK.id, "--group", *args.split()])
    swe_compare.main()


def test_compare_rounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path, "a")
    _write(tmp_path, "b", 34, is_resolved=False)
    _write(tmp_path, "c", 36)
    old = {p: p.read_bytes() for p in tmp_path.rglob("*.json")}
    _invoke(monkeypatch, "v1 swe-a swe-b --group v2 swe-c --weights 0.1 4 --prices 1 0.1 4")
    output = capsys.readouterr().out
    assert "v1（解决 1/2）" in output and "v2（解决 1/1）" in output
    assert "swe-b 修复 0/1，回归通过 2/2" in output
    assert "|总 Token|2|35.000|2.828|" in output
    assert "|未缓存输入|2|20.000|2.828|" in output
    assert "|折算输入 Token|2|33.200|2.828|" in output
    assert "|估算费用|2|0.0000332|" in output
    assert "|总 Token|1|39.000|—|" in output
    assert "单个样本不能判断稳定收益" in output
    assert "internal-private" not in output
    assert old == {p: p.read_bytes() for p in tmp_path.rglob("*.json")}


def test_unknown_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path, "a", is_measured=False)
    _invoke(monkeypatch, "old swe-a")
    output = capsys.readouterr().out
    for key in ("总 Token", "输出", "缓存输入", "未缓存输入", "模型响应", "模型调用", "工具调用"):
        assert f"|{key}|0|—|—|" in output
    assert "估算费用" not in output and "折算输入" not in output
    assert "搜读质量有记录 0/1" in output and "截断 0/" not in output
    assert "工具明细覆盖 0/1 轮，标准搜读请求覆盖 0/1 轮" in output
    assert "读取失败" not in output


def test_role_read_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for key in "ab":
        _write(tmp_path, key)
        folder = tmp_path / f"swe-{key}"
        dest = folder / f"{_TASK.id}-platform"
        dest.mkdir()
        archive = TrialMetrics.start(folder, _TASK.id, "standard", False)
        archive.request_id = key * 32
        archive.conditions.standard_tools = True
        if key == "b":
            (dest / "metrics.json").write_text(archive.model_dump_json(), encoding="utf8")
            continue
        data = archive.model_dump()
        data["read_requests"] = {
            "backend_developer": dict(
                tools={"inspect_code": 1, "read_batch": 1},
                selectors={"lines": 1, "file": 1},
                sources={"test": 1, "source": 1},
                errors={"invalid_arguments": 1},
                gaps={"batch": 1},
                truncated=1,
                empty=0,
            ),
        }
        (dest / "metrics.json").write_text(json.dumps(data), encoding="utf8")
        report = folder / "report.json"
        obj = json.loads(report.read_bytes())
        side = obj["cases"][0]["platform"]
        tool: dict[str, object] = dict(
            kind="dynamicToolCall",
            actions=[],
            elapsed_ms=None,
            timing=None,
            output_bytes=None,
            output_chars=None,
            estimated_tokens=None,
        )
        tools = [
            dict(tool, stages=["read", "search"], status="completed"),
            dict(tool, stages=["read"], status="failed"),
            dict(tool, stages=["read"], status="declined"),
            dict(tool, stages=["read"], status="unknown"),
            dict(tool, stages=["verify"], status="completed"),
        ]
        response = side["stages"][0].copy()
        response.pop("responses")
        side["tool_counts"].update(total=5, search=1, read=4, verify=1)
        side["tool_trace"] = [
            dict(role="backend_developer", responses=[dict(response, tools=tools)])
        ]
        report.write_text(json.dumps(obj), encoding="utf8")
    _invoke(monkeypatch, "v1 swe-a swe-b")
    output = capsys.readouterr().out
    assert "工具明细覆盖 1/2 轮，标准搜读请求覆盖 1/2 轮" in output
    assert "|backend_developer|5|1|4|1|1|1|1|1|1|" in output
    assert "backend_developer（1 轮）截断 1 次，空结果 0 次" in output
    assert "工具 inspect_code 1、read_batch 1" in output
    assert "选择器 file 1、lines 1" in output and "资料 source 1、test 1" in output
    assert "错误 invalid_arguments 1" in output and "截断段 batch 1" in output


def test_read_denominators(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path, "a")
    _write(tmp_path, "b")
    run = DispatchRun(
        role=Role.BACKEND_DEVELOPER,
        phase="task",
        task_id=1,
        model="fixture",
        effort="low",
        escalated=False,
        context_chars=11,
        reused_reads=0,
        eligible_reads=4,
        read_stats=ReadStats(cold=4),
        read_quality=ReadQuality(observed=4, truncated=1, repeated=1, complete=2),
        read_recovery=ReadRecovery(
            file=1,
            batch=1,
            search=0,
            line=0,
            original_chars=300,
            returned_chars=200,
            body_chars=450,
            repeated_chars=7,
            continuations=2,
            continued=2,
            retruncated=0,
            continuation_chars=100,
            estimated_tokens=25,
            opened=2,
            closed=1,
        ),
    )
    for key in ("a", "b"):
        folder = tmp_path / f"swe-{key}"
        archive = TrialMetrics.start(folder, _TASK.id, "standard", False)
        archive.request_id = key * 32
        if key == "a":
            archive.runs = [RoleMetrics.model_validate(run, from_attributes=True)]
            archive.intervals = ReadOverlap(lines=12, overlap=5, cross_role=3)
        dest = folder / f"{_TASK.id}-platform"
        dest.mkdir()
        (dest / "metrics.json").write_text(archive.model_dump_json(), encoding="utf8")
    _invoke(monkeypatch, "v1 swe-a swe-b")
    output = capsys.readouterr().out
    assert "显式行区间有记录 1/2 轮，完整返回 12 行，重复 5 行，其中跨角色 3 行" in output
    assert "搜读质量有记录 1/2" in output and "续读明细有记录 1/2" in output
    assert "截断 1/4（25.00%）" in output and "续读成功 2/2（100.00%）" in output
    assert "单段 1、批次 1" in output and "返回 200/300 字符" in output
    assert "未补齐 1 个区间" in output and "约 25 Token" in output
    assert "backend_developer 单段 1、批次 1、检索 0、超长行 0，续读 2/2" in output
    assert "签发后首批搜读有记录 0/2 个编号" in output and "无后续搜读" not in output
    assert "CLI 确认下发" not in output
    tracked = DispatchRun.model_validate(
        dict(
            run.model_dump(),
            read_followup=dict(
                confirmed=1,
                resumed=1,
                overlap=0,
                same_file=0,
                search=0,
                other=0,
                failed=0,
                no_read=1,
            ),
        )
    )
    folder = tmp_path / "swe-a"
    record = TrialMetrics.load(folder, _TASK.id, "a" * 32)
    assert record
    archive = record
    path = folder / f"{_TASK.id}-platform" / "metrics.json"
    archive.runs.extend([RoleMetrics.model_validate(tracked, from_attributes=True)] * 2)
    path.write_text(archive.model_dump_json(), encoding="utf8")
    _invoke(monkeypatch, "v1 swe-a swe-b")
    output = capsys.readouterr().out
    assert "签发后首批搜读有记录 4/6 个编号" in output
    assert "backend_developer 单段 3、批次 3、检索 0、超长行 0，续读 6/6" in output
    assert "CLI 确认下发 2/4 个续读编号" in output
    assert "按编号续读 2 · 同文件行号相交 0 · 同文件其他读取 0" in output
    assert "仅搜索 0 · 其他读取 0 · 全部失败 0 · 无后续搜读 2" in output
    archive.request_id = "b" * 32
    path.write_text(archive.model_dump_json(), encoding="utf8")
    with pytest.raises(SystemExit):
        _invoke(monkeypatch, "v1 swe-a")
    assert not capsys.readouterr().out


@pytest.mark.parametrize(
    "args",
    [
        "v1 swe-a --group v2 swe-a",
        "v1 swe-a --group v1 swe-b",
        "v1 swe-a swe-a",
        "v1 ../swe-a",
        "v1",
        "v1 swe-a --weights nan 2",
        "v1 swe-a --prices 1 -1 2",
    ],
)
def test_invalid_arguments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: str) -> None:
    _write(tmp_path, "a")
    _write(tmp_path, "b")
    with pytest.raises(SystemExit) as exc:
        _invoke(monkeypatch, args)
    assert exc.value.code == 2


@pytest.mark.parametrize("change", ["model", "digest", "request", "warmup", "malformed"])
def test_incompatible_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], change: str
) -> None:
    _write(tmp_path, "a")
    _write(
        tmp_path,
        "b",
        model="other" if change == "model" else "fixture",
        digest="c" * 64 if change == "digest" else "d" * 64,
        request_id="a" * 32 if change == "request" else None,
        role="warmup" if change == "warmup" else "backend_developer",
    )
    if change == "malformed":
        (tmp_path / "swe-b" / "report.json").write_text("internal-private", encoding="utf8")
    with pytest.raises(SystemExit):
        _invoke(monkeypatch, "v1 swe-a --group v2 swe-b")
    captured = capsys.readouterr()
    assert not captured.out and "internal-private" not in captured.err


def test_failed_cost_excludes_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path, "a")
    _write(tmp_path, "b", 60)
    folder = tmp_path / "swe-b"
    report = folder / "report.json"
    obj = json.loads(report.read_bytes())
    result = obj["cases"][0]["platform"]
    result.update(status="error", fixed=None, retained=None)
    report.write_text(json.dumps(obj), encoding="utf8")
    _invoke(monkeypatch, "v1 swe-a swe-b")
    output = capsys.readouterr().out
    assert "失败总 Token合计 63" in output and "|总 Token|1|33.000|—|" in output
    obj["cases"][0]["platform"] = None
    report.rename(folder / "dataset.json")
    (folder / "dataset.json").write_text(json.dumps(obj), encoding="utf8")
    dest = folder / f"{_TASK.id}-platform"
    dest.mkdir()
    receipt = dest / "receipt.json"
    receipt.write_text(json.dumps(result), encoding="utf8")
    _invoke(monkeypatch, "v1 swe-b")
    assert "失败总 Token合计 63" in capsys.readouterr().out
    result["patch_sha256"] = "a" * 64
    receipt.write_text(json.dumps(result), encoding="utf8")
    with pytest.raises(SystemExit):
        _invoke(monkeypatch, "v1 swe-b")


@pytest.mark.parametrize("change", ["build", "mode", "policy", "missing"])
def test_mixed_conditions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    for key in ("a", "b"):
        _write(tmp_path, key)
        folder = tmp_path / f"swe-{key}"
        dest = folder / f"{_TASK.id}-platform"
        dest.mkdir()
        if key == "b" and change == "missing":
            continue
        archive = TrialMetrics.start(
            folder,
            _TASK.id,
            "fork" if change == "mode" and key == "b" else "standard",
            change == "policy" and key == "b",
        )
        archive.request_id = key * 32
        archive.build = key * 16 if change == "build" else None
        (dest / "metrics.json").write_text(archive.model_dump_json(), encoding="utf8")
    with pytest.raises(SystemExit):
        _invoke(monkeypatch, "v1 swe-a swe-b")


@pytest.mark.parametrize("runtime", [True, False])
def test_policy_by_case_with_unpublished_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    runtime: bool,
) -> None:
    for key in ("a", "b"):
        _write(tmp_path, key)
        folder = tmp_path / f"swe-{key}"
        report = folder / "report.json"
        obj = json.loads(report.read_bytes())
        result = obj["cases"][0]["platform"]
        obj["cases"][0]["platform"] = None
        report.rename(folder / "dataset.json")
        (folder / "dataset.json").write_text(json.dumps(obj), encoding="utf8")
        dest = folder / f"{_TASK.id}-platform"
        dest.mkdir()
        archive = TrialMetrics.start(folder, _TASK.id, "standard", runtime)
        archive.request_id = key * 32
        (dest / "metrics.json").write_text(archive.model_dump_json(), encoding="utf8")
        if key == "a":
            cases = (_TASK.id + "," if runtime else "") + TASKS[1].id
            obj["model"] = f"runtime[{cases}] / base=fixture"
            obj["cases"][0]["platform"] = result
            report.write_text(json.dumps(obj), encoding="utf8")
        else:
            result.update(status="error", fixed=None, retained=None, runtime_policy=runtime)
            (dest / "receipt.json").write_text(json.dumps(result), encoding="utf8")
    _invoke(monkeypatch, "v1 swe-a swe-b")
    assert "失败总 Token合计 33" in capsys.readouterr().out


def test_pending_continuation_not_counted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(tmp_path, "a")
    folder = tmp_path / "swe-a"
    report = folder / "report.json"
    obj = json.loads(report.read_bytes())
    result = obj["cases"][0]["platform"]
    result.update(status="blocked", fixed=None, retained=None)
    report.write_text(json.dumps(obj), encoding="utf8")
    dest = folder / f"{_TASK.id}-platform"
    (dest / "continuation").mkdir(parents=True)
    (dest / "receipt.json").write_text(json.dumps(result), encoding="utf8")
    result.update(status="error", patch_sha256="a" * 64)
    (dest / "continuation" / "receipt.json").write_text(json.dumps(result), encoding="utf8")
    with pytest.raises(SystemExit):
        _invoke(monkeypatch, "v1 swe-a")
