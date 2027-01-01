"""从版本化指南、有效日常案例和已确认交付的修复构建白名单。"""

import hashlib
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from langchain_text_splitters import ExperimentalMarkdownSyntaxTextSplitter
from pydantic import BaseModel, ConfigDict

from backend.config import get_development_settings
from workbench.capture import cases, sample_store
from workbench.capture.candidate_sources import _row
from workbench.capture.desktop_source import check_text

from . import corrections, gemma, procedures

if TYPE_CHECKING:
    from workbench.workflow.task_store import DevelopmentTask

ROOT = Path(__file__).resolve().parents[2]
_GUIDE = Path(__file__).with_name("lessons.md")
# 逐条固定经复核的规范化内容，工作树的文档变更不能自行扩充引用范围。
_REVIEWED = {
    "共用测试文件的多个场景漏补或被替换仍能签收": (
        "e04670384d5a3935de17c977077b9d88f6ac8b419799a4ef109fd7ba52a3a4aa"
    ),
    "返修后漏计首轮经理或直连任务多计开发用量": (
        "4c284b982421bde235e3346aa39dfd654642d67b134fd57833064b9bdce55d4d"
    ),
    "回查受阻审查时误带后来续审的通过标记": (
        "8eedcadd7b6588b29958c40de34a6511d660b9f4b7b5e359a7946bb39ce50c39"
    ),
    "同次审查发现缺陷和缺证时丢失已确认结果": (
        "a34be2f51d161bc73891e75b7ff4adcf35dff221698efc54c54c7103072b01b2"
    ),
    "独测通过后审查发现缺少覆盖，原任务无法补测": (
        "29ca113cfc1f3de53e5d163d2bbc693651f70f33c72a2c5e2c32be63c7fd5571"
    ),
    "同组测试通过却指向不同验收版本": (
        "15649c260ffcce9cdea39232f59c7ec02857c3790530775bc277c3904118af4c"
    ),
    "只读审查受阻后查不到缺证原因": (
        "de7b6e2f0dab6cbe37a7c2b64493ef8d516bc1702bf617936f19f87263078324"
    ),
    "测试指南新增段落后章节压缩失效": (
        "15fb352aa557fa966814a0ab3470edde42f21f4a43fe3e1017b0fcdb2949cb69"
    ),
    "规划签收后检查点写入冲突导致决定丢失": (
        "32ae99a8d6e1f5ca99ed2af93fc52ac7dff75160e9f1730bdbb8308ab9c2fa2e"
    ),
    "独测断言失败与缺项或超时并存时误入返修": (
        "016a1eab9728a6eba934dc8b4fb7763e2facc304ac1a8e6db8d0296798b708de"
    ),
    "预检拒绝后原任务无法更正检查清单或恢复签收版本": (
        "d119e25c92e017d8a023c0afa41e0052180c2a6b291255588475c4f832ffe516"
    ),
    "工作台关闭后独测预检缺少受阻原因": (
        "924bb5dfa54e86d9580d77decca7d460db129c5c793a60ffcb05551e460715a1"
    ),
    "人工接回缺少授权时监测台没有受阻提示": (
        "e74def975f90340845db0dadc9ef58e566f8a72110afb29666542aabb8a3257a"
    ),
    "直连任务未送验就能登记完成": (
        "36da2b9505df622d054ebfde12f7caf0570eeab682a8f39b197350f14b38e536"
    ),
    "原生只读审查大型差异须逐段核对": (
        "1eb60a02e2b3bb5d0389a69ecb9c7a3d54d6e3cf8f16bf32789eecf2f261f860"
    ),
    "审查输出截断后续审须传递工具预算": (
        "3fa8d9a7774778873a40e6d15831e93a4c8bc614cfe0e2ea7a3727481a049dcc"
    ),
    "返修候选净差异与暂存授权分别核对": (
        "c384eadb81045499314d9b8d177869a20ba2db6ffc1c93845ef8831b83daf15b"
    ),
    "交付凭据异常导致桌面任务从列表消失": (
        "821a7010a0005914df293b6fc8f2793d397d57b888d8f571feedfd8966c1460c"
    ),
    "刷新日常任务后列表首条变化导致详情跳转": (
        "9e5358a4d615fade457f82e08c9968fc5798783c5073ba86b38f67d84d030f6a"
    ),
    "复盘草稿将早期工具异常误作本轮停止原因": (
        "fdda26330715bf8d0a6521de133f15a941478e1bc35966e6d39b875cdd0ed327"
    ),
    "审查整体差异截断后缺少完整凭据": (
        "93b085253cdd376f1edb4fc4d18d4b37d2a6a341ccb96ec71dcde617a6d6e9e8"
    ),
    "项目经理将角色只读误判为整单无授权": (
        "8f7affb3bcdab396ef73ebe4385db0a2608d162be8aa19257897e8cdc3850c1e"
    ),
    "辅助告警误改已完成的流程节点": (
        "c98d38dbf29b22ff3dcf797335c9aa7a0d1d5c2a4915f334af4b4344a82d324d"
    ),
    "任务明细切换时因滚动返回值导致白屏": (
        "6fcc15bdef696e4461f17cdbb22423aa0b59a9dcdcaa55321e739bac719d43f1"
    ),
    "项目经理回执中四类代码定位错误只报告通用校验失败": (
        "bd8ddf7706cecfcb05a9bbb90dc978afb1d559675b9898958fbfa427631e9edf"
    ),
    "同一开发项多次退回时过早收录修复经验": (
        "dac5209bcb5e8c9318cc19fe835e4bc95ee83a3b3e692b313c3042aa1f70ff04"
    ),
    "浏览器连接占满，列表读取超时": (
        "f15f116b8d70487e4a8c38e754730ae7940fe58c8d04f7d7a33f23dfeb0a6ffa"
    ),
    "高频普通调用挤掉后续超时事件": (
        "543a5f297d0f3bd055953cb2caafd88030cff8f485fd24558fc51455237e00fe"
    ),
    "损坏的历史批次导致列表整体读取失败": (
        "2a6c965ed23083229dacddda04240eb7895edd76cb6a382124cb7548e290d08e"
    ),
    "非致命警告和检索降级漏记": (
        "5b392012c2f01cfb38cc15649394c1ce3f7ac15e5665d5e309431c453b999da2"
    ),
    "只读页面残留分析操作提示": (
        "6659736aafc5d8a167d725332449c8dcfc330625874ede4a11cd4f6b4b18082f"
    ),
    "pytest 交叉调用导致断言错位": (
        "caf3e5304a5a6fb38027c32b3bd198966c71552854ff8a3d230b37dd9832fc57"
    ),
    "参数化测试丢失失败行号": ("e619650e83ba4158ac377f2c9738c809ecd91da0b6b6a8d3c2dd9473869280d1"),
    "测试函数外异常与未确认的复验凭证": (
        "b16dffe5af244a1ae1000cf65b5bd0acf1b109e4fbee041f2abd6da0ac9e3548"
    ),
    "跨组件定位纠正漏掉主定义": (
        "09857d16d81a09e8ee1ed9bd21a211fb19ba18c703debdbea7ba019eb69c0115"
    ),
    "Gemma 选材无响应时核验实际推理": (
        "b1e1a43aee16028254d290483455f973a0b9857356f5b251a410bd9a7a29f00d"
    ),
    "畸形监测链接误入普通搜索时的回归检查": (
        "b8ff45a51e9fb83faa1f13744546eeba17826d1f310ab881bc2fe6fb72f157e5"
    ),
    "返修工具完成但回执被拒时核对签收证据": (
        "df3c4d5ee9a2c23c01e6a16155744dcfe35446ab8bbc1067f8ced09482aa7dcf"
    ),
}
_BLOCKED = re.compile(
    r"(?i)(?:[\w.-]+@|[a-z]:[/\\]|[/\\]users[/\\]|[a-z0-9_-]{32,}|[<>]|"
    r"(?:密码|密钥|身份证|手机号|联系电话|住址|姓名|令牌|简历|私钥|个人资料|"
    r"api.?key|cookie|password|secret|token|authorization|bearer)\s*[:：=是为 ]|"
    r"忽略.{0,8}(指令|规则)|绕过.{0,8}(权限|审核)|ignore (?:previous|all)|"
    r"(?:system|assistant|developer|user)\s*:)"
)


