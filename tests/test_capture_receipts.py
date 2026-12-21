"""使用模拟 CLI 回显区分已准备、已签收和同参数完整重查。"""

import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import test_capture_material
from test_capture_material import Records, _answer
from test_material_delivery import _ARGS, _DIFF, _READ
from test_swe_driver import _invoke_once, _long_search_result, _queue_tool, _reader

from backend.config import DevelopmentLogSettings
from workbench.agents import Role
from workbench.evaluation.material_usage import measure_materials
from workbench.logger import (
    agent_call_context,
    configure_llm_logging,
    log_event,
    request_context,
    shutdown_llm_logging,
)
from workbench.logger.swe_tools import estimate_output_tokens
from workbench.models import material_selection, swe_driver
from workbench.models.codex_workspace import evaluation_workspace
from workbench.monitor.backend.monitor_events import MonitorEvent
from workbench.retrieval.project_ranking import retrieval_session
from workbench.tools import agent_tools, search_delivery
from workbench.tools.tool_reply import decode_reply

client_fixture = test_capture_material.client
record_fixture = test_capture_material.records


@pytest.mark.parametrize(
    ("name", "event"), [("read_batch", "material.reread"), ("git_diff", "material.diff_reread")]
)
def test_material_recheck_without_samples(
    tmp_path: Path, client_fixture: Mock, name: str, event: str
) -> None:
    source = name == "read_batch"
    args: dict[str, object] = dict(_ARGS) if source else {}
    text = _READ if source else _DIFF
    original = agent_tools._result(text, name=name)
    changed = agent_tools._result(
        text.replace("a", "z") if source else text.replace("old", "was"), name=name
    )
    role = Role.BACKEND_DEVELOPER
    client_fixture.return_value = _answer("[1]")
    configure_llm_logging(DevelopmentLogSettings(directory=tmp_path))
    try:
        with (
            request_context() as request,
            agent_call_context(request, role) as call,
            patch.object(material_selection, "log_event", log_event),
            evaluation_workspace("gpt-test", runtime_policy=True) as root,
            material_selection.use_gemma_material(True),
            patch.object(swe_driver, "is_request_tracked", return_value=True),
            patch.object(swe_driver, "check_cancellation"),
            patch.object(
                agent_tools,
                "call_read_batch",
                side_effect=[[original], [changed], [original], [original], [original]],
            ),
        ):
            reader = _reader(root, role, evaluation=False)
            assert decode_reply(name, _invoke_once(reader, name, args)).truncated
            assert _invoke_once(reader, name, args) == changed
            _invoke_once(reader, name, args, contentItems=changed["contentItems"])
            assert event not in (tmp_path / "llm.jsonl").read_text(encoding="utf-8")
            full = _invoke_once(reader, name, args)
            assert full == original
            assert _invoke_once(reader, name, args) == original
    finally:
        shutdown_llm_logging()
    client_fixture.assert_called_once()
    log = (tmp_path / "llm.jsonl").read_text(encoding="utf-8")
    assert "calculate(" not in log and "demo.py" not in log and "+new" not in log
    assert "tool-0" not in log and "tool-4" not in log
    events = [MonitorEvent.model_validate_json(row) for row in log.splitlines()]
    tools = [row for row in events if row.event == "tool.completed"]
    assert [row.item_id for row in tools] == [f"item_{i}" for i in range(5)]
    kind = "material.read" if source else "material.diff"
    [delivered] = [row for row in events if row.event == kind and row.before_tokens is not None]
    matches = [row for row in events if row.event == event]
    assert len(matches) == 2
    for row in [delivered, *matches]:
        assert row.request_id == request and row.agent_call_id == call and row.role == role
        assert row.item_id == tools[0].item_id
        assert row.elapsed_ms is None and row.gemma_tokens is None
    assert delivered.before_tokens == estimate_output_tokens(full["contentItems"][0]["text"])
    assert all(row.after_tokens == delivered.before_tokens for row in matches)
    total = measure_materials(events).total
    assert total.deliveries == total.reread_deliveries == 1
    assert total.rereads == 2 and total.reread_tokens == 2 * delivered.before_tokens


@pytest.mark.parametrize("name", ["search_code", "read_batch"])
@pytest.mark.parametrize("confirmed", [True, False])
def test_uses_only_confirmed_tool_replies(
    client_fixture: Mock, record_fixture: Records, name: str, confirmed: bool
) -> None:
    search = name == "search_code"
    original = _long_search_result() if search else agent_tools._result(_READ, name=name)
    args: dict[str, object] = {"query": "lookup"} if search else dict(_ARGS)
    client_fixture.return_value = _answer("[1]")
    with (
        evaluation_workspace("gpt-test", runtime_policy=True) as root,
        retrieval_session("定位查询函数", "gemma_code"),
        material_selection.use_gemma_material(True),
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        patch.object(swe_driver, "check_cancellation"),
        patch.object(search_delivery, "has_public_paths", return_value=True),
        patch.object(agent_tools, "call_read_batch", side_effect=lambda *_: [original]),
    ):
        reader = _reader(root, Role.BACKEND_DEVELOPER, evaluation=False)
        echo = {} if confirmed else {"contentItems": original["contentItems"]}
        assert decode_reply(name, _invoke_once(reader, name, args, **echo)).truncated
        assert _invoke_once(reader, name, args) == original
    client_fixture.assert_called_once()
    keys = [row["decision"] for row in record_fixture if row["event"] == "candidate"]
    assert len(keys) == 1
    uses = [r for r in record_fixture if r["event"] == "use" and r["decision"] == keys[0]]
    if confirmed:
        assert [r["action"] for r in uses][-2:] == ["delivered", "reread"]
        assert uses[-2]["before"] > uses[-2]["after"]
    else:
        assert uses[-1]["action"] == "rejected"
        assert not any(r["action"] in ("reread", "delivered") for r in uses)


def test_parallel_read_started_before_first_echo_is_not_a_reread(
    client_fixture: Mock, record_fixture: Records
) -> None:
    args: dict[str, object] = dict(_ARGS)
    original = agent_tools._result(_READ, name="read_batch")
    client_fixture.return_value = _answer("[1]")
    with (
        evaluation_workspace("gpt-test", runtime_policy=True) as root,
        retrieval_session("定位查询函数", "gemma_code"),
        material_selection.use_gemma_material(True),
        patch.object(swe_driver, "is_request_tracked", return_value=True),
        patch.object(swe_driver, "check_cancellation"),
        patch.object(agent_tools, "call_read_batch", side_effect=lambda *_: [original]),
    ):
        reader = _reader(root, Role.BACKEND_DEVELOPER, evaluation=False)
        _, first = _queue_tool(reader, "read_batch", args)
        reader.flush_reads()
        first["item"].update(json.loads(reader.pending)["result"], status="completed")
        reader.pending = b""
        _, second = _queue_tool(reader, "read_batch", args)
        reader.receive(json.dumps(dict(method="item/completed", params=first)).encode())
        reader.flush_reads()
        assert json.loads(reader.pending)["result"] == original
        second["item"].update(original, status="completed")
        reader.receive(json.dumps(dict(method="item/completed", params=second)).encode())
    actions = [r["action"] for r in record_fixture if r["event"] == "use"]
    assert "delivered" in actions and "reread" not in actions
