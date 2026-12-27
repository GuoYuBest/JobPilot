"""旧工作台对话命令在接收用户输入之前返回退役结果。"""

import io
import json
import sys
from unittest.mock import Mock

import pytest

from workbench.workflow import __main__ as cli


@pytest.mark.parametrize(
    "args",
    [[], ["--chat"], ["--simple-chat"], ["--simple-chat", "--execute"], ["--agent", "gemma"]],
)
def test_legacy_chat_commands_do_not_read_input_or_route(
    args: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    stdin = Mock()
    stdout = io.BytesIO()
    monkeypatch.setattr(sys, "argv", ["workflow", *args])
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", Mock(buffer=stdout))

    assert cli.main() == 1

    reply = json.loads(stdout.getvalue())
    assert reply["status"] == "unavailable" and reply["roles"] == []
    assert reply["request_id"] is None
    assert "退役" in reply["message"]
    stdin.buffer.read.assert_not_called()