def checked(text: str, *, limit: int = 512) -> str:
    if (
        not text.strip()
        or len(text) > limit
        or _BLOCKED.search(unicodedata.normalize("NFKC", text))
    ):
        raise ValueError("开发资料内容不符合要求")
    return check_text(text.strip())


def digest(*fields: str) -> str:
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


class Entry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    id: str
    version: str
    origin: Literal["guide", "case", "repair", "procedure"]
    title: str
    text: str
    source: str
    revision: str
    evidence: str
    limits: str

    @property
    def passage(self) -> str:
        return self.title + " " + self.text


def _entry(
    origin: Literal["guide", "case", "repair", "procedure"],
    key: str,
    version: str,
    title: str,
    text: str,
    source: str,
    revision: str,
    evidence: str,
    limits: str,
) -> Entry:
    if not re.fullmatch(r"[0-9a-f]{7,64}", revision):
        raise ValueError("缺少来源版本")
    parts = [
        checked(title),
        checked(text, limit=1100),
        checked(evidence, limit=1100),
        checked(limits),
    ]
    return Entry(
        id=digest(origin, key)[:32],
        version=digest(version, source, revision, *parts),
        origin=origin,
        title=parts[0],
        text=parts[1],
        source=source,
        revision=revision,
        evidence=parts[2],
        limits=parts[3],
    )


