"""Check JobPilot project advice at the local Codex hook boundary. No project imports."""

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
from enum import IntFlag
from pathlib import Path
from typing import Any


class _Check(IntFlag):
    BASIC = 0
    PLAN = 1
    DESIGN = 2
    PERFORMANCE = 4
    FACT = 8
    EXEMPT = 16
    RESET = 32
    RULE = 64


_GUIDE = (
    "JobPilot 先核实现状。按需用单条 Get-Content 或 rg -n 模式 文件 查实现、配置、测试，"
    "引用已读文件相对路径。区分实现、启用和实测。建议说明已有能力与缺口。"
    "复用请注明复用依据，变化处补查。证据不足说明未知、影响和最小验证办法，勿推断。"
)
_EXTRA = {
    _Check.DESIGN: "方案说明可行性和风险。",
    _Check.PERFORMANCE: "优化说明瓶颈、可比基线、预期收益，引用实测报告。无数据不估数字。",
    _Check.PLAN: (
        "每行用阶段1等编号，逐项写现状依据、缺口、改动和收益。"
        "每个验证节点列阶段几完成后、覆盖成果、入口和通过标准。"
    ),
}
_FACT = re.compile(r"进度|进展|状态|做到哪|做得如何|是否|是不是|有没有|已经|支持吗|规则|启用了吗")
_DESIGN = re.compile(
    r"技术方案|方案.{0,10}(?:合理|可行|风险|如何|怎么样|评估|行吗)|"
    r"评估.{0,10}(?:方案|架构|设计)|可行吗|合理吗|建议(?:方案|采用|改用|引入|切换到)|架构设计",
    re.I,
)
_PERF = re.compile(
    r"性能优化|性能瓶颈|怎么优化|如何优化|优化效果|提速|降本|"
    r"(?:性能|token|耗时|响应(?:次数|轮次|频次|速度)|延迟|吞吐|开销|成本)[^，,。；;！？\n]{0,16}"
    r"(?:降低|节省|减少|优化|过高|提[升高]|太慢|下降)|"
    r"(?:优化|降低|减少|节省|提[升高]|压缩|缩短)[^，,。；;！？\n]{0,16}"
    r"(?:性能|token|耗时|响应|延迟|吞吐|开销|成本)|performance optimi[sz]ation",
    re.I,
)
_FOLLOW = re.compile(r"^(?:那|这个|这样|继续|接着|再说|上面|刚才|前面|为什么|按这个|还有|具体)")
_PROJECT = re.compile(
    r"我们|咱们|你们|本地|项目|JobPilot|代码库|当前|现有|仓库|建议|方案|需求|计划|帮我|"
    r"继续|该怎么改|这个功能|上轮|刚才|JP-\d+|our project|this repo",
    re.I,
)
_SOCIAL = re.compile(
    r"(?:你好|您好|早上好|晚上好|谢谢(?:你)?|多谢|辛苦了|再见|收到|明白了|好的?|嗯+|"
    r"hi|hello|thank(?:s| you)|ok|bye)[啊啦呀！!。.…\s]*",
    re.I,
)
_GENERAL = re.compile(
    r"(?:什么是|什么叫|(?:可以|请)?(?:解释|介绍)(?:一下)?|科普一下|怎么查看帮助)"
    r"[^，,。？！!?；;：:\n]{0,40}|[^，,。？！!?；;：:\n]{1,30}(?:是什么意思|是什么|的定义)|"
    r"what (?:is|are) [\w -]+",
    re.I,
)
_RULES = {"AGENTS.md", ".agents/rules/03-requirements.md"}
_GUARD = {".codex/plan_guard.py", ".codex/managed-hooks.json", ".codex/README.md"}
_VALUE = re.compile(r"(?<![\w.-])\d+(?:\.\d+)?(?:[%％]|倍)?", re.ASCII)
_QUALITY_TARGET = re.compile(
    r"(?:覆盖率|通过率|正确率|准确率|成功率|合格率|验收阈值|通过标准)"
    r"[\s:：≥≤<>=]*(?:不低于|至少|达到|不少于|高于|为)?\s*\d+(?:\.\d+)?\s*[%％]"
)
_GAIN = re.compile(
    r"\d+(?:\.\d+)?\s*[%％倍]|(?:节省|提速|减少|降低|缩短|提升|加快|优化到|下降|降至|省下)"
    r"[^，。；\n]{0,14}\d+(?:\.\d+)?\s*(?:ms|秒|次|轮|tokens?|毫秒)",
    re.I,
)
_ENABLED = re.compile(r"(?<![未否非])(?:已(?:经)?(?:启用|开启|生效)|正在运行|默认开启)")
_MEASURED = re.compile(
    r"(?<![未没])(?:已(?:经)?(?:验证|实测)|实测通过|实测提升|验证通过|"
    r"(?:测试|评测|验收)(?:都|全部|均)?已(?:经)?通过)"
)
_ACTIVE = re.compile(
    r"(?:^|[{,])\s*[\x22']?(?:(?:enabled|active|running|启用|开启|生效)"
    r"[\x22']?\s*[:=]\s*[\x22']?(?:true|1|yes|on)|status[\x22']?\s*[:=]\s*[\x22']?running)"
    r"[\x22']?\s*(?:$|[,}])",
    re.I,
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
_WARNING = "JobPilot 证据检查未通过，请按需求规则核实现状与依据。"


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


def _classify(prompt: str, previous: _Check) -> _Check:
    text = prompt.strip().rstrip("。！？!?")
    if _SOCIAL.fullmatch(text) or (
        _GENERAL.fullmatch(text) and not _PROJECT.search(text) and not _FILE.search(text)
    ):
        return _Check.EXEMPT
    checks = _Check.PLAN if _requests_plan(text) else _Check.BASIC
    if re.search("换个话题|换个需求|另一个|新需求|重新调查|不要复用|从头开始", text):
        checks |= _Check.RESET
    elif _FOLLOW.search(text):
        checks |= previous & (_Check.DESIGN | _Check.PERFORMANCE)
    if _DESIGN.search(text):
        checks |= _Check.DESIGN
    if _PERF.search(text):
        checks |= _Check.PERFORMANCE
    if _FACT.search(text) or re.search("请执行|帮我做|我同意|开始开发|提交修改|执行测试", text):
        checks |= _Check.FACT
    if "规则" in text:
        checks |= _Check.RULE
    return checks


def _snapshot(root: Path, cwd: Path, name: str) -> tuple[str, bytes] | None:
    path = cwd / name
    try:
        if ".." in path.parts or not path.is_relative_to(root) or path.resolve() != path:
            return None
        relative = path.relative_to(root)
        if relative.as_posix() not in _RULES | _GUARD and any(
            p.startswith(".") or p == "node_modules" for p in relative.parts
        ):
            return None
        if path.name.lower() in {"agents.md", "skill.md"} and relative.as_posix() not in _RULES:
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
        matched = {
            s.strip()
            for s in data.decode("utf-8-sig", errors="replace").splitlines()
            if len(s.strip()) >= 5 and s.strip() in lines
        }
        if not matched:
            continue
        if path in _RULES:
            kind = "rule"
        elif path.startswith(("output/tests/", "docs/testing/", "reports/")) and path.endswith(
            (".md", ".json", ".html")
        ):
            kind = "report"
        elif path.startswith("tests/") or "/tests/" in path or ".test." in path:
            kind = "test"
        elif path.endswith((".toml", ".json", ".yaml", ".yml", ".ini", ".cfg", ".lock")):
            kind = "config"
        elif path.endswith(".md"):
            kind = "docs"
        else:
            kind = "code"
        key = _digest(path)
        digest = hashlib.sha256(data).hexdigest()
        db.execute(
            "INSERT OR REPLACE INTO evidence VALUES(?,?,?,?)",
            (turn, key, digest, kind),
        )
        if kind in {"config", "report"}:
            observed = "\n".join(sorted(matched)).replace("％", "%")
            numbers = set(_VALUE.findall(observed)[:512]) if kind == "report" else set()
            if any(_ACTIVE.search(s.split("#", 1)[0].split("//", 1)[0]) for s in matched):
                numbers.add("active")
            db.executemany(
                "INSERT OR IGNORE INTO metrics VALUES(?,?,?,?)",
                [(turn, key, digest, _digest(n)) for n in numbers],
            )


def _check_sources(
    db: sqlite3.Connection, root: Path, previous: str, turn: str, answer: str
) -> tuple[set[str], set[str]]:
    if not re.search("(复用|沿用).{0,8}(证据|依据|上轮|调查|核查)", answer):
        previous = ""
    kinds: set[str] = set()
    metrics: set[str] = set()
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
            return set(), set()
        path, data = snapshot
        key, digest = _digest(path), hashlib.sha256(data).hexdigest()
        row = db.execute(
            "SELECT turn,kind FROM evidence WHERE turn IN (?,?) AND path=? AND digest=? "
            "ORDER BY turn=? DESC LIMIT 1",
            (turn, previous, key, digest, turn),
        ).fetchone()
        if not row:
            return set(), set()
        source, kind = row
        kinds.add(kind)
        if source != turn:
            db.execute("INSERT OR REPLACE INTO evidence VALUES(?,?,?,?)", (turn, key, digest, kind))
            db.execute(
                "INSERT OR IGNORE INTO metrics SELECT ?,path,digest,value FROM metrics "
                "WHERE turn=? AND path=? AND digest=?",
                (turn, source, key, digest),
            )
        if kind in {"config", "report"}:
            metrics.update(
                item[0]
                for item in db.execute(
                    "SELECT value FROM metrics WHERE turn=? AND path=? AND digest=?",
                    (turn, key, digest),
                )
            )
    return kinds, metrics


def _answer_checks(text: str, checks: _Check) -> _Check | None:
    status = re.search("已完成|进行中|未开始|尚未开始|已结束", text) and not re.search(
        "计划|建议|拟|将要|新增|改造|优化|补充|缺口|验证节点|验收节点", text
    )
    has_plan = bool(_PLAN.search(text) and not status)
    if has_plan:
        checks |= _Check.PLAN
    if checks == _Check.EXEMPT and not (
        _PROJECT.search(text)
        or _FILE.search(text)
        or _MEASURED.search(text)
        or _ENABLED.search(text)
        or re.search("已实现|已支持|缺口", text)
    ):
        return None
    if _DESIGN.search(text):
        checks |= _Check.DESIGN
    if _PERF.search(text) or _GAIN.search(_QUALITY_TARGET.sub("", text)):
        checks |= _Check.PERFORMANCE
    if not has_plan and (
        re.search("无法判断|尚未核实|不确定|证据不足|无法核实|无法确认|暂无数据", text)
        and re.search("影响|风险|原因|已满足", text)
        and re.search("验证|核实办法|补查|检查|使用入口", text)
        and not re.search("建议|预计|已实现|已支持|应当|立即|上线|可以节省", text)
        and not (_GAIN.search(text) or _MEASURED.search(text) or _ENABLED.search(text))
    ):
        return None
    return checks & ~_Check.EXEMPT


def _missing_checks(text: str, checks: _Check, kinds: set[str], metrics: set[str]) -> list[str]:
    missing = []
    fact_only = checks & _Check.FACT and not (
        checks & (_Check.DESIGN | _Check.PERFORMANCE | _Check.PLAN)
        or re.search("建议|应该|推荐|需要改|应当|可以改", text)
    )
    if not kinds - {"docs", "rule"} and not (
        fact_only and checks & _Check.RULE and "rule" in kinds and "已实现" not in text
    ):
        missing.append("逐项引用可核查的项目文件")
    if _ENABLED.search(text) and _digest("active") not in metrics:
        missing.append("启用状态的配置或运行依据")
    if _MEASURED.search(text) and "report" not in kinds:
        missing.append("验证结果的运行报告")
    if ("已实现" in text or checks & _Check.DESIGN) and not kinds & {"code", "config"}:
        missing.append("实际实现的源码或配置依据")
    if fact_only:
        return missing
    if not re.search("现状|目前|已有|现有|已实现|已启用|已验证|已支持|已完成|当前|原有", text):
        missing.append("已核实现状")
    gap = (
        r"缺口|差距|不足|尚未|未覆盖|尚缺|缺少|问题|仍需|未实现|缺乏|仍有|未能|未验证|"
        r"未启用|已满足|无需改|无需开发|已修复"
    )
    if not re.search(gap, text):
        missing.append("实际缺口")
    if checks & _Check.DESIGN:
        if not re.search("可行|可复用|可以复用|能复用|不可用|无法实现|可实施|不支持", text):
            missing.append("可行性依据")
        if not re.search("风险|代价|取舍|副作用|可能导致", text):
            missing.append("风险或取舍")
    if checks & _Check.PERFORMANCE:
        if not re.search("瓶颈|主要开销|耗时集中|主要耗时|主要消耗", text):
            missing.append("瓶颈")
        baseline = re.search(r"(?:基线|对照组|优化前)[^。\n；]*", text)
        if not baseline or not any(
            _digest(n) in metrics for n in _VALUE.findall(_FILE.sub("", baseline[0]))
        ):
            missing.append("有对应报告数据的可比基线")
        if not re.search("预期|预计|收益|有望|尚无法估算|无法量化", text):
            missing.append("预期收益或估算限制")
        for claim in _GAIN.finditer(_QUALITY_TARGET.sub("", text)):
            value = _VALUE.search(claim[0].replace("％", "%").replace(" ", ""))
            if not value or _digest(value[0]) not in metrics:
                missing.append("量化收益的报告依据，无数据请删除数字")
                break
    if not checks & _Check.PLAN:
        return missing
    if not re.search(_STAGE, text, re.I):
        missing.append("阶段及具体改动")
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
    # Old closed rows also included failed checks. Never reuse them.
    session = _digest("v2\0" + str(root) + "\0" + event["session_id"])
    turn = _digest(session + "\0" + event["turn_id"])
    name = event["hook_event_name"]
    if name == "PostToolUse":
        if db.execute("SELECT 1 FROM turns WHERE turn=? AND closed=0", (turn,)).fetchone():
            _observe(db, root, turn, event)
        return {}
    previous = db.execute(
        "SELECT turn,requested,closed FROM turns WHERE session=? AND turn!=? "
        "AND created>=? AND closed!=0 AND created < COALESCE("
        "(SELECT created FROM turns WHERE turn=?),?) ORDER BY created DESC LIMIT 1",
        (session, turn, time.time() - 86400, turn, time.time()),
    ).fetchone()
    if name == "UserPromptSubmit":
        checks = _classify(event["prompt"], _Check(previous[1]) if previous else _Check.BASIC)
        db.execute("DELETE FROM turns WHERE created < ?", (time.time() - 86400,))
        db.execute(
            "INSERT OR IGNORE INTO turns VALUES(?,?,?,?,0)",
            (turn, session, int(checks), time.time()),
        )
        guide = _GUIDE + "".join(msg for flag, msg in _EXTRA.items() if checks & flag)
        return {"hookSpecificOutput": {"hookEventName": name, "additionalContext": guide}}
    row = db.execute("SELECT requested,closed FROM turns WHERE turn=?", (turn,)).fetchone()
    if not row:
        return {"systemMessage": _WARNING} if name == "Stop" else {}
    if row[1]:
        return {}
    answer = (event.get("last_assistant_message") or "").replace("**", "")
    required = _answer_checks(answer, _Check(row[0]))
    missing = []
    if required is not None:
        reuse = previous and previous[2] == 1 and not required & _Check.RESET
        db.execute("SAVEPOINT reuse_sources")
        kinds, metrics = _check_sources(db, root, previous[0] if reuse else "", turn, answer)
        missing = _missing_checks(answer, required, kinds, metrics)
        if missing:
            db.execute("ROLLBACK TO reuse_sources")
        db.execute("RELEASE reuse_sources")
    if missing and not event.get("stop_hook_active"):
        return {
            "decision": "block",
            "reason": "JobPilot 回答缺少" + "、".join(missing) + "。仅在原授权内只读补查。"
            "用单条 Get-Content 相对路径，注明复用依据。不能确认时说明未知、影响和"
            "最小验证办法，不执行开发或测试。",
        }
    db.execute(
        "UPDATE turns SET closed=?,requested=? WHERE turn=?",
        (
            1 if required is not None and not missing else 2,
            int(required) if required is not None else row[0],
            turn,
        ),
    )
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
        db.execute(
            "CREATE TABLE IF NOT EXISTS metrics(turn TEXT REFERENCES turns ON DELETE CASCADE,"
            "path TEXT,digest TEXT,value TEXT,PRIMARY KEY(turn,path,digest,value))"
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
