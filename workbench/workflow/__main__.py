"""向仍访问旧工作流命令的调用方返回退役状态。"""

import sys

from .entry import run_development


def main() -> int:
    result = run_development("")
    sys.stdout.buffer.write((result.model_dump_json() + "\n").encode("utf-8"))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
