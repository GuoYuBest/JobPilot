"""使用模拟 CLI 回显区分已准备、已签收和同参数完整重查。"""

import json
from unittest.mock import Mock, patch

import pytest
import test_capture_material
from test_capture_material import Records, _answer
from test_material_delivery import _ARGS, _READ
from test_swe_driver import _invoke_once, _long_search_result, _queue_tool, _reader

from workbench.agents import Role
from workbench.models import material_selection, swe_driver
from workbench.models.codex_workspace import evaluation_workspace
from workbench.retrieval.project_ranking import retrieval_session
from workbench.tools import agent_tools, search_delivery
from workbench.tools.tool_reply import decode_reply

client_fixture = test_capture_material.client
record_fixture = test_capture_material.records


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
