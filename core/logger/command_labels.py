"""只识别命令位置上的已知程序和操作，不执行脚本或返回参数。"""

import re
import shlex
from io import StringIO
from itertools import chain
from pathlib import PureWindowsPath

_SHELL_OPTIONS = {
    "powershell": ("-command", "-c"),
    "pwsh": ("-command", "-c"),
    "bash": ("-c", "-lc"),
    "sh": ("-c", "-lc"),
    "zsh": ("-c", "-lc"),
    "cmd": ("/c",),
}
_COMMANDS = {
    name.casefold(): name
    for name in (
        *_SHELL_OPTIONS,
        "git",
        "rg",
        "uv",
        "python",
        "python3",
        "pytest",
        "ruff",
        "mypy",
        "node",
        "npm",
        "npx",
        "tsc",
        "cat",
        "ls",
        "grep",
        "Get-Content",
        "Get-ChildItem",
        "Get-Item",
        "Get-Location",
        "Get-Command",
        "Get-Process",
        "Get-Date",
        "Get-FileHash",
        "Select-String",
        "Test-Path",
        "Set-Content",
        "Add-Content",
        "New-Item",
        "Remove-Item",
        "Copy-Item",
        "Move-Item",
        "Set-Location",
        "Invoke-RestMethod",
        "Invoke-WebRequest",
    )
}
COMMAND_NAMES = frozenset(_COMMANDS.values())
_CHECKS = ("pytest", "mypy", "ruff", "ruff check", "ruff format", "ruff format --check")
_PYTHON = tuple(f"{python} -m {module}" for python in ("python", "python3") for module in _CHECKS)
_ACTIONS = {
    *COMMAND_NAMES.difference(_SHELL_OPTIONS),
    *_CHECKS,
    *_PYTHON,
    *(f"uv run {task}" for task in (*_CHECKS, *_PYTHON, "python", "python3")),
    "uv run",
    "uv sync",
    "uv lock",
    "uv lock --check",
    "uv add",
    "uv remove",
    *(
        f"git {cmd}"
        for cmd in (
            "status",
            "diff",
            "show",
            "log",
            "rev-parse",
            "ls-files",
            "branch",
            "grep",
            "add",
            "commit",
            "fetch",
            "push",
            "pull",
            "checkout",
            "switch",
        )
    ),
    "git diff --check",
    "rg --files",
    "node --test",
    "npx tsc",
    "npm ci",
    "npm install",
    "npm test",
    "npm run",
    "npm run build",
    "npm run test",
    "npm run lint",
    "npm run check",
    "npm run typecheck",
}
_MAX_ACTIONS = 3
_ACTION_SEPARATOR = "、"
_SEPARATORS = ";&|\n"


def is_command_action(name: object, value: str) -> bool:
    """日志写入与接口回读共用，同一标签不能重复或拼入命令参数。"""
    labels = value.split(_ACTION_SEPARATOR, _MAX_ACTIONS)
    return (
        len(labels) <= _MAX_ACTIONS
        and len(set(labels)) == len(labels)
        and all(label in _ACTIONS for label in labels)
        and labels[0].partition(" ")[0] == name
    )


def _program_name(token: str) -> str | None:
    token = token.strip("\"'")
    if "=" in token or "://" in token or token.endswith(("/", "\\")):
        return None
    return _COMMANDS.get(PureWindowsPath(token).name.casefold().removesuffix(".exe"))


def _unwrap_shell(command: str) -> tuple[str | None, str]:
    # Windows CLI 也可能在未加引号的绝对路径中包含 Program Files。
    command = re.sub(
        r"(?i)^[a-z]:[\\/]Program Files[\\/]PowerShell[\\/][\w.-]+[\\/]pwsh\.exe\s+",
        "pwsh ",
        command,
    )
    stream = StringIO(command)
    lexer = shlex.shlex(stream, posix=False)
    lexer.whitespace_split = True
    lexer.commenters = ""
    program = _program_name(next(lexer, ""))
    if not program or program not in _SHELL_OPTIONS:
        return None, command
    option = next(lexer, "")
    if program in ("powershell", "pwsh", "cmd"):
        flags = ("/d", "/s") if program == "cmd" else ("-noprofile", "-nologo", "-noninteractive")
        option = option.casefold()
        while option in flags or (program != "cmd" and option == "-executionpolicy"):
            if option == "-executionpolicy":
                next(lexer, "")
            option = next(lexer, "").casefold()
    if option not in _SHELL_OPTIONS[program]:
        return program, ""
    body = stream.read().strip()
    if len(body) >= 2 and body[0] in "\"'" and body[-1] == body[0]:
        quote = body[0]
        body = body[1:-1]
        if quote == '"':
            body = body.replace('\\"', '"')
    return program, body


