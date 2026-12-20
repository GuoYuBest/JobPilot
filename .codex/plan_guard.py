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
    SKIP = 8
    REPAIR = 16
    RESET = 32
    FIXED = 64


_GUIDE = (
    "JobPilot 先核实现状，再给方案或下一步建议。"
    "按需用单条 Get-Content 或 rg -n 模式 文件 查实现、配置、测试，"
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
_QUOTED = re.compile(
    r"(?ms)^\s*>[^\n]*|\x60\x60\x60.*?\x60\x60\x60|“[^”]*”|「[^」]*」|"
    r"『[^』]*』|‘[^’]*’|\x22[^\x22\n]*\x22|'[^'\n]*'|\x60[^\x60\n]*\x60"
)
_NOT_REQUEST = re.compile(
    r"不用|不要|无需|不需要|不必|(?<![分区特])别|不想|禁止|不是让|先不|不要求|"
    r"什么意思|什么含义|为什么|为何|什么是|解释|如何理解|举例|例如|每次我让你|"
    r"之前(?:让|要|请|说)|刚才让|原话|进展|进度|(?:方案|阶段|计划|规划)的?规则|"
    r"规则(?:是什么|有哪些)|(?:评估|评价|审核|检查|审查|复核).{0,10}方案(?:$|的|风险|可行性)|"
    r"(?:方案|计划).{0,12}(?:怎么样|有什么风险|有何风险|是否可行|是否合理|好不好|行不行)|"
    r"(?:给出|输出|提出|制定|设计|推荐|规划)(?:过)?的.{0,12}(?:方案|计划|阶段)|"
    r"(?:怎么|如何|怎样)(?:优化|修复|解决|设计|改进|降低|减少|提升|提速|改造)"
    r"(?:的|了|.{1,24}的[呢啊]?$)|"
    r"(?:汇报|报告|复述|回顾|展示|复盘).*(?:结果|方案|计划|做的)|"
    r"(?:按|照着|根据).{0,14}(?:方案|计划).{0,8}(?:执行|修复|实施|开发)|"
    r"(?:方案|阶段|计划)(?:是什么|有哪些|合理吗|可行吗)|"
    r"\b(?:don't|do not|no need|why|explain)\b",
    re.I,
)
_PROPOSE = re.compile(
    r"制定|拟定|设计|重排|规划|梳理|列出|列一|给出|给我|给个|给一|给份|出个|"
    r"提出|推荐|提供|输出|撰写|写个|写一|帮我想|划分|拆分|调整|改成|改为|"
    r"只给|给(?:下|点|方案)|出(?:一份|一个|方案)|有什么(?:优化|解决|修复|改进)方案|"
    r"\b(?:give|outline|propose|draft|create|write|suggest)\b",
    re.I,
)
_STAGES = re.compile(
    rf"开发阶段|分阶段|阶段计划|开发计划|开发步骤|阶段划分|实施阶段|"
    rf"(?:分成?|拆成|改成|改为|调整为)(?:为)?(?:{_NUMBER}|几)(?:个)?(?:阶段|期)|"
    r"phased? plan|development stages|development plan",
    re.I,
)
_HOW = re.compile(
    r"(?:怎么|如何|怎样)(?:来|去|进一步)?(?:优化|改进|提升|改造|修复|解决|降低|减少|提速|设计)|"
    r"how (?:would|can|should|do) (?:we|you|i) (?:optimi[sz]e|improve|fix|reduce)",
    re.I,
)
_REPAIR = re.compile(r"修复|修好|修完|修了|改好|改完|解决(?:后|了|完)|\bfix(?:ed|ing)?\b", re.I)
_REPAIR_STATUS = re.compile(
    r"汇报|报告|状态|进度|结果|完成了?吗|了[吗么没]|是否|有没有|尚未|未修复|"
    r"没修|修复失败|如果|假如|未确认|无法确认|待修复|情况怎么样|有什么变化"
)
_REPAIR_ACTION = re.compile(
    r"^(?:请|麻烦|直接|先|现在|帮我|你来|你帮我|继续|把)*\s*(?:修复|修好|改好|fix\b)|"
    r"(?:请|麻烦|帮我|直接|把).{0,28}(?:修复|修好|改好)|修复一下|修复它",
    re.I,
)
_NEXT = re.compile(
    r"(?:下一步|接下来|后续).{0,12}(?:建议|怎么|如何|做什么|做啥|干什么|操作|该做|怎么办|呢$)|"
    r"(?:建议|推荐|给出).{0,10}(?:下一步|接下来|后续)|^(?:那)?下一步$|"
    r"(?:修复(?:完成|完)?|修好|修完|解决)(?:之|以)?后.{0,12}"
    r"(?:做什么|做啥|怎么办|怎么做|怎么操作|给.{0,4}建议|有何建议|有什么建议)|"
    r"\b(?:next steps?|what(?:'s| is) next)\b",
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


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _classify(prompt: str, previous: _Check) -> _Check:
    """Only a user request may start a check. A reply cannot opt itself in."""
    text = _QUOTED.sub(" ", prompt.rsplit("## My request:", 1)[-1])
    reset = re.search("换个话题|换个需求|另一个|新需求|重新调查|不要复用|从头开始", text)
    checks = _Check.RESET if reset else _Check.BASIC
    repair_context = False
    repair_request = False
    requested = False
    for part in re.split(r"[，,。！？!?；;\n]+", text):
        clause = part.strip()
        if not clause or _NOT_REQUEST.search(clause):
            continue
        if _REPAIR.search(clause) and not _REPAIR_STATUS.search(clause):
            repair_context = True
            if _REPAIR_ACTION.search(clause) and not re.search(
                r"修复(?:后|完成后|的|情况|了吗)|有什么|什么变化|怎么样|怎么回事|上次", clause
            ):
                repair_request = True
        propose = bool(_PROPOSE.search(clause))
        phases = _STAGES.search(clause) and (
            propose or re.search(r"怎么分|如何分|分几|分为|分成|几个阶段|拆成|怎么划分", clause)
        )
        solution = propose and re.search(
            r"方案|对策|思路|优化建议|解决办法|plan\b|proposal\b", clause, re.I
        )
        followup = _NEXT.search(clause) and (
            repair_context or (not reset and previous & _Check.FIXED)
        )
        if repair_context and re.search(r"该做什么|应该做啥|给(?:点|些|个)建议", clause):
            followup = True
        if not (phases or solution or _HOW.search(clause) or followup):
            continue
        requested = True
        if phases:
            checks |= _Check.PLAN
        if solution or _DESIGN.search(clause):
            checks |= _Check.DESIGN
        if _PERF.search(clause):
            checks |= _Check.PERFORMANCE
    if requested:
        return checks
    return _Check.SKIP | _Check.REPAIR if repair_request else _Check.SKIP


def _snapshot(root: Path, cwd: Path, name: str) -> tuple[str, bytes] | None:
    path = cwd / name
    try:
        if ".." in path.parts or not path.is_relative_to(root) or path.resolve() != path:
            return None
        relative = path.relative_to(root)
        if relative.as_posix() not in _GUARD and any(
            p.startswith(".") or p == "node_modules" for p in relative.parts
        ):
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
        matched = {
            s.strip()
            for s in data.decode("utf-8-sig", errors="replace").splitlines()
            if len(s.strip()) >= 5 and s.strip() in lines
        }
        if not matched:
            continue
        if path.startswith(("output/tests/", "docs/testing/", "reports/")) and path.endswith(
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
    return checks


def _missing_checks(text: str, checks: _Check, kinds: set[str], metrics: set[str]) -> list[str]:
    missing = []
    if not kinds - {"docs"}:
        missing.append("逐项引用可核查的项目文件")
    if _ENABLED.search(text) and _digest("active") not in metrics:
        missing.append("启用状态的配置或运行依据")
    if _MEASURED.search(text) and "report" not in kinds:
        missing.append("验证结果的运行报告")
    if ("已实现" in text or checks & _Check.DESIGN) and not kinds & {"code", "config"}:
        missing.append("实际实现的源码或配置依据")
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


def _reported_fixed(answer: str) -> bool:
    text = _QUOTED.sub("", answer)
    if re.search(
        r"未修复|没修|未确认|如果|假如|一旦|待修复|修复失败|未能修|无法确认|"
        r"未完成|没完成|不能说|不能确认|并非|尚不确定|修复(?:了)?部分|部分(?:已)?修复",
        text,
    ):
        return False
    return bool(
        re.search(
            r"已经?(?:完成)?(?:修复|修好|解决)|修复(?:已)?完成|修好了|修完了|"
            r"\b(?:has been fixed|fixed the|fix completed)\b",
            text,
            re.I,
        )
    )


def _handle(db: sqlite3.Connection, root: Path, event: dict[str, Any]) -> dict[str, Any]:
    session = _digest("v3\0" + str(root) + "\0" + event["session_id"])
    turn = _digest(session + "\0" + event["turn_id"])
    name = event["hook_event_name"]
    if name == "PostToolUse":
        if db.execute(
            "SELECT 1 FROM turns WHERE turn=? AND closed=0 AND (requested & ?)=0",
            (turn, _Check.SKIP),
        ).fetchone():
            _observe(db, root, turn, event)
        return {}
    previous = db.execute(
        "SELECT turn,requested,closed FROM turns WHERE session=? AND turn!=? "
        "AND created>=? AND created < COALESCE("
        "(SELECT created FROM turns WHERE turn=?),?) ORDER BY created DESC LIMIT 1",
        (session, turn, time.time() - 86400, turn, time.time()),
    ).fetchone()
    if name == "UserPromptSubmit":
        prior = _Check(previous[1]) if previous and previous[2] else _Check.BASIC
        checks = _classify(event["prompt"], prior)
        db.execute("DELETE FROM turns WHERE created < ?", (time.time() - 86400,))
        insert = db.execute(
            "INSERT OR IGNORE INTO turns VALUES(?,?,?,?,0)",
            (turn, session, int(checks), time.time()),
        )
        if checks & _Check.SKIP:
            return {}
        guide = _GUIDE + "".join(msg for flag, msg in _EXTRA.items() if checks & flag)
        result: dict[str, Any] = {
            "hookSpecificOutput": {"hookEventName": name, "additionalContext": guide}
        }
        if insert.rowcount == 1:
            result["systemMessage"] = "已启动项目现状核查"
        return result
    row = db.execute("SELECT requested,closed FROM turns WHERE turn=?", (turn,)).fetchone()
    if not row or row[1]:
        return {}
    checks = _Check(row[0])
    if checks & _Check.SKIP:
        if checks & _Check.REPAIR and _reported_fixed(event.get("last_assistant_message") or ""):
            checks |= _Check.FIXED
        db.execute("UPDATE turns SET closed=2,requested=? WHERE turn=?", (int(checks), turn))
        return {}
    answer = (event.get("last_assistant_message") or "").replace("**", "")
    required = _answer_checks(answer, checks)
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
