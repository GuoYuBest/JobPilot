"""以模拟事件验证 Codex Hook 进程契约，不修改真实配置或信任状态。"""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / ".codex" / "plan_guard.py"
_START_NOTICE = "已启动项目现状核查"
_SOURCE = "def example(): return 'source_marker'"
_REQUEST = "请梳理开发阶段 prompt_marker"
_NEXT = "修复后建议下一步做什么"
_DESIGN = "请给出技术方案"
_CURRENT = "现有 backend/demo.py 已实现加载，缺口是未校验。"
_TECH = "可行，可复用读取入口，风险是影响兼容性。"
_REPORT = "output/tests/demo/summary.md"
_METRIC = "每轮 19 次响应。"
_PERF = f"瓶颈是重复读取，基线见 {_REPORT}，{_METRIC}预期收益是减少重复读取，尚未实测。"
_PLAN = (
    "现状：已有加载逻辑 `backend/demo.py`。缺口：缺少校验。\n"
    "阶段1：补充校验，减少错误。\n"
    "验证节点：阶段1完成后，覆盖阶段1校验，运行 pytest，全部通过。"
)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "project"
    (root / "backend").mkdir(parents=True)
    (root / "backend/demo.py").write_text(_SOURCE, encoding="utf-8")
    temp = tmp_path / "temp"
    temp.mkdir()
    for key in ("TEMP", "TMP", "TMPDIR"):
        monkeypatch.setenv(key, str(temp))
    monkeypatch.delenv("JOBPILOT_CODEX_CHILD", raising=False)
    return root


def _run(root: Path, event: str, **fields: object) -> dict[str, Any]:
    cwd = fields.pop("cwd", root)
    assert isinstance(cwd, Path)
    data = {
        "cwd": str(cwd),
        "session_id": "session-1",
        "turn_id": "turn-1",
        "hook_event_name": event,
        **fields,
    }
    result = subprocess.run(
        [sys.executable, "-I", "-S", str(_SCRIPT), "--root", str(root)],
        input=json.dumps(data, ensure_ascii=False).encode(),
        cwd=cwd,
        capture_output=True,
        check=True,
        timeout=10,
    )
    assert not result.stderr
    reply = json.loads(result.stdout or b"{}")
    assert isinstance(reply, dict)
    return reply


def _read(
    root: Path, path: str = "backend/demo.py", output: str = _SOURCE, *, exit_code: int = 0
) -> None:
    result = _run(
        root,
        "PostToolUse",
        tool_name="Bash",
        tool_input={"command": f"Get-Content {path}"},
        tool_response={"exit_code": exit_code, "output": output},
    )
    assert not result


def _stop(root: Path, answer: str = _PLAN, **fields: object) -> dict[str, Any]:
    return _run(root, "Stop", last_assistant_message=answer, **fields)


def _assert_started(result: dict[str, Any]) -> None:
    assert result["systemMessage"] == _START_NOTICE
    injection = result["hookSpecificOutput"]
    assert injection["hookEventName"] == "UserPromptSubmit"
    assert "先核实现状" in injection["additionalContext"]


def test_start_notice_once_per_session_and_turn(project: Path) -> None:
    first = _run(project, "UserPromptSubmit", prompt=_REQUEST)
    _assert_started(first)
    replay = _run(project, "UserPromptSubmit", prompt=_REQUEST)
    assert "systemMessage" not in replay
    assert replay["hookSpecificOutput"] == first["hookSpecificOutput"]
    _read(project)
    assert not _stop(project)
    _assert_started(_run(project, "UserPromptSubmit", prompt=_REQUEST, turn_id="next"))
    _assert_started(_run(project, "UserPromptSubmit", prompt=_REQUEST, session_id="session-2"))


def test_requires_evidence_without_looping_or_exposing_content(project: Path) -> None:
    _assert_started(_run(project, "UserPromptSubmit", prompt=_REQUEST))
    first = _stop(project)
    assert first["decision"] == "block" and first["reason"]
    second = _stop(project, stop_hook_active=True)
    assert "decision" not in second
    assert "检查未通过" in second["systemMessage"] and _START_NOTICE not in second["systemMessage"]


@pytest.mark.parametrize(("code", "text"), [(1, _SOURCE), (0, ""), (0, "unrelated output")])
def test_unsuccessful_or_unrelated_reads_do_not_count(project: Path, code: int, text: str) -> None:
    _run(project, "UserPromptSubmit", prompt=_REQUEST)
    _read(project, output=text, exit_code=code)
    assert _stop(project)["decision"] == "block"