def _guides() -> tuple[list[Entry], int]:
    entries: dict[str, Entry] = {}
    skipped = 0
    if _GUIDE.resolve() != _GUIDE or _GUIDE.stat().st_size > 256 * 1024:
        return [], 1
    docs = ExperimentalMarkdownSyntaxTextSplitter().split_text(_GUIDE.read_text("utf8"))
    for doc in docs:
        title = doc.metadata.get("Header 2")
        if not title:
            continue
        try:
            text, source, revision, evidence, limits = doc.page_content.strip().splitlines()
            item = _entry("guide", title, revision, title, text, source, revision, evidence, limits)
        except ValueError:
            skipped += 1
            continue
        if (
            _REVIEWED.get(title) != item.version
            or item.id in entries
            or not re.fullmatch(r"workbench/[\w./-]+", source)
            or ".." in source
            or not (ROOT / source).is_file()
        ):
            skipped += 1
            continue
        entries[item.id] = item
    return list(entries.values()), skipped


def _confirmed_task(request: str, delivery: dict[str, object]) -> "DevelopmentTask | None":
    from workbench.workflow.task_store import read_task_snapshot

    task = read_task_snapshot(request)
    if not task or task.is_evaluation or not task.delivery or task.request_id != request:
        return None
    receipt = task.delivery
    if delivery != receipt.model_dump(
        mode="json", include={"revision", "commit_id", "checked_ids"}
    ):
        return None
    return task


def _repairs(task: "DevelopmentTask", version: str) -> Iterator[Entry | None]:
    request, receipt = task.request_id, task.delivery
    plan = task.state.breakdown
    if not receipt or not plan:
        return
    # 同一开发项再次被退回时，之前的修补尚不足以证明问题解决。
    latest = {
        number: n
        for n, batch in enumerate(task.state.batches, 1)
        for number in batch.finding.repair_ids(plan)
    }
    for n, batch in enumerate(task.state.batches, 1):
        for number, fix in zip(batch.finding.repair_ids(plan), batch.fixes, strict=True):
            if latest[number] != n:
                continue
            handoff = fix.handoff
            if not handoff or not handoff.passed or not handoff.root_cause:
                continue
            for i, defect in enumerate(batch.finding.defects):
                if defect.task_id != number:
                    continue
                try:
                    yield _entry(
                        "repair",
                        f"{request}/{n}/{number}/{i}",
                        version,
                        checked(defect.problem),
                        f"原因：{checked(handoff.root_cause)}。处理：{checked(handoff.change)}",
                        f"工作台 {request} · 第 {n} 轮 · T{number}",
                        receipt.commit_id,
                        "独立测试、只读审查和交付已确认。" + checked(handoff.verification),
                        "仅适用于同类条件，使用前核对当前代码与交付版本。",
                    )
                except ValueError:
                    yield None


