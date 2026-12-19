"""首轮调度只使用宿主凭据，实际读取走标准只读流程。"""

import json
import subprocess
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from workbench.agents import Role
from workbench.context.context_compression import ChangeRead
from workbench.context.source_context import build_source_context
from workbench.logger import request_context
from workbench.models import role_reads
from workbench.retrieval.project_ranking import retrieval_session
from workbench.tools import agent_tools, tool_cache
from workbench.tools.continuation import read_session
from workbench.tools.execution_evidence import VerificationEvidence, collect_evidence
from workbench.tools.tool_reply import ToolBody, decode_reply
from workbench.workflow.intent.task_state import MonitoringInterruptedError

_TEST = "tests/test_cart.py"
_CODE = "workbench/context/cart.py"
_PROOF = VerificationEvidence(
    changes=1,
    tests_passed=1,
    verified_targets=(_TEST,),
    diff_read=True,
    changed_paths=(_TEST, _CODE),
    head_hunks=(_CODE + ":2-2",),
)


@pytest.mark.parametrize(
    "role, phase", [(Role.TEST_ENGINEER, "test"), (Role.CODE_REVIEWER, "review")]
)
def test_read_changes_once_per_role(tmp_path: Path, role: Role, phase: str) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    for path, body in (
        (_CODE, "# other\nprice = 12\n"),
        (_TEST, "def test_cart(): assert price == 12"),
    ):
        (tmp_path / path).parent.mkdir(parents=True)
        (tmp_path / path).write_text(body, encoding="utf8")
    subprocess.run(["git", "add", "--", _CODE], cwd=tmp_path, check=True)
    with (
        request_context() as request_id,
        retrieval_session(f"修改 {_CODE} 核对 price 并新增 {_TEST}", "static"),
        collect_evidence(role, development=(_PROOF,)) as stage,
        patch.object(role_reads, "is_request_tracked", return_value=True),
        patch.object(role_reads, "check_cancellation"),
        patch.object(role_reads, "log_event") as log,
        patch.object(
            agent_tools,
            "_sandbox",
            side_effect=lambda _, root, verify, jobs: agent_tools._run_jobs(root, verify, jobs),
        ) as sandbox,
    ):
        assert not role_reads.read_changes("fake", tmp_path, "other", role, phase)
        assert not role_reads.read_changes(
            "fake", tmp_path, request_id, Role.PROJECT_MANAGER, "document"
        )
        material = role_reads.read_changes("fake", tmp_path, request_id, role, phase)
        assert material and "price = 12" in material.text and "# other" not in material.text
        assert ("test_cart()" in material.text) == (role is Role.TEST_ENGINEER)
        assert "test_cart" not in str(log.call_args)
        assert not role_reads.read_changes("fake", tmp_path, request_id, role, phase)
        sandbox.assert_called_once()
        assert sandbox.call_args.args[2] is False
        assert len(sandbox.call_args.args[3]) == 1
    assert stage.snapshot() is None


@pytest.mark.parametrize("stale", [False, True])
def test_initial_read_keeps_missing_ranges_or_partial_failure(tmp_path: Path, stale: bool) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / _TEST).parent.mkdir()
    (tmp_path / _TEST).write_text(
        "def test_demo(): pass\n"
        + ("" if stale else "".join(f"value_{i} = {i}\n" for i in range(1000))),
        encoding="utf8",
    )
    (tmp_path / _CODE).parent.mkdir(parents=True)
    (tmp_path / _CODE).write_text("x=1" if stale else "x=1\ny=2", encoding="utf8")
    role = Role.TEST_ENGINEER
    with (
        request_context() as request_id,
        retrieval_session("核对 Card 的用例", "static"),
        collect_evidence(role, development=(_PROOF,)),
        tool_cache.tool_session(),
        read_session(),
        patch.object(role_reads, "is_request_tracked", return_value=True),
        patch.object(role_reads, "check_cancellation"),
        patch.object(
            agent_tools,
            "_sandbox",
            side_effect=lambda _, root, verify, jobs: agent_tools._run_jobs(root, verify, jobs),
        ),
    ):
        material = role_reads.read_changes("fake", tmp_path, request_id, role, "test")
        assert material and not material.parts
        body = ToolBody.model_validate(json.loads(material.text.split("\n")[-1]))
        assert "test_demo" in body.text
        if stale:
            assert body.status == "error" and body.error == "out_of_range"
            return
        assert body.next_reads and body.truncated and body.status == "ok"
        ticket = body.next_reads[0]
        item = f"{ticket.id}:{ticket.start}-{ticket.start}"
        reply = agent_tools.call_tool("fake", tmp_path, False, "read_batch", {"items": [item]})
        assert f"value_{ticket.start - 2} =" in decode_reply("read_batch", reply).text


