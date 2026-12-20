"""以模拟事件验证 Codex Hook 进程契约，不修改真实配置或信任状态。"""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / ".codex" / "plan_guard.py"
_SOURCE = "def example(): return 'source_marker'"
_REQUEST = "请梳理开发阶段 prompt_marker"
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
    assert "decision" not in result


def _stop(root: Path, answer: str = _PLAN, **fields: object) -> dict[str, Any]:
    return _run(root, "Stop", last_assistant_message=answer, **fields)


def test_requires_evidence_without_looping_or_exposing_content(project: Path) -> None:
    result = _run(project, "UserPromptSubmit", prompt=_REQUEST)
    injection = result["hookSpecificOutput"]
    assert injection["hookEventName"] == "UserPromptSubmit"
    assert "现状" in injection["additionalContext"]
    first = _stop(project)
    assert first["decision"] == "block" and first["reason"]
    second = _stop(project, stop_hook_active=True)
    assert "decision" not in second and second["systemMessage"]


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


@pytest.mark.parametrize(
    ("question", "path"),
    [
        (
            "我们的规则中，每次我让你输出开发阶段，都需要结合我们项目的现在的情况吧",
            ".agents/rules/03-requirements.md",
        ),
        ("你们开发阶段规划的规则是什么", "AGENTS.md"),
    ],
)
def test_rules_question_requires_rules_but_no_plan(project: Path, question: str, path: str) -> None:
    rule = "每次制定开发计划前需要按现有规则核实现状。"
    (project / path).parent.mkdir(parents=True, exist_ok=True)
    (project / path).write_text(rule, encoding="utf-8")
    _run(project, "UserPromptSubmit", prompt=question)
    answer = f"依据 {path}，{rule}"
    assert _stop(project, answer)["decision"] == "block"
    _read(project, path, rule)
    assert not _stop(project, answer, stop_hook_active=True)


def test_rules_alone_cannot_substitute_for_implementation(project: Path) -> None:
    rule = "计划必须核实现状和缺口。"
    (project / "AGENTS.md").write_text(rule, encoding="utf-8")
    _run(project, "UserPromptSubmit", prompt=_REQUEST)
    _read(project, "AGENTS.md", rule)
    assert _stop(project, _PLAN.replace("backend/demo.py", "AGENTS.md"))["decision"] == "block"


def test_other_roots_and_workbench_children_are_ignored(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not _run(project, "UserPromptSubmit", prompt=_REQUEST, cwd=project.parent)
    monkeypatch.setenv("JOBPILOT_CODEX_CHILD", "1")
    assert not _run(project, "UserPromptSubmit", prompt=_REQUEST)
    assert not _stop(project)
    assert not list((project.parent / "temp").iterdir())


def test_missing_session_never_claims_verification(project: Path) -> None:
    result = _run(project, "UserPromptSubmit", prompt=_REQUEST, session_id="")
    assert result["systemMessage"]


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
    ("prompt", "status"),
    [
        ("第一阶段做得如何", "第一阶段已完成，剩下的还没开始。"),
        ("项目开发阶段现在进展如何？", "已经完成第一阶段。"),
        ("项目开发阶段现在进展如何？", "第一阶段：已完成。\n第二阶段：进行中。"),
    ],
)
def test_progress_requires_evidence_but_no_plan(project: Path, prompt: str, status: str) -> None:
    _run(project, "UserPromptSubmit", prompt=prompt)
    answer = f"{status}\n依据 backend/demo.py 已实现加载。"
    assert _stop(project, answer)["decision"] == "block"
    _read(project)
    assert not _stop(project, answer, stop_hook_active=True)


@pytest.mark.parametrize(
    ("prompt", "answer"),
    [
        ("你好！", "你好。"),
        ("谢谢", "不客气。"),
        ("什么是 Python 生成器？", "生成器可以按需产生值。"),
        ("可以解释一下分阶段开发吗？", "可以分批交付。"),
        ("列出开发阶段", "证据不足，无法核实。影响排序，最小验证办法是补查实际配置。"),
        ("怎么查看帮助", "第一步：打开终端。第二步：运行帮助。"),
    ],
)
def test_no_plan_required(project: Path, prompt: str, answer: str) -> None:
    _run(project, "UserPromptSubmit", prompt=prompt)
    assert not _stop(project, answer)


@pytest.mark.parametrize(
    "prompt", ["项目加载功能还缺什么？", "那这个呢", "谢谢，顺便看看项目加载功能还缺什么"]
)
def test_default_requires_current_project_evidence(project: Path, prompt: str) -> None:
    _run(project, "UserPromptSubmit", prompt=prompt)
    assert _stop(project, _CURRENT)["decision"] == "block"
    _read(project)
    assert not _stop(project, _CURRENT, stop_hook_active=True)


def test_ordinary_followup_requires_explicit_reuse(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt="加载功能还缺什么？")
    _read(project)
    assert not _stop(project, _CURRENT)
    _run(project, "UserPromptSubmit", prompt="继续", turn_id="next")
    assert _stop(project, _CURRENT, turn_id="next")["decision"] == "block"
    assert not _stop(project, "复用上轮依据。" + _CURRENT, turn_id="next", stop_hook_active=True)