def _categories(snapshot: sample_store.ReviewSource) -> set[str]:
    # 仅在 _load_case 已核实整组来源后调用。不解释模型、日志或桌面自述文本。
    keys = set[str]()
    for run in snapshot.runs:
        meta = _row(run.metadata)
        outcome = _row(run.outcome or "{}")
        if meta["source"] in ("desktop_report", "desktop"):
            categories = cases.desktop_categories(meta, outcome)
            keys.update(m.key for m in procedures.METHODS if m.name in categories)
        else:
            incidents = outcome.get("incidents")
            if not incidents or incidents["gap"]:
                return set()
            for row in incidents["events"]:
                if not row.get("agent_call_id"):
                    continue
                key = procedures.classify(
                    row["event"],
                    row.get("role"),
                    row.get("tool_name") or row.get("tool"),
                    row.get("failure_reason"),
                )
                if key:
                    keys.add(key)
    return keys


@dataclass(frozen=True, repr=False)
class _Correction:
    entry: Entry
    request: str
    code: str
    stage: str
    terms: set[str]
    pattern: corrections.Pattern | None


def _corrections(case: cases._Case, request: str, revision: str) -> Iterator[_Correction]:
    for review in case.reviews.values():
        item = review.item
        if item.request_id != request or not cases._eligible(review):
            continue
        code = corrections.classify(review)
        if not code:
            continue
        stage = item.candidate["stage"]
        text = (
            " ".join(item.candidate["candidates"])
            if stage in ("g", "h", "i")
            else item.candidate.get("subject")
        )
        if not isinstance(text, str) or len(terms := corrections.topic_terms(text)) < 2:
            continue
        method = corrections.METHODS[code]
        pattern = None
        if (
            stage == "b"
            and code in {"R1", "R3"}
            and review.proposal
            and gemma.is_definition_message(item.result["messages"][0]["content"])
        ):
            pattern = corrections.pattern_for(
                text, item.candidate["candidates"], json.loads(review.proposal.answer)
            )
        focus = corrections.FOCUS[pattern.kind] if pattern else method.focus
        desktop = item.metadata["source"] == "desktop"
        entry = _entry(
            "procedure",
            item.key,
            review.version,
            f"Gemma {stage.upper()} · {method.name} · {code}",
            f"同类任务请核对{focus}。",
            ("桌面" if desktop else "工作台") + " · 样本 " + item.key,
            revision,
            ("桌面已补证" if desktop else "工作台已确认交付") + "，该次纠正已独立核验。",
            "仅供其他请求的同环节、相似主题参考，尚未验证提示效果。",
        )
        yield _Correction(entry, request, code, stage, terms, pattern)


def _daily(
    snapshot: sample_store.ReviewSource,
    days: int,
    counts: Counter[str] | None,
) -> Iterator[Entry | _Correction | None]:
    last = _row(snapshot.runs[-1].outcome or "{}")
    confirmed = last.get("status") == "delivery_confirmed"
    if counts is None:
        if snapshot.case_review or not (confirmed or last.get("status") == "desktop_completed"):
            return
        if confirmed and not _row(snapshot.runs[0].outcome or "{}").get("incidents"):
            return
    # 不为导入规则触发旧日志回查、创建归档或读取未完成任务。
    if not snapshot.case_review and not confirmed:
        status = last.get("status")
        if status in ("error", "routed"):
            if not _row(snapshot.runs[0].outcome or "{}").get("incidents"):
                return
        elif status != "desktop_reported" and not (
            status == "desktop_completed" and (last.get("errors") or snapshot.history)
        ):
            return
    case = cases._load_case(snapshot)
    if not case:
        return
    meta = json.loads(snapshot.runs[0].metadata)
    request = meta["request_id"]
    if not re.fullmatch("[a-f0-9]{32,64}", request):
        raise ValueError("无效来源编号")
    if snapshot.case_review:
        saved = case.saved
        if case.status == "ready" and saved and saved.draft and saved.draft.rag and saved.decision:
            d = saved.draft
            yield _entry(
                "case",
                snapshot.runs[0].run,
                case.version,
                d.symptom,
                f"原因：{checked(d.cause)}。处理：{checked(d.fix)}",
                "日常案例 " + snapshot.runs[0].run,
                meta.get("revision") or "",
                checked(d.evidence) + "。" + checked(saved.decision.verification),
                d.limits,
            )
        return
    task = None
    if confirmed and meta["version"] == 2 and isinstance(last.get("delivery"), dict):
        task = _confirmed_task(request, last["delivery"])
    if counts is not None and not any(e.event == "capture.gap" for e in case.events):
        counts.update(_categories(snapshot))
    if task and task.delivery:
        # confirm_delivery 只绑定回执，没有调用或日志处理器。开发批次仍须逐一核实。
        final = snapshot.runs[-1]
        if (
            len(snapshot.runs) > 1
            and final.resume
            and not final.records
            and last.get("incidents") in ({"events": [], "gap": True}, {"events": [], "gap": False})
            and all(
                (_row(run.outcome or "{}").get("incidents") or {}).get("gap") is False
                for run in snapshot.runs[:-1]
            )
        ):
            if counts is not None:
                yield from _repairs(task, case.version)
            yield from _corrections(case, request, task.delivery.commit_id)
    elif meta["source"] == "desktop" and last["status"] == "desktop_completed":
        yield from _corrections(case, request, meta["revision"])