@pytest.mark.parametrize("failure", ["timeout", "corrupt", "cancel", "untracked", "lost"])
def test_unconfirmed_initial_read_stops(tmp_path: Path, failure: str) -> None:
    role = Role.TEST_ENGINEER
    reply = (
        {}
        if failure == "corrupt"
        else agent_tools._result(error="timeout" if failure == "timeout" else None)
    )
    with (
        request_context() as request_id,
        retrieval_session("核对 Card 的用例", "static"),
        collect_evidence(role, development=(_PROOF,)),
        patch.object(
            role_reads,
            "is_request_tracked",
            side_effect=[failure != "untracked", failure != "lost"],
        ),
        patch.object(
            role_reads,
            "check_cancellation",
            side_effect=MonitoringInterruptedError if failure == "cancel" else None,
        ),
        patch.object(agent_tools, "call_read_batch", return_value=[reply]) as batch,
        pytest.raises(MonitoringInterruptedError),
    ):
        role_reads.read_changes("fake", tmp_path, request_id, role, "test")
    assert batch.call_count == int(failure not in ("untracked", "cancel"))


def test_no_read_when_change_header_cannot_fit(tmp_path: Path) -> None:
    with (
        request_context() as rid,
        collect_evidence(Role.TEST_ENGINEER, development=(_PROOF,)),
        patch.object(role_reads, "check_cancellation"),
        patch.object(role_reads, "is_request_tracked", return_value=True),
        patch.object(role_reads, "can_plan_reads", return_value=True),
        patch.object(agent_tools, "call_read_batch") as call,
    ):
        assert not role_reads.read_changes(
            "fake", tmp_path, rid, Role.TEST_ENGINEER, "test", limit=20
        )
        call.assert_not_called()


