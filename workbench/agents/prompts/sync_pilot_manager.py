"""将项目经理 Markdown 提示词同步到 Codex 原生角色配置。"""

import argparse
import json
import sys
import tomllib
from pathlib import Path
from tempfile import NamedTemporaryFile

_SOURCE = Path(__file__).with_name("pilot-manager.md")
_TARGET = _SOURCE.parents[1] / "pilot-manager.toml"
_START = "# BEGIN GENERATED INSTRUCTIONS"
_END = "# END GENERATED INSTRUCTIONS"
_FIELD = "developer_instructions"


def _render_config(config: str, prompt: str) -> str:
    newline = "\r\n" if "\r\n" in config else "\n"
    before, start, rest = config.partition(_START + newline)
    generated, end, after = rest.partition(_END + newline)
    if not start or not end:
        raise ValueError("缺少提示词生成区标记")
    assignment = generated.removesuffix(newline)
    if (
        assignment == generated
        or "\r" in assignment
        or "\n" in assignment
        or not assignment.startswith(f"{_FIELD} = ")
    ):
        raise ValueError("提示词生成区只允许单行提示词设置")
    previous_settings = tomllib.loads(before + after)
    if _FIELD in previous_settings:
        raise ValueError("提示词设置不能出现在生成区外")
    literal = json.dumps(prompt, ensure_ascii=False).replace("\x7f", "\\u007f")
    updated = f"{before}{start}{_FIELD} = {literal}{newline}{end}{after}"
    new_settings = tomllib.loads(updated)
    if new_settings.pop(_FIELD, None) != prompt or new_settings != previous_settings:
        raise ValueError("同步结果与提示词或原角色设置不一致")
    return updated


def _replace_config(path: Path, original: bytes, content: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as file:
        file.write(content)
        file.close()
        if path.read_bytes() != original:
            raise ValueError("角色配置已变更，请重新核对")
        Path(file.name).replace(path)


def main(argv: list[str] | None = None) -> int:
    """重新生成角色提示词，或以只读方式检查同步状态。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="只检查是否同步")
    args = parser.parse_args(argv)
    try:
        prompt = _SOURCE.read_text(encoding="utf-8")
        if not prompt.strip():
            raise ValueError("项目经理提示词不能为空")
        original = _TARGET.read_bytes()
        updated = _render_config(original.decode("utf-8"), prompt).encode("utf-8")
        if updated == original:
            return 0
        if args.check:
            print("项目经理提示词尚未同步，请运行同一命令并省略 --check。", file=sys.stderr)
            return 1
        _replace_config(_TARGET, original, updated)
    except tomllib.TOMLDecodeError:
        print("无法同步项目经理提示词，角色 TOML 配置无效。", file=sys.stderr)
        return 1
    except UnicodeError:
        print("无法同步项目经理提示词，文件须使用 UTF-8。", file=sys.stderr)
        return 1
    except ValueError as error:
        print(f"无法同步项目经理提示词，{error}。", file=sys.stderr)
        return 1
    except OSError:
        print("无法读取或更新项目经理提示词文件。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
