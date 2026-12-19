"""只读合成对照：一次父推理，两个独立分支。不会启动开发任务。"""

import argparse
import json
import logging
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from langchain_core.messages import HumanMessage, get_buffer_string
from pydantic import BaseModel, ConfigDict

from backend.config import get_development_settings
from workbench.logger import configure_llm_logging, is_request_tracked, log_event, request_context
from workbench.logger.codex_events import CodexEvents
from workbench.logger.swe_usage import Sample, TurnMeter
from workbench.models.codex_workspace import (
    build_child_environment,
    codex_command,
    configured_codex_model,
    evaluation_workspace,
    resolve_codex_cli,
)
from workbench.models.fork_warmup import Ack, confirm_parent, isolated_command, run_confirmation
from workbench.models.swe_driver import _Session, fork_session
from workbench.tools.file_snapshot import read_snapshot


class _Accepted(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    accepted: bool


def _probe(command: list[str], root: Path, env: dict[str, str]) -> list[Sample]:
    # 每次生成新的公共标记。两条分支使用不同文本，避免第二条复用第一条的完整问题。
    common = get_buffer_string(
        [HumanMessage(content=f"合成对照 {uuid4().hex}。只按输出格式返回真值，禁止调用工具。")],
        format="xml",
    )
    with fork_session() as home:
        command = isolated_command(command, home)
        parent = confirm_parent(command, root, env, common, TurnMeter())
        rows = [parent.meter.samples[0]]
        path = parent.history_path
        if not path:
            raise ValueError("缺少公共历史")
        digest = sha256(read_snapshot(path, 4 * 1024**2)).digest()
        seen = {parent.thread_id}
        for label, schema in (("甲", Ack), ("乙", _Accepted)):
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
            rows.append(run_confirmation(session, env, schema))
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