@pytest.mark.parametrize(
    "role, phase, number", [(Role.TEST_ENGINEER, "test", 2), (Role.CODE_REVIEWER, "review", 1)]
)
def test_change_read_replaces_only_same_snapshot_rows(
    tmp_path: Path, role: Role, phase: str, number: int
) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    code = "class Invoice:\n    amount: int = 1\n    discount: int = 0\n    tax_rate: int = 2\n"
    for path, value in (
        (_CODE, code),
        (_TEST, '"""\n[2 ok]\n2: fake\n"""\ndef test_demo(): pass\n'),
    ):
        (tmp_path / path).parent.mkdir(parents=True)
        (tmp_path / path).write_bytes(value.replace("\n", "\r\n").encode())
    subprocess.run(["git", "add", "--", _CODE], cwd=tmp_path, check=True)
    with (
        request_context() as rid,
        retrieval_session("核对 Invoice 类", "static"),
        tool_cache.tool_session(),
        patch.object(role_reads, "is_request_tracked", return_value=True),
        patch.object(role_reads, "check_cancellation"),
        patch.object(
            agent_tools,
            "_sandbox",
            side_effect=lambda _, root, verify, jobs: agent_tools._run_jobs(root, verify, jobs),
        ) as sandbox,
    ):
        # 冷读、同批缓存和由其他批次合成的读取均以本轮实际交付为准。
        for hunk in ("2-3", "2-3", "2-2"):
            proof = _PROOF.model_copy(update={"head_hunks": (_CODE + ":" + hunk,)})
            with collect_evidence(role, development=(proof,)):
                material = role_reads.read_changes("fake", tmp_path, rid, role, phase)
            assert material and len(material.parts) == number
            part = material.parts[-1]
            assert part.selector == (_CODE, ":", hunk)
            original = build_source_context(tmp_path, phase, role=role)
            excerpt = build_source_context(tmp_path, phase, role=role, change_parts=material.parts)
            span = "2-3" if hunk == "2-3" else "2"
            marker = f"… L{span} 见变动[{number}]"
            assert marker in excerpt and excerpt.replace(marker, part.text) == original
            assert "1: class Invoice:" in excerpt and "4:     tax_rate" in excerpt
            for field in ("amount: int", "discount: int"):
                assert (excerpt + material.text).count(field) == 1
        assert sandbox.call_count == 3
        for invalid in (
            replace(part, digest="0" * 64),
            replace(part, selector=(_TEST, ":", "2-2")),
            replace(part, text=part.text.replace("= 1", "= 9")),
            replace(part, selector=(_CODE, ":", "3-3")),
        ):
            original = build_source_context(tmp_path, phase, role=role, change_parts=(invalid,))
            assert "2:     amount: int = 1" in original and "见变动[" not in original
        # 目标行相同但文件其他位置已改动，也不可按旧版本折叠。
        (tmp_path / _CODE).write_text(code + "\n# new revision\n", encoding="utf8")
        updated = build_source_context(tmp_path, phase, role=role, change_parts=(part,))
        assert "2:     amount: int = 1" in updated and "见变动[" not in updated


def test_context_priority_and_xml_budget() -> None:
    from unittest.mock import Mock

    from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, get_buffer_string

    from workbench.context.context_compression import estimate_tokens, fit_role_material

    messages: list[BaseMessage] = [
        SystemMessage(content="项目"),
        SystemMessage(content="权限"),
        HumanMessage(content="目标"),
    ]
    prompt = "前缀" + get_buffer_string(messages, format="xml")
    schema = "回执" * 100
    changes = Mock(return_value=ChangeRead("变动<&"))
    sources = Mock(return_value="定位" * 100)
    accepted = Mock()

    def select(room: int, text: str = prompt) -> tuple[str, int, int] | None:
        return fit_role_material(
            messages,
            prompt=text,
            prefix="前缀",
            schema=schema,
            budget=estimate_tokens(prompt + schema) + room,
            changes=changes,
            sources=sources,
            on_sources_fitted=accepted,
        )

    assert select(0) is None and select(1000, "压缩后的输入") is None
    changes.assert_not_called()
    sources.assert_not_called()
    fitted = select(80)
    assert fitted and "变动&lt;&amp;" in fitted[0] and "定位" not in fitted[0]
    assert fitted[2] == estimate_tokens(fitted[0] + schema)
    assert select(fitted[2] - estimate_tokens(prompt + schema)) == fitted
    assert select(fitted[2] - estimate_tokens(prompt + schema) - 1) is None
    accepted.assert_not_called()
    changes.return_value = ChangeRead("变动" * 200)
    sources.return_value = "定位"
    result = select(80)
    assert result and "定位" in result[0] and "变动" not in result[0]
    accepted.assert_called_once_with()
    part = tool_cache.Part("1" * 64, (_CODE, ":", "2-2"), "2: amount = 12")
    changes.return_value = ChangeRead("<" * 40, (part,))
    sources.side_effect = lambda _, parts: "见变动[1]" if parts else "2: amount = 12"
    fallback = select(90)
    assert fallback and "2: amount = 12" in fallback[0] and "见变动" not in fallback[0]
    together = select(500)
    assert together and "见变动[1]" in together[0] and "&lt;" * 40 in together[0]
