"""从标准输入接收一条 UTF-8 开发请求，标准输出只写一份 JSON 结果。"""

import argparse
import os
import sys
from contextlib import nullcontext

from pydantic import ValidationError

from backend.config import get_development_settings
from workbench.capture.session import development_cli
from workbench.knowledge.runtime import development_knowledge
from workbench.models.codex_workspace import in_evaluation
from workbench.workflow.entry import ChatRequest, run_development
from workbench.workflow.intent import RouteResult


def _read_chat(payload: str) -> ChatRequest:
    planning_json = os.environ.pop("JOBPILOT_HOST_PLANNING_JSON", None)
    session_id = os.environ.get("CODEX_THREAD_ID")
    if session_id is not None:
        try:
            if not get_development_settings().context.enabled:
                session_id = None
        except (OSError, ValueError) as error:
            raise OSError("开发配置加载失败") from error
    return ChatRequest.from_host(payload, session_id=session_id, planning_json=planning_json)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="将标准输入中的开发请求交给工作台 Agent", allow_abbrev=False
    )
    parser.add_argument("--agent", choices=("codex", "gemma"), help=argparse.SUPPRESS)
    parser.add_argument(
        "--test-target",
        action="append",
        default=[],
        help=argparse.SUPPRESS,
    )
    parser.add_argument("--execute", action="store_true", help="本次明确授权执行项目改动")
    parser.add_argument(
        "--verify-frontend",
        action="store_true",
        help="另授权本次监测台前端全量验证，须配合 --execute",
    )
    parser.add_argument(
        "--codex-rag",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="已授权的 Codex 开发默认按需检索开发知识，使用 --no-codex-rag 可关闭本次检索",
    )
    chat = parser.add_mutually_exclusive_group()
    chat.add_argument("--chat", action="store_true", help="读取 Codex 对话的 JSON 需求和相关上文")
    chat.add_argument("--simple-chat", action="store_true", help="由项目经理一次理解并规划新对话")
    args = parser.parse_args()
    try:
        payload = sys.stdin.buffer.read().decode("utf-8-sig")
        text = _read_chat(payload) if args.chat or args.simple_chat else payload
    except UnicodeDecodeError:
        result = RouteResult(status="error", message="请使用 UTF-8 编码输入开发需求。")
    except ValidationError:
        result = RouteResult(status="error", message="对话输入或宿主元数据格式无效。")
    except OSError:
        result = RouteResult(status="error", message="开发入口初始化失败，请检查配置和输入。")
    else:
        try:
            use_knowledge = (
                args.codex_rag
                and not args.simple_chat
                and args.execute
                and not args.test_target
                and not in_evaluation()
                and args.agent in (None, "codex")
            )
            with development_knowledge() if use_knowledge else nullcontext():
                result = run_development(
                    text,
                    execute=args.execute,
                    verify_frontend=args.verify_frontend,
                    agent=args.agent,
                    test_targets=tuple(args.test_target),
                    project_manager_first=args.chat,
                    simple_chat=args.simple_chat,
                )
        except (OSError, ValueError):
            result = RouteResult(status="error", message="开发入口初始化失败，请检查配置和日志。")
    sys.stdout.buffer.write((result.model_dump_json() + "\n").encode("utf-8"))
    return 1 if result.status in ("unavailable", "error") else 0


if __name__ == "__main__":
    with development_cli():
        raise SystemExit(main())
