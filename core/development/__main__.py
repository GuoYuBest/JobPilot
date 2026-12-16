"""从标准输入接收一条 UTF-8 开发请求，标准输出只写一份 JSON 结果。"""

import argparse
import sys

from pydantic import ValidationError

from core.intent import RouteResult

from . import ChatRequest, run_development


def main() -> int:
    parser = argparse.ArgumentParser(
        description="将标准输入中的开发请求交给本机 Codex", allow_abbrev=False
    )
    parser.add_argument("--execute", action="store_true", help="本次明确授权执行项目改动")
    parser.add_argument("--chat", action="store_true", help="读取 Codex 对话的 JSON 需求和相关上文")
    args = parser.parse_args()
    try:
        payload = sys.stdin.buffer.read().decode("utf-8-sig")
        text = ChatRequest.model_validate_json(payload) if args.chat else payload
    except UnicodeDecodeError:
        result = RouteResult(status="error", message="请使用 UTF-8 编码输入开发需求。")
    except ValidationError:
        result = RouteResult(status="error", message="对话输入格式无效，仅接受本轮原文和相关上文。")
    else:
        try:
            result = run_development(text, execute=args.execute)
        except (OSError, ValueError):
            result = RouteResult(status="error", message="开发入口初始化失败，请检查配置和日志。")
    sys.stdout.buffer.write((result.model_dump_json() + "\n").encode("utf-8"))
    return 1 if result.status in ("unavailable", "error") else 0


if __name__ == "__main__":
    raise SystemExit(main())
