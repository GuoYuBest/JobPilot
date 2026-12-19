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


def test_rules_question_is_not_a_request_to_plan(project: Path) -> None:
    question = "我们的规则中，每次我让你输出开发阶段，都需要结合我们项目的现在的情况吧"
    _run(project, "UserPromptSubmit", prompt=question)
    assert not _stop(project, "需要按现有规则核实现状。")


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
    ("prompt", "answer"),
    [
        ("第一阶段做得如何", "第一阶段已完成，剩下的还没开始。"),
        ("项目开发阶段现在进展如何？", "已经完成第一阶段。"),
        ("项目开发阶段现在进展如何？", "第一阶段：已完成。\n第二阶段：进行中。"),
        ("可以解释一下分阶段开发吗？", "可以分批交付。"),
        ("你们开发阶段规划的规则是什么", "规则会优先查现状。"),
        ("列出开发阶段", "证据不足，无法核实。影响排序，最小验证办法是补查实际配置。"),
        ("怎么查看帮助", "第一步：打开终端。第二步：运行帮助。"),
    ],
)
def test_no_plan_required(project: Path, prompt: str, answer: str) -> None:
    _run(project, "UserPromptSubmit", prompt=prompt)
    assert not _stop(project, answer)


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
