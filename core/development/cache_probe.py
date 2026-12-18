"""只读合成对照：一次父推理，两个独立分支。不会启动开发任务。"""

import argparse
import json
import logging
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from langchain_core.messages import HumanMessage, get_buffer_string
from pydantic import BaseModel, ConfigDict

from backend.config import get_development_settings
from core.file_snapshot import read_snapshot
from core.intent.output_schema import render_output_schema
from core.logger import configure_llm_logging, is_request_tracked, log_event, request_context
from core.logger.codex_events import CodexEvents
from core.roles import Role

from .codex_model import (
    build_child_environment,
    codex_command,
    configured_codex_model,
    evaluation_workspace,
    resolve_codex_cli,
)
from .swe_driver import _exchange, _finish, _open_child, _Session, fork_session, prepare_fork
from .swe_usage import Sample, TurnMeter


class _Ack(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    ack: bool


class _Accepted(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    accepted: bool


def _run_once(session: _Session, env: dict[str, str], schema: type[BaseModel]) -> Sample:
    if session.can_write or not is_request_tracked(session.request_id):
        raise ValueError("探针要求只读且监测有效")
    session.turn["outputSchema"] = json.loads(render_output_schema(schema))
    with ExitStack() as stack:
        child = _open_child(stack, session, env)
        _exchange(child, session, warning_seconds=30, timeout=90)
        _finish(child)
    meter = session.meter
    if (
        not session.events.has_completed
        or session.events.has_failed
        or not is_request_tracked(session.request_id)
        or meter.context_tokens is None
        or len(meter.samples) != 1
        or meter.tool_counts is None
        or meter.tool_counts["total"]
        or not all(schema.model_validate_json(session.reply).model_dump().values())
    ):
        raise ValueError("无法确认单次无工具推理及用量")
    return meter.samples[0]


def _probe(command: list[str], root: Path, env: dict[str, str]) -> list[Sample]:
    # 每次生成新的公共标记。两条分支使用不同文本，避免第二条复用第一条的完整问题。
    common = get_buffer_string(
        [HumanMessage(content=f"合成对照 {uuid4().hex}。只按输出格式返回真值，禁止调用工具。")],
        format="xml",
    )
    with fork_session() as home:
        # 将恢复和分叉产生的本地索引留在本次临时目录，不写入日常会话索引。
        local = json.dumps(str(home), ensure_ascii=False)
        command = [
            *command[:-1],
            "-c",
            f"sqlite_home={local}",
            "-c",
            f"log_dir={local}",
            "--disable",
            "shell_tool",
            "-",
        ]
        parent = _Session(
            command,
            root,
            (common + "公共确认，唯一字段为 true。").encode(),
            CodexEvents(Role.PROJECT_MANAGER),
            TurnMeter(),
            common,
            standard_tools=True,
        )
        prepare_fork(parent, warning_seconds=10, timeout=20)
        path = parent.history_path
        if not path:
            raise ValueError("缺少公共历史")
        # 只恢复本次临时目录中的父历史，不将登录文件放入临时目录。
        parent.resume_source = True
        parent.tools.clear()
        parent.tool_names.clear()
        rows = [_run_once(parent, env, _Ack)]
        raw = read_snapshot(path, 4 * 1024**2)
        tail = json.loads(raw.splitlines()[-1])
        if (
            tail["type"] != "event_msg"
            or tail["payload"]["type"] != "task_complete"
            or tail["payload"]["turn_id"] != parent.turn_id
        ):
            raise ValueError("未确认父轮完成，停止分叉")
        digest = sha256(raw).digest()
        seen = {parent.thread_id}
        for label, schema in (("甲", _Ack), ("乙", _Accepted)):
            if sha256(read_snapshot(path, 4 * 1024**2)).digest() != digest:
                raise ValueError("父历史发生变化")
            session = _Session(
                command,
                root,
                f"分支{label}，禁止调用工具，唯一字段为 true。".encode(),
                CodexEvents(None),
                TurnMeter(),
            )
            session.parent_id, session.history_path = parent.thread_id, path
            session.inherit_usage(parent)
            rows.append(_run_once(session, env, schema))
            if session.thread_id in seen:
                raise ValueError("子线程重复")
            seen.add(session.thread_id)
        return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--execute", action="store_true", required=True, help="实际发送三轮合成请求"
    )
    parser.parse_args()
    settings = get_development_settings()
    configure_llm_logging(settings.logging)
    model = configured_codex_model()
    with request_context() as request_id:
        log_event("request.started", "开始只读缓存对照")
        try:
            with evaluation_workspace(model) as root:
                _, command = codex_command(resolve_codex_cli(settings), False)
                command.extend(
                    [
                        "--enable",
                        "compress_skill_paths",
                        "--disable",
                        "sleep_tool",
                        "-c",
                        "project_doc_max_bytes=0",
                        "-",
                    ]
                )
                rows = _probe(command, root, build_child_environment())
        except Exception:
            log_event("request.failed", "缓存对照中断", level=logging.ERROR, exc_info=True)
            raise SystemExit(f"缓存对照未完成，请核查请求 {request_id}，禁止自动重发") from None
        log_event("request.finished", "只读缓存对照结束")
        if not is_request_tracked(request_id):
            raise SystemExit(f"缓存对照已执行但监测收尾失败，请核查 {request_id}，禁止重发")
    print(
        json.dumps(
            dict(
                request_id=request_id,
                model=model,
                results={
                    key: row._asdict()
                    for key, row in zip(("parent", "same", "changed"), rows, strict=True)
                },
            )
        )
    )


if __name__ == "__main__":
    main()
