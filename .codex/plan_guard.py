"""Validate JobPilot plans at the local Codex hook boundary. No project imports."""

import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import Any

_GUIDE = (
    "JobPilot 需求按 .agents/rules/03-requirements.md 先核实现状。制定或调整开发阶段时，"
    "按影响核对实现、调用方、配置和测试。用单独的 Get-Content 相对路径 或 rg -n 模式 文件"
    "查证，用仓库相对路径引用现有文件。每行用“阶段1、阶段2”等开头，"
    "逐阶段写现状依据、缺口、改动和收益。每个“验证节点”写阶段几完成后、"
    "覆盖成果、入口和通过标准。复用请注明复用依据，变化处补查。"
    "证据不足说明未知、影响和最小验证办法，不编造方案。"
)
_NUMBER = r"[一二三四五六七八九十百零两〇\d]+"
_STAGE = rf"(?:第?{_NUMBER}\s*(?:阶段|期)|阶段\s*{_NUMBER}|phase\s*\d+)"
_ROW = rf"(?m)^[ \t#*|>-]*(?:{_STAGE}[ \t]*[：:、|—]|{_NUMBER}\s*\|)"
_PLAN = re.compile(
    rf"(?m)^[ \t#*|>-]*{_STAGE}[ \t]*[：:、|—]|"
    rf"{_STAGE}[：:].*(?:开发|优化|新增|改造|补充|缺口)|"
    r"阶段\s*\|.*(?:改动|内容|缺口|目标|工作|任务|收益)",
    re.I,
)
_REQUEST = re.compile(
    rf"(?:开发阶段|分阶段|分期开发|开发步骤|阶段计划|开发计划|阶段划分|实施阶段|"
    rf"分成?.{{0,4}}(?:阶段|期)|(?:改成|改为|拆成|调整为)\s*{_NUMBER}\s*期|"
    rf"几个阶段|哪些阶段|怎么分期|阶段怎么|phased? plan|development stages)",
    re.I,
)
_FILE = re.compile(
    r"(?<![.\w/\\-])(?:[a-z]:[/\\])?(?:[.\w-]+[/\\])*[.\w-]+\."
    r"(?:py|tsx?|jsx?|css|html|toml|json|ya?ml|md|lock|ps1|sql|rs|sh|ini|cfg)\b",
    re.I | re.ASCII,
)
# Single read-only shell command. Never interpret or execute model-provided arguments.
_READ = re.compile(r"^\s*(Get-Content|cat|rg|Select-String)\s+([^;&|\x60$<>()\r\n]+)$", re.I)
_WARNING = "JobPilot 计划检查未能完成，请按需求规则人工核对现状、缺口和验证节点。"


def _requests_plan(prompt: str) -> bool:
    if not _REQUEST.search(prompt):
        return False
    if re.search(
        r"(?:不用|不要|无需|别再|不必)[^，。！？\n]*(?:阶段|计划)|每次我让你|"
        r"规则(?:是什么|有哪些|吗|中.{0,8}每次)|(?:什么|哪些|有没有)规则",
        prompt,
    ):
        return False
    if re.search(
        r"制定|拟定|重排|规划|梳理|列出|列一|给出|拆分|改成|改为|调整|怎么分期|几个阶段|哪些阶段",
        prompt,
    ):
        return True
    return not re.search(
        r"规则|为什么|是否每次|进展|进度|做得|完成了|解释|什么是|是什么意思|概念|如何理解",
        prompt,
    )


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _snapshot(root: Path, cwd: Path, name: str) -> tuple[str, bytes] | None:
    path = cwd / name
    try:
        if ".." in path.parts or not path.is_relative_to(root) or path.resolve() != path:
            return None
        relative = path.relative_to(root)
        if any(p.startswith(".") or p == "node_modules" for p in relative.parts):
            return None
        if path.name.lower() in {"agents.md", "skill.md"}:
            return None
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 2_000_000:
            return None
        with path.open("rb") as source:
            if not os.path.samestat(info, os.fstat(source.fileno())):
                return None
            content = source.read(info.st_size + 1)
        if not content or len(content) != info.st_size:
            return None
        return relative.as_posix(), content
    except (OSError, ValueError, RuntimeError):
        return None


def _read_output(response: object) -> str:
    if isinstance(response, dict) and response.get("exit_code") == 0:
        output = response.get("output")
        return output if isinstance(output, str) else ""
    if isinstance(response, str):
        # Unified exec may provide just the truncated command output.
        if re.search(
            r"(?im)^(?:Process exited with code (?!0\b)|Exit code: (?!0\b)|"
            r"Get-Content:|rg: |Select-String:|cat: |fatal: |error: )",
            response,
        ):
            return ""
        return response
    return ""