def is_simple_search(command: object) -> bool:
    """只认单独的 rg，不从管道、重定向、脚本或多个命令推断退出码归属。"""
    if not isinstance(command, str) or len(command) > 4096:
        return False
    try:
        shell, body = _unwrap_shell(command.strip())
    except ValueError:
        return False
    if shell not in (None, "pwsh", "powershell"):
        return False
    return bool(
        re.fullmatch(
            r"""(?i)rg(?:\.exe)?(?:[ \t]+(?:[\w./:\\-]+|'[^'\r\n\x00]+'|"[\w ./:\\-]+"))+""",
            body,
        )
    )


def _identify_action(words: list[str]) -> str | None:
    if len(words) >= 3 and words[1] == "=" and re.fullmatch(r"\$[\w:]+", words[0]):
        if words[2].startswith(("'", '"')):
            return None
        words = words[2:]
    if not words:
        return None
    program = _program_name(words[0])
    if not program or program in _SHELL_OPTIONS:
        return None
    # 只跳过已知位置的选项。遇到自由参数立即停止，不在后续参数中搜工具名。
    action = program
    index = 1
    while index < len(words):
        word = words[index].strip("\"'")
        if (action, word) in {("git", "-C"), ("npm", "--prefix"), ("uv run", "--project")}:
            index += 2
            continue
        if (
            action in ("uv", "uv run")
            and word in ("--locked", "--no-cache", "--frozen", "--no-sync")
        ) or (action == "git" and word == "--no-pager"):
            index += 1
            continue
        if action in ("python", "python3", "uv run python", "uv run python3") and word == "-m":
            if index + 1 >= len(words):
                break
            index += 1
            word = "-m " + words[index]
        if f"{action} {word}" not in _ACTIONS:
            break
        action += " " + word
        index += 1
    return action


def _parse_actions(command: object, limit: int | None) -> tuple[str | None, list[str]]:
    if not isinstance(command, str) or len(command) > 4096 or "\0" in command:
        return None, []
    shell = None
    try:
        shell, body = _unwrap_shell(command.strip().removeprefix("& ").lstrip())
        # 不把传给其他程序的 PowerShell 多行字面量当作可执行语句。
        body = re.sub(r"""(?ms)@(["'])\r?\n.*?^\1@""", " _ ", body)
        lexer = shlex.shlex(body, posix=False, punctuation_chars=_SEPARATORS + "=")
        lexer.whitespace_split = True
        lexer.whitespace = " \t\r"
        actions: list[str] = []
        words: list[str] = []
        for word in chain(lexer, (";",)):
            if word.strip(_SEPARATORS):
                words.append(word)
                continue
            if (action := _identify_action(words)) and action not in actions:
                actions.append(action)
            words.clear()
            if len(actions) == limit:
                break
        if actions:
            return actions[0].partition(" ")[0], actions
    except ValueError:
        # 引号不完整时不把后续片段误认成命令。
        pass
    return shell, []


def parse_command(command: object) -> tuple[str | None, str | None]:
    """日志标签仅概括前三个可识别操作，不声称复合命令中的每步都已经执行。"""
    name, actions = _parse_actions(command, _MAX_ACTIONS)
    return name, _ACTION_SEPARATOR.join(actions) or None


def command_actions(command: object) -> list[str]:
    """计量只取固定词表中的去重操作，不使用日志的展示上限。"""
    return _parse_actions(command, None)[1]