@pytest.mark.parametrize("missing", ["缺口：缺少校验。", "运行 pytest，全部通过。", "全部通过。"])
def test_read_alone_does_not_complete_the_plan(project: Path, missing: str) -> None:
    _run(project, "UserPromptSubmit", prompt=_REQUEST)
    _read(project)
    assert _stop(project, _PLAN.replace(missing, ""))["decision"] == "block"


def test_reuse_requires_same_session_and_unchanged_sources(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt=_REQUEST)
    _read(project)
    other = project / "backend/loader.py"
    other.write_text("def load_config(): ...", encoding="utf-8")
    _read(project, "backend/loader.py", "def load_config(): ...")
    answer = _PLAN.replace("已有", "依据 `backend/loader.py` 和现有实现，已有")
    assert not _stop(project, answer)
    for name, session, expected in [
        ("current", "session-1", False),
        ("different", "session-2", True),
        ("changed", "session-1", True),
    ]:
        if name == "changed":
            other.write_text("def load_values(): ...", encoding="utf-8")
        ids = {"turn_id": name, "session_id": session}
        _run(project, "UserPromptSubmit", prompt="按这个调整开发阶段", **ids)
        result = _stop(project, "复用上轮依据。" + answer, **ids)
        assert (result.get("decision") == "block") == expected
    files = [p for p in (project.parent / "temp").rglob("*") if p.is_file()]
    assert files
    for path in files:
        data = path.read_bytes()
        for marker in (b"source_marker", b"prompt_marker", b"Get-Content", b"pytest"):
            assert marker not in data


@pytest.mark.parametrize("path", ["AGENTS.md", ".agents/rules/03-requirements.md"])
def test_rules_alone_cannot_substitute_for_implementation(project: Path, path: str) -> None:
    rule = "计划必须核实现状和缺口。"
    (project / path).parent.mkdir(parents=True, exist_ok=True)
    (project / path).write_text(rule, encoding="utf-8")
    _run(project, "UserPromptSubmit", prompt=_REQUEST)
    _read(project, path, rule)
    assert _stop(project, _PLAN.replace("backend/demo.py", path))["decision"] == "block"