def _observe(db: sqlite3.Connection, root: Path, turn: str, event: dict[str, Any]) -> None:
    if event.get("tool_name") != "Bash":
        return
    command = event["tool_input"]["command"]
    match = _READ.fullmatch(command.strip())
    if not match:
        return
    output = _read_output(event.get("tool_response"))
    if not output.strip():
        return
    cwd = Path(event.get("tool_cwd") or event["cwd"]).resolve()
    lines = {s.strip() for s in output.splitlines()}
    if match[1].lower() in {"rg", "select-string"}:
        lines |= {re.sub(r"^(?:.*?[:\-])?\d+[:\-]", "", s).strip() for s in lines}
    for name in list(dict.fromkeys(_FILE.findall(match[2])))[:16]:
        snapshot = _snapshot(root, cwd, name)
        if snapshot is None:
            continue
        path, data = snapshot
        if not any(
            len(s.strip()) >= 5 and s.strip() in lines
            for s in data.decode("utf-8-sig", errors="replace").splitlines()
        ):
            continue
        if path.startswith("tests/") or "/tests/" in path or ".test." in path:
            kind = "test"
        elif path.endswith((".toml", ".json", ".yaml", ".yml", ".ini", ".cfg", ".lock")):
            kind = "config"
        elif path.endswith(".md"):
            kind = "docs"
        else:
            kind = "code"
        db.execute(
            "INSERT OR REPLACE INTO evidence VALUES(?,?,?,?)",
            (turn, _digest(path), hashlib.sha256(data).hexdigest(), kind),
        )


def _check_sources(
    db: sqlite3.Connection, root: Path, session: str, turn: str, answer: str
) -> bool:
    can_reuse = bool(re.search("(复用|沿用).{0,8}(证据|依据|上轮|调查|核查)", answer))
    has_source = False
    # A link's display label may be a basename. Check the target only.
    targets = re.sub(r"\[[^\]\n]*\]\(([^)\n]+)\)", r"\1", answer)
    for match in _FILE.finditer(targets):
        name = match[0]
        snapshot = _snapshot(root, root, name)
        if not snapshot:
            # A proposed new file is not evidence. Existing references still require a read.
            prefix = targets[max(0, match.start() - 16) : match.start()]
            if (
                re.search(r"(?:新增|新建|创建)(?:文件)?[\s*：:\x60]*$", prefix)
                and not Path(name).is_absolute()
                and ".." not in Path(name).parts
                and not (root / name).exists()
            ):
                continue
            return False
        path, data = snapshot
        row = db.execute(
            "SELECT kind FROM evidence JOIN turns USING(turn) "
            "WHERE session=? AND path=? AND digest=? AND (turn=? OR (closed AND ?))",
            (session, _digest(path), hashlib.sha256(data).hexdigest(), turn, can_reuse),
        ).fetchone()
        if not row:
            return False
        has_source |= row[0] != "docs"
    return has_source


def _missing_checks(answer: str, requested: bool) -> list[str] | None:
    text = answer.replace("**", "")
    has_plan = bool(_PLAN.search(text))
    if not requested:
        if not has_plan:
            return None
        if re.search("已完成|进行中|未开始|尚未开始|已结束", text) and not re.search(
            "计划|建议|拟|将要|新增|改造|优化|补充|缺口|验证节点|验收节点", text
        ):
            return None
    if not has_plan and (
        re.search("无法判断|尚未核实|不确定|证据不足|无法核实|无需开发|无需分阶段", text)
        and re.search("影响|风险|原因|已满足", text)
        and re.search("验证|核实办法|补查|检查|使用入口", text)
    ):
        return None
    missing = []
    if not re.search(_STAGE, text, re.I):
        missing.append("阶段及具体改动")
    if not re.search("现状|目前|已有|现有|已实现|已启用|已验证|已支持", text):
        missing.append("已核实现状")
    gap = r"缺口|差距|不足|尚未|未覆盖|尚缺|缺少|问题|仍需|未实现|缺乏|仍有|未能|未验证|未启用"
    if not re.search(gap, text):
        missing.append("实际缺口")
    stages = re.split(_ROW, text)[1:]
    if len(stages) > 1:
        for stage in stages:
            details = re.split("验证节点|验收节点", stage)[0]
            if not _FILE.search(details) or not re.search(gap, details):
                missing.append("每个阶段对应的文件依据和具体缺口")
                break
    nodes = re.split(r"验证节点|验收节点", text)[1:]
    if not nodes:
        missing.append("验证节点")
    for node in nodes:
        missing.extend(_check_node(node))
    return list(dict.fromkeys(missing))