@pytest.mark.parametrize(
    ("prompt", "prefix", "partial"),
    [
        ("你觉得这个方案合理吗", "", "风险是影响兼容性。"),
        ("你觉得这个方案合理吗", "", "可行，可复用读取入口。"),
        ("继续", "建议方案是增加校验。", ""),
    ],
)
def test_technical_assessment_requires_feasibility_and_risk(
    project: Path, prompt: str, prefix: str, partial: str
) -> None:
    _run(project, "UserPromptSubmit", prompt=prompt)
    _read(project)
    assert _stop(project, prefix + _CURRENT + partial)["decision"] == "block"
    assert not _stop(project, prefix + _CURRENT + _TECH, stop_hook_active=True)


def test_technical_followup_retains_checks_even_with_reused_sources(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt="你觉得这个方案合理吗")
    _read(project)
    assert not _stop(project, _CURRENT + _TECH)
    _run(project, "UserPromptSubmit", prompt="那这个呢", turn_id="next")
    answer = "复用上轮依据。" + _CURRENT
    assert _stop(project, answer, turn_id="next")["decision"] == "block"
    assert not _stop(project, answer + _TECH, turn_id="next", stop_hook_active=True)


@pytest.mark.parametrize(
    ("prompt", "prefix"),
    [
        ("如何优化项目性能？", _CURRENT),
        ("继续", "建议优化响应次数。" + _CURRENT),
        ("制定性能优化开发计划", _PLAN),
    ],
)
def test_performance_requires_report(project: Path, prompt: str, prefix: str) -> None:
    _run(project, "UserPromptSubmit", prompt=prompt)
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
    _run(project, "UserPromptSubmit", prompt="继续", turn_id="next")
    reused = "复用上轮依据。" + answer
    unsupported = reused + "预计能减少 30% 的响应。"
    assert _stop(project, unsupported, turn_id="next")["decision"] == "block"
    assert not _stop(project, reused, turn_id="next", stop_hook_active=True)


def test_evidence_for_each_stage_and_grouped_validation(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt="那就按这个改成二期")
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


def test_ordinary_followup_cannot_bypass_plan_check(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt="继续")
    assert _stop(project, "第一阶段：选材\n第二阶段：交接")["decision"] == "block"


def test_explicit_plan_with_rule_reference(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt="按规则帮我制定开发计划")
    assert _stop(project, "1.选材\n2.验证")["decision"] == "block"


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
    _run(project, "UserPromptSubmit", prompt="功能是否启用？")
    _read(project)
    path = "backend/settings.toml"
    answer = f"backend/demo.py 已实现加载，{path} 已启用。"
    for flag in ("false", "true"):
        content = f"enabled = {flag}"
        (project / path).write_text(content, encoding="utf-8")
        _read(project, path, content)
        if flag == "false":
            assert _stop(project, answer)["decision"] == "block"
    assert _stop(project, answer + "已验证。")["decision"] == "block"
    assert not _stop(project, answer, stop_hook_active=True)


def test_reuse_chain_and_explicit_new_topic(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt="现有实现还缺什么")
    _read(project)
    assert not _stop(project, _CURRENT)
    for turn in ("b", "c"):
        _run(project, "UserPromptSubmit", prompt="继续", turn_id=turn)
        assert not _stop(project, "沿用上轮调查。" + _CURRENT, turn_id=turn)
    _run(project, "UserPromptSubmit", prompt="换个话题，重新调查", turn_id="d")
    assert _stop(project, "沿用上轮调查。" + _CURRENT, turn_id="d")["decision"] == "block"


def test_failed_turn_is_not_reusable(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt="看下加载功能")
    _read(project)
    assert _stop(project, "已有加载。", stop_hook_active=True)["systemMessage"]
    _run(project, "UserPromptSubmit", prompt="继续", turn_id="b")
    assert _stop(project, "复用上轮依据。" + _CURRENT, turn_id="b")["decision"] == "block"


def test_rule_question_does_not_need_repeated_keyword(project: Path) -> None:
    (project / "AGENTS.md").write_text("需要先核实。", encoding="utf-8")
    _run(project, "UserPromptSubmit", prompt="我们的规则是什么？")
    _read(project, "AGENTS.md", "需要先核实。")
    assert not _stop(project, "根据 AGENTS.md，需要先核实。")


def test_cost_risk_is_not_a_performance_proposal(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt="评估这个技术方案")
    _read(project)
    assert not _stop(project, _CURRENT + "建议补充校验，减少错误。可行性高，风险是增加耗时。")


def test_reading_code_is_not_a_passed_test(project: Path) -> None:
    _run(project, "UserPromptSubmit", prompt="统计已验证吗？")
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
    _run(project, "UserPromptSubmit", prompt="功能是否启用？")
    _read(project, path, content)
    assert _stop(project, f"依据 {path}，已启用。")["decision"] == "block"


def test_design_requires_implementation_not_just_test_code(project: Path) -> None:
    path = "tests/test_demo.py"
    (project / "tests").mkdir()
    (project / path).write_text(_SOURCE, encoding="utf-8")
    _run(project, "UserPromptSubmit", prompt="评估这个技术方案")
    _read(project, path)
    answer = f"现有 {path} 覆盖正常流程，缺口是未校验。方案可行，风险是兼容性。"
    assert _stop(project, answer)["decision"] == "block"
    _read(project)
    assert not _stop(project, answer + "对应 backend/demo.py。", stop_hook_active=True)


@pytest.mark.parametrize("prompt", ["谢谢", "如何优化响应次数", "那这个呢"])
def test_unknown_cannot_mask_unsupported_advice(project: Path, prompt: str) -> None:
    _run(project, "UserPromptSubmit", prompt=prompt)
    answer = "证据不足，影响判断，最小验证是补查。建议立即上线，预计减少 30%。"
    assert _stop(project, answer)["decision"] == "block"