def test_other_roots_and_workbench_children_are_ignored(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not _run(project, "UserPromptSubmit", prompt=_REQUEST, cwd=project.parent)
    monkeypatch.setenv("JOBPILOT_CODEX_CHILD", "1")
    assert not _run(project, "UserPromptSubmit", prompt=_REQUEST)
    assert not _stop(project)
    assert not list((project.parent / "temp").iterdir())


@pytest.mark.parametrize("session", ["", None, 42])
def test_invalid_session_never_claims_verification(project: Path, session: object) -> None:
    result = _run(project, "UserPromptSubmit", prompt=_REQUEST, session_id=session)
    assert "检查未通过" in result["systemMessage"] and _START_NOTICE not in result["systemMessage"]


def test_project_definition() -> None:
    config = json.loads(_SCRIPT.with_name("managed-hooks.json").read_text(encoding="utf-8"))
    hooks = config["hooks"]
    assert set(hooks) == {"UserPromptSubmit", "PostToolUse", "Stop"}
    assert hooks["PostToolUse"][0]["matcher"] == "^Bash$"
    for groups in hooks.values():
        handler = groups[0]["hooks"][0]
        assert handler["type"] == "command" and 0 < handler["timeout"] <= 5
        assert handler["command"] == (
            "C:/Python314/python.exe -I -S -B "
            "C:/ProgramData/OpenAI/Codex/jobpilot_plan_guard.py --root D:/JobPilot"
        )


@pytest.mark.parametrize(
    "prompt",
    [
        "你好！",
        "谢谢",
        "好的",
        "继续",
        "那这个呢",
        "什么是 Python 生成器？",
        "怎么查看帮助",
        "我们的规则中，每次我让你输出开发阶段，都需要结合我们项目的现在的情况吧",
        "你们开发阶段规划的规则是什么",
        "项目开发阶段现在进展如何？",
        "项目加载功能还缺什么？",
        "评估现有方案",
        "评估设计方案",
        "你觉得我给出的解决方案怎么样？",
        "你给出的这个方案有什么风险？",
        "请评价之前给出的方案是否可行",
        "你是怎么修复这个问题的？",
        "按你给出的技术方案执行",
        "只汇报修复结果",
        "别输出方案，直接修复",
        "别制定开发方案，直接修复",
        "请评估设计方案的风险",
        "请汇报你怎么降低 Token 的",
        "这是什么意思",
        "你觉得这个方案合理吗",
        "为什么要优化响应次数？",
        "解释一下怎么降低 Token 是什么意思",
        "可以解释一下分阶段开发吗？",
        "请直接修复这个问题",
        "按现有技术方案执行",
        "修复完成了吗？",
        "修复后有什么变化？",
        "下一步做什么？",
        "不要给出方案，也不用划分开发阶段，直接修复。",
        "用户说“请给出技术方案”，是什么意思？",
        "只解释原因，不要提修复后的下一步建议。",
    ],
)
def test_non_requests_stay_silent_even_when_answer_proposes_work(
    project: Path, prompt: str
) -> None:
    assert not _run(project, "UserPromptSubmit", prompt=prompt)
    assert not _stop(project, "建议方案是优化响应次数，预计减少 30%。\n" + _PLAN)


def test_inactive_read_is_neither_recorded_nor_reusable(project: Path) -> None:
    assert not _run(project, "UserPromptSubmit", prompt="直接修复加载问题")
    _read(project)
    state = project.parent / "temp/JobPilot/plan-guard.sqlite3"
    if state.exists():
        with closing(sqlite3.connect(state.as_uri() + "?mode=ro", uri=True)) as db:
            assert not db.execute("SELECT 1 FROM evidence").fetchone()
    assert not _stop(project, "已修复加载问题。", stop_hook_active=True)
    _run(project, "UserPromptSubmit", prompt=_NEXT, turn_id="b")
    assert _stop(project, "复用上轮依据。" + _CURRENT, turn_id="b")["decision"] == "block"


def test_insufficient_evidence_can_defer_plan(project: Path) -> None:
    assert _run(project, "UserPromptSubmit", prompt="列出开发阶段")["hookSpecificOutput"]
    assert not _stop(project, "证据不足，无法核实。影响排序，最小验证办法是补查实际配置。")


@pytest.mark.parametrize(
    "prompt",
    [_NEXT, "请直接修复，然后建议修复后的下一步。", "修复完成后该做什么", "修复完以后给点建议"],
)
def test_next_step_requires_evidence_without_a_plan(project: Path, prompt: str) -> None:
    _assert_started(_run(project, "UserPromptSubmit", prompt=prompt))
    assert _stop(project, _CURRENT)["decision"] == "block"
    _read(project)
    assert not _stop(project, _CURRENT, stop_hook_active=True)


@pytest.mark.parametrize("prompt", [_NEXT, "请输出方案"])
def test_advice_requires_a_gap_even_with_a_read_source(project: Path, prompt: str) -> None:
    assert _run(project, "UserPromptSubmit", prompt=prompt)["hookSpecificOutput"]
    _read(project)
    assert _stop(project, "现有 backend/demo.py 已实现加载。" + _TECH)["decision"] == "block"
    assert not _stop(project, _CURRENT + _TECH, stop_hook_active=True)


@pytest.mark.parametrize(
    ("prompt", "answer", "session", "intervening", "expected"),
    [
        ("请修复加载错误", "已修复加载错误。", "session-1", False, True),
        ("请修复加载错误", "尚未修复加载错误。", "session-1", False, False),
        ("请修复加载错误", "尚未确认已修复。", "session-1", False, False),
        ("请修复加载错误", "如果已修复，请验证。", "session-1", False, False),
        ("修复加载错误", "已修复部分问题，整体修复仍未完成。", "session-1", False, False),
        ("修复加载错误", "不能说已经修复。", "session-1", False, False),
        ("请修复加载错误", "已修复加载错误。", "session-2", False, False),
        ("请修复加载错误", "已修复加载错误。", "session-1", True, False),
        ("加载错误修复了吗？", "已修复加载错误。", "session-1", False, False),
        ("修复后有什么变化？", "已修复加载错误。", "session-1", False, False),
        ("你上次修复的是什么？", "已修复加载错误。", "session-1", False, False),
        ("修复情况怎么样？", "已修复加载错误。", "session-1", False, False),
    ],
)
def test_next_step_only_after_completed_repair_in_previous_turn(
    project: Path, prompt: str, answer: str, session: str, intervening: bool, expected: bool
) -> None:
    assert not _run(project, "UserPromptSubmit", prompt=prompt)
    assert not _stop(project, answer)
    if intervening:
        assert not _run(project, "UserPromptSubmit", prompt="好的", turn_id="unfinished")
    ids = {"session_id": session, "turn_id": "next"}
    result = _run(project, "UserPromptSubmit", prompt="下一步做什么？", **ids)
    if expected:
        _assert_started(result)
        assert _stop(project, _CURRENT, **ids)["decision"] == "block"
    else:
        assert not result
        assert not _stop(project, _CURRENT, **ids)


def test_next_step_requires_explicit_reuse(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt=_NEXT)
    _read(project)
    assert not _stop(project, _CURRENT)
    _run(project, "UserPromptSubmit", prompt=_NEXT, turn_id="next")
    assert _stop(project, _CURRENT, turn_id="next")["decision"] == "block"
    assert not _stop(project, "复用上轮依据。" + _CURRENT, turn_id="next", stop_hook_active=True)


@pytest.mark.parametrize(
    ("prompt", "partial"),
    [
        (_DESIGN, "风险是影响兼容性。"),
        ("评估现有方案，并给出技术方案", "可行，可复用读取入口。"),
    ],
)
def test_design_requires_feasibility_and_risk(project: Path, prompt: str, partial: str) -> None:
    _assert_started(_run(project, "UserPromptSubmit", prompt=prompt))
    _read(project)
    assert _stop(project, _CURRENT + partial)["decision"] == "block"
    assert not _stop(project, _CURRENT + _TECH, stop_hook_active=True)


def test_continue_does_not_inherit_design_check(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt=_DESIGN)
    _read(project)
    assert not _stop(project, _CURRENT + _TECH)
    assert not _run(project, "UserPromptSubmit", prompt="继续", turn_id="next")
    assert not _stop(project, _CURRENT, turn_id="next")


@pytest.mark.parametrize(
    ("prompt", "prefix"),
    [
        ("如何优化项目性能？", _CURRENT),
        ("你打算怎么优化？", _CURRENT),
        ("怎么降低 Token？", _CURRENT),
        ("制定性能优化开发计划", _PLAN),
    ],
)
def test_performance_requires_report(project: Path, prompt: str, prefix: str) -> None:
    _assert_started(_run(project, "UserPromptSubmit", prompt=prompt))
    _read(project)
    answer = prefix + _TECH + _PERF.replace(f"见 {_REPORT}，", "为")
    assert _stop(project, answer)["decision"] == "block"


def test_performance_requires_read_report_and_supported_numbers(project: Path) -> None:
    report = project / _REPORT
    report.parent.mkdir(parents=True)
    report.write_text(_METRIC, encoding="utf-8")
    _run(project, "UserPromptSubmit", prompt="如何优化项目性能？")
    _read(project)
    answer = _CURRENT + _TECH + _PERF
    assert _stop(project, answer)["decision"] == "block"
    _read(project, _REPORT, _METRIC)
    assert not _stop(project, answer, stop_hook_active=True)
    _run(project, "UserPromptSubmit", prompt="你打算怎么优化？", turn_id="next")
    reused = "复用上轮依据。" + answer
    unsupported = reused + "预计能减少 30% 的响应。"
    assert _stop(project, unsupported, turn_id="next")["decision"] == "block"
    assert not _stop(project, reused, turn_id="next", stop_hook_active=True)


def test_evidence_for_each_stage_and_grouped_validation(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt="请划分开发阶段")
    _run(
        project,
        "PostToolUse",
        tool_name="Bash",
        tool_input={"command": "rg -n example backend/demo.py"},
        tool_response="1:" + _SOURCE,
    )
    plan = (
        "阶段1：现状见 backend/demo.py，缺口是未校验，新增检查。\n"
        "阶段2：backend/demo.py 尚未覆盖失败，补充错误处理。\n"
        "验证节点：阶段2完成后，覆盖阶段1和阶段2，运行 pytest，全部通过。"
    )
    assert _stop(project, plan.replace("backend/demo.py 尚未覆盖失败，", ""))["decision"] == "block"
    assert not _stop(project, plan, stop_hook_active=True)


@pytest.mark.parametrize("prompt", ["按规则帮我制定开发计划", "先解释原因，再划分开发阶段"])
def test_explicit_plan_requires_validation_node(project: Path, prompt: str) -> None:
    _assert_started(_run(project, "UserPromptSubmit", prompt=prompt))
    _read(project)
    assert _stop(project, _PLAN.split("验证节点")[0])["decision"] == "block"
    assert not _stop(project, _PLAN, stop_hook_active=True)


def test_changed_source_during_same_turn(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt=_REQUEST)
    _read(project)
    (project / "backend/demo.py").write_text("def changed(): ...", encoding="utf-8")
    assert _stop(project)["decision"] == "block"


def test_planned_file_is_not_evidence(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt=_REQUEST)
    answer = _PLAN.replace("补充校验", "新增 `backend/validator.py` 实施校验")
    assert _stop(project, answer)["decision"] == "block"
    _read(project)
    assert not _stop(project, answer, stop_hook_active=True)


def test_only_active_setting_can_back_enabled_claim(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt=_NEXT)
    _read(project)
    path = "backend/settings.toml"
    answer = _CURRENT + f"{path} 已启用。"
    for flag in ("false", "true"):
        content = f"enabled = {flag}"
        (project / path).write_text(content, encoding="utf-8")
        _read(project, path, content)
        if flag == "false":
            assert _stop(project, answer)["decision"] == "block"
    assert _stop(project, answer + "已验证。")["decision"] == "block"
    assert not _stop(project, answer, stop_hook_active=True)


def test_reuse_chain_and_explicit_new_topic(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt=_NEXT)
    _read(project)
    assert not _stop(project, _CURRENT)
    for turn in ("b", "c"):
        _run(project, "UserPromptSubmit", prompt=_NEXT, turn_id=turn)
        assert not _stop(project, "沿用上轮调查。" + _CURRENT, turn_id=turn)
    _run(project, "UserPromptSubmit", prompt="换个话题，重新调查。" + _NEXT, turn_id="d")
    assert _stop(project, "沿用上轮调查。" + _CURRENT, turn_id="d")["decision"] == "block"


def test_failed_turn_is_not_reusable(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt=_NEXT)
    _read(project)
    assert _stop(project, "已有加载。", stop_hook_active=True)["systemMessage"]
    _run(project, "UserPromptSubmit", prompt=_NEXT, turn_id="b")
    assert _stop(project, "复用上轮依据。" + _CURRENT, turn_id="b")["decision"] == "block"


def test_unfinished_turn_interrupts_reuse(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt=_NEXT)
    _read(project)
    assert not _stop(project, _CURRENT)
    _run(project, "UserPromptSubmit", prompt=_DESIGN, turn_id="b")
    _run(project, "UserPromptSubmit", prompt=_NEXT, turn_id="c")
    assert _stop(project, "复用上轮依据。" + _CURRENT, turn_id="c")["decision"] == "block"


def test_cost_risk_is_not_a_performance_proposal(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt=_DESIGN)
    _read(project)
    assert not _stop(project, _CURRENT + "建议补充校验，减少错误。可行性高，风险是增加耗时。")


def test_reading_code_is_not_a_passed_test(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt=_NEXT)
    _read(project)
    assert _stop(project, _CURRENT + "测试已通过。")["decision"] == "block"
    assert not _stop(project, _CURRENT + "若测试通过再考虑下一步。", stop_hook_active=True)


def test_coverage_threshold_does_not_claim_a_gain(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt=_REQUEST)
    _read(project)
    assert not _stop(project, _PLAN.replace("全部通过", "覆盖率不低于 90% 即通过"))


@pytest.mark.parametrize("flag", ["inactive = true", "not_enabled = true", "# enabled = true"])
def test_disabled_configuration_is_not_active(project: Path, flag: str) -> None:
    path = "backend/settings.toml"
    content = flag + "\nenabled = false"
    (project / path).write_text(content, encoding="utf-8")
    _run(project, "UserPromptSubmit", prompt=_NEXT)
    _read(project, path, content)
    assert _stop(project, f"当前 {path} 已启用，缺口是未校验。")["decision"] == "block"


def test_design_requires_implementation_not_just_test_code(project: Path) -> None:
    path = "tests/test_demo.py"
    (project / "tests").mkdir()
    (project / path).write_text(_SOURCE, encoding="utf-8")
    _run(project, "UserPromptSubmit", prompt=_DESIGN)
    _read(project, path)
    answer = f"现有 {path} 覆盖正常流程，缺口是未校验。方案可行，风险是兼容性。"
    assert _stop(project, answer)["decision"] == "block"
    _read(project)
    assert not _stop(project, answer + "对应 backend/demo.py。", stop_hook_active=True)


@pytest.mark.parametrize("prompt", [_DESIGN, "如何优化响应次数", _NEXT])
def test_unknown_cannot_mask_unsupported_advice(project: Path, prompt: str) -> None:
    _run(project, "UserPromptSubmit", prompt=prompt)
    answer = "证据不足，影响判断，最小验证是补查。建议立即上线，预计减少 30%。"
    assert _stop(project, answer)["decision"] == "block"