def _check_node(text: str) -> list[str]:
    missing = []
    if not re.search(rf"{_STAGE}.{{0,10}}(?:后|结束|完成)|(?:完成|结束).{{0,8}}{_STAGE}", text):
        missing.append("验证时点")
    if not re.search("覆盖|验证范围|验收范围|验证对象", text):
        missing.append("覆盖成果")
    if not re.search(
        r"pytest|JP-\d+|GP-\d+|用例|场景|运行|执行|评测入口|测试命令|验收入口", text, re.I
    ):
        missing.append("验证入口")
    if not re.search(r"通过|达标|成功|不得|不超过|不低于|应当|预期|[≥≤]|[<>]=", text):
        missing.append("通过标准")
    return missing


def _handle(db: sqlite3.Connection, root: Path, event: dict[str, Any]) -> dict[str, Any]:
    session = _digest(str(root) + "\0" + event["session_id"])
    turn = _digest(session + "\0" + event["turn_id"])
    name = event["hook_event_name"]
    if name == "UserPromptSubmit":
        requested = _requests_plan(event["prompt"])
        db.execute("DELETE FROM turns WHERE created < ?", (time.time() - 86400,))
        db.execute(
            "INSERT OR IGNORE INTO turns VALUES(?,?,?,?,0)",
            (turn, session, requested, time.time()),
        )
        return {"hookSpecificOutput": {"hookEventName": name, "additionalContext": _GUIDE}}
    row = db.execute("SELECT requested,closed FROM turns WHERE turn=?", (turn,)).fetchone()
    if not row:
        return {"systemMessage": _WARNING} if name == "Stop" else {}
    if row[1]:
        return {}
    if name == "PostToolUse":
        _observe(db, root, turn, event)
        return {}
    answer = event.get("last_assistant_message") or ""
    missing = _missing_checks(answer, row[0])
    if missing is not None and not _check_sources(db, root, session, turn, answer):
        missing.append("逐项引用可核查的项目文件")
    if missing and not event.get("stop_hook_active"):
        return {
            "decision": "block",
            "reason": "JobPilot 计划缺少" + "、".join(missing) + "。仅在原授权内只读补查。"
            "用单条 Get-Content 相对路径，注明复用依据。逐阶段核实，不能确认时说明影响和"
            "最小验证办法，不执行开发或测试。",
        }
    db.execute("UPDATE turns SET closed=1 WHERE turn=?", (turn,))
    return {"systemMessage": _WARNING + "仍缺少" + "、".join(missing)} if missing else {}


def _run(root: Path) -> dict[str, Any]:
    event = json.load(sys.stdin.buffer)
    if not isinstance(event, dict):
        return {"systemMessage": _WARNING}
    if (
        event.get("agent_id")
        or event.get("agent_type")
        or event.get("hook_event_name")
        not in {
            "UserPromptSubmit",
            "PostToolUse",
            "Stop",
        }
    ):
        return {}
    if not Path(event["cwd"]).resolve().is_relative_to(root):
        return {}
    if not all(isinstance(event.get(k), str) and event[k] for k in ("session_id", "turn_id")):
        return {"systemMessage": _WARNING}
    folder = Path(tempfile.gettempdir()) / "JobPilot"
    folder.mkdir(mode=0o700, exist_ok=True)
    state = folder / "plan-guard.sqlite3"
    if state.resolve() != state or (state.exists() and state.stat().st_nlink != 1):
        return {"systemMessage": _WARNING}
    with closing(sqlite3.connect(state, timeout=1)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(
            "CREATE TABLE IF NOT EXISTS turns(turn TEXT PRIMARY KEY,session TEXT,"
            "requested INTEGER,created REAL,closed INTEGER)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS evidence(turn TEXT REFERENCES turns ON DELETE CASCADE,"
            "path TEXT,digest TEXT,kind TEXT,PRIMARY KEY(turn,path))"
        )
        return _handle(db, root, event)


def main() -> None:
    if os.getenv("JOBPILOT_CODEX_CHILD") or len(sys.argv) != 3 or sys.argv[1] != "--root":
        return
    try:
        root = Path(sys.argv[2])
        if not Path.cwd().is_relative_to(root) or root.resolve() != root:
            return
        if not Path.cwd().resolve().is_relative_to(root):
            return
        result = _run(root)
    except (ValueError, TypeError, KeyError, AttributeError, OSError, sqlite3.Error, RuntimeError):
        result = {"systemMessage": _WARNING}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