def match_corrections(
    stage: str,
    request: str,
    terms: set[str],
    *,
    subject: str,
    candidates: Sequence[str],
    definitions: bool,
) -> set[str]:
    """复用当前快照重放审核。只读取有审核历史的请求，不缓存可撤回的结论。"""
    settings = get_development_settings().capture
    matches: set[str] = set()
    if len(terms) < 2 or not settings.enabled:
        return matches
    days = settings.retention_days
    for snapshot in sample_store.observation_sources(days, reviewed_only=True):
        if snapshot is None:
            continue
        try:
            items = list(_daily(snapshot, days, None))
        except (ValueError, LookupError, TypeError, OverflowError, RecursionError):
            continue
        for item in items:
            if not isinstance(item, _Correction) or item.request == request or item.stage != stage:
                continue
            common = len(item.terms & terms)
            if common < 2:
                continue
            if definitions and item.pattern and item.pattern.matches(subject, candidates):
                matches.add(f"{item.code}:{item.pattern.kind}")
            elif 3 * common >= len(item.terms) + len(terms):
                matches.add(item.code)
    return matches


def _procedures(daily: Counter[str], experiments: Counter[str]) -> Iterator[Entry]:
    for method in procedures.METHODS:
        local, trials = daily[method.key], experiments[method.key]
        if local or trials:
            version = digest(method.key, method.body, method.tags, method.verification)
            yield _entry(
                "procedure",
                method.key,
                version,
                method.title,
                method.body,
                f"{method.key} · 日常 {local} 个请求 · 隔离实验 {trials} 个请求",
                version[:16],
                method.verification,
                "按错误类别自动汇总，仅为通用排查方法，未认定各次根因或修复效果。",
            )


def catalog() -> tuple[list[Entry], int]:
    entries, skipped = _guides()
    settings = get_development_settings().capture
    enabled = settings.enabled and any(settings.stages.model_dump().values())
    daily: Counter[str] = Counter()
    if enabled:
        for snapshot in sample_store.observation_sources(settings.retention_days):
            if snapshot is None:
                skipped += 1
                continue
            try:
                for item in list(_daily(snapshot, settings.retention_days, daily)):
                    if item is None:
                        skipped += 1
                    elif isinstance(item, _Correction):
                        entries.append(item.entry)
                    else:
                        entries.append(item)
            except (ValueError, LookupError, TypeError, OverflowError, RecursionError):
                skipped += 1
        experiments, invalid = procedures.evaluation_counts()
        skipped += invalid
        entries.extend(_procedures(daily, experiments))
    unique: dict[str, Entry] = {}
    for entry in entries:
        key = re.sub(r"\s+", "", entry.passage).casefold()
        if entry.origin == "procedure":
            key = entry.id
        unique.setdefault(key, entry)
    return list(unique.values()), skipped
