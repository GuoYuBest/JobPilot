"""显式试点。宿主核实独立性和事实，此处只在内存核对原件，不调度开发或模型。"""

import json
from dataclasses import asdict, dataclass
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from workbench.agents.technical_review import (
    Checklist,
    Comparison,
    ReviewCriterion,
    ReviewKey,
    Verdict,
    first_message,
    parse_checklist,
    parse_comparison,
    second_message,
)
from workbench.retrieval.impact import ImpactIndex, Observation, Site

from .pilot_developer import PilotDevelopmentHandoff, _checked_paths
from .pilot_tester import _snapshot_candidate

_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]


class _Record(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        revalidate_instances="always",
        hide_input_in_errors=True,
    )


class Focus(_Record):
    """从原始需求及调用方核实的必查位置。调用关系另须提供相符的观察。"""

    key: ReviewKey
    criterion: ReviewCriterion
    location: _Text
    site: Site | None


class ReviewBasis(_Record):
    handoff: PilotDevelopmentHandoff
    configuration: _Text
    source_revision: _Text
    required: tuple[Focus, ...] = Field(min_length=1, max_length=32)
    allowed_effects: tuple[_Text, ...]

    @model_validator(mode="after")
    def check_scope(self) -> "ReviewBasis":
        expected = {f"A{i + 1}" for i in range(len(self.handoff.acceptance))}
        if {point.criterion for point in self.required} != expected:
            raise ValueError("必查位置须覆盖原验收项")
        if len({item.key for item in self.required}) != len(self.required):
            raise ValueError("必查位置编号重复")
        _checked_paths(self.handoff.allowed_paths)
        return self


class Treatment(_Record):
    key: ReviewKey
    change: _Text
    check: _Text


class Proposal(_Record):
    reuse: _Text
    treatments: tuple[Treatment, ...] = Field(max_length=32)
    paths: tuple[_Text, ...]
    effects: tuple[_Text, ...]

    @model_validator(mode="after")
    def check_items(self) -> "Proposal":
        _checked_paths(self.paths)
        if len({row.key for row in self.treatments}) != len(self.treatments):
            raise ValueError("提案位置重复")
        return self


class Evidence(_Record):
    """只接受宿主核实的原件引用。global 独立核对完整性，不能以各项之和替代。"""

    review_id: _Text
    key: ReviewKey | Literal["global"]
    reference: _Text
    observation: Observation | None = None


@dataclass(frozen=True, slots=True)
class Finding:
    key: str
    verdict: Verdict
    reason: str


@dataclass(frozen=True, slots=True)
class _Submission:
    version: int
    proposal: Proposal
    evidence: tuple[Evidence, ...]
    resolutions: tuple["Resolution", ...]
    findings: tuple[Finding, ...]


@dataclass(frozen=True, slots=True)
class Decision:
    submission: _Submission
    report: Comparison
    findings: tuple[Finding, ...]

    @property
    def verdict(self) -> Verdict:
        statuses: tuple[Verdict, ...] = ("blocked", "clarify", "revise")
        for status in statuses:
            if any(row.verdict == status for row in self.findings):
                return status
        return "pass"


class Resolution(_Record):
    """经理曾明确提出的缺口须由宿主逐条核查，新材料须关联该次原意见。"""

    review_id: _Text
    version: int = Field(ge=1)
    key: ReviewKey | Literal["global"]
    kind: Literal["evidence", "user", "change"]
    reference: _Text


class ProposalReview:
    """一个宿主顺序使用一个会话。收到不明结果只能查原件，失效后重新独立提取。"""

    def __init__(self, basis: ReviewBasis, index: ImpactIndex, *, author: str) -> None:
        self._basis = ReviewBasis.model_validate(basis)
        if not author.strip() or index.revision != basis.source_revision:
            raise ValueError("须核实方案作者和原始材料版本")
        self._index = index
        self._author = author.strip()
        self._id = uuid4().hex
        self._manager: str | None = None
        self._conditions: Checklist | None = None
        self._pending: _Submission | None = None
        self._history: list[Decision] = []
        self._expired = False
        self._started = False

    @property
    def review_id(self) -> str:
        return self._id

    @property
    def history(self) -> tuple[Decision, ...]:
        return tuple(self._history)

    def _materials(self) -> dict[str, object]:
        handoff = self._basis.handoff
        return {
            "baseline": handoff.baseline_commit,
            "configuration": self._basis.configuration,
            "source_revision": self._basis.source_revision,
            "scope": handoff.scope,
            "entry_paths": handoff.entry_paths,
            "caller_paths": handoff.caller_paths,
            "allowed_paths": handoff.allowed_paths,
            "allowed_effects": self._basis.allowed_effects,
            "required": [item.model_dump() for item in self._basis.required],
        }

    def _verify(self, basis: ReviewBasis) -> None:
        if self._expired or basis != self._basis or self._index.revision != basis.source_revision:
            self._expired = True
            raise ValueError("评审依据已失效，须重新独立核对")

    def _verify_inputs(
        self, basis: ReviewBasis, proposal: Proposal, evidence: tuple[Evidence, ...]
    ) -> None:
        """先查宿主本次实际输入，再查所持回执。旧回执不能掩盖输入变化。"""
        self._verify(basis)
        active = self._pending
        if self._history and self._history[-1].verdict == "pass":
            active = self._history[-1].submission
        if active is None:
            return
        if proposal != active.proposal:
            self._expired = True
            raise ValueError("当前提案已改变，须重新核对")
        if len(evidence) != len(active.evidence) or any(
            row not in evidence for row in active.evidence
        ):
            self._expired = True
            raise ValueError("当前证据已改变，须重新核对")

    def initial_message(self) -> str:
        if self._expired or self._started:
            raise ValueError("首轮已结束")
        message = first_message(
            task_id=self._basis.handoff.task_id,
            review_id=self._id,
            goal=self._basis.handoff.goal,
            acceptance=self._basis.handoff.acceptance,
            materials=json.dumps(self._materials(), ensure_ascii=False),
        )
        self._started = True
        return message

    def freeze(self, raw: str, *, manager: str, independent: bool) -> Checklist:
        """manager 和 independent 由宿主从真实调用核实，禁止由角色自报。"""
        if not manager.strip() or manager != manager.strip() or manager == self._author:
            raise ValueError("方案作者不能自评，须核实经理身份")
        if independent is not True or self._expired or not self._started:
            raise ValueError("无法核实首轮独立性")
        result = parse_checklist(raw)
        if result.task_id != self._basis.handoff.task_id or result.review_id != self._id:
            raise ValueError("首轮回执不属于本次评审")
        if self._conditions is not None:
            if manager != self._manager:
                raise ValueError("首轮回执来源不符")
            if result != self._conditions:
                self._expired = True
                raise ValueError("不能替换已经固定的独立条件")
            return self._conditions
        expected = {point.key: point.criterion for point in self._basis.required}
        actual = {row.key: row.criterion for row in result.conditions}
        if actual != expected or result.gap is not None:
            self._expired = True
            raise ValueError("首轮关键条件缺失，保留缺口并重新核对原件")
        self._conditions = result
        self._manager = manager
        return result

    def _check_scope(
        self, proposal: Proposal, evidence: tuple[Evidence, ...]
    ) -> tuple[Finding, ...]:
        assert self._conditions is not None
        if any(row.review_id != self._id for row in evidence):
            raise ValueError("宿主证据不属于本次评审")
        by_key = {row.key: row for row in evidence}
        covered = {row.key for row in proposal.treatments}
        keys = {point.key for point in self._basis.required}
        if covered - keys or set(by_key) - keys - {"global"} or len(by_key) != len(evidence):
            raise ValueError("提案或宿主证据的编号未知或重复")
        if len({row.reference for row in evidence}) != len(evidence):
            raise ValueError("逐项与全局核对须各有独立的原件引用")
        findings: list[Finding] = []
        if set(proposal.paths) - set(self._basis.handoff.allowed_paths):
            findings.append(Finding("global", "blocked", "必要修改超出许可路径，须另核授权"))
        if set(proposal.effects) - set(self._basis.allowed_effects):
            findings.append(Finding("global", "blocked", "存在未授权的副作用"))
        if "global" not in by_key:
            findings.append(Finding("global", "blocked", "缺少独立的全局消费范围核对依据"))
        elif by_key["global"].observation is not None:
            raise ValueError("不能用单条调用代替全局核对")
        conditions = {c.key: c for c in self._conditions.conditions}
        for point in self._basis.required:
            key = point.key
            fact = by_key.get(key)
            if point.site is not None:
                if fact and fact.observation and fact.reference != fact.observation.reference:
                    raise ValueError("观察原件与引用不一致")
                match = self._index.assess(point.site, fact.observation if fact else None)
                if match.status != "confirmed":
                    findings.append(Finding(key, "blocked", f"{point.location}，{match.reason}"))
            elif fact is None:
                findings.append(Finding(key, "blocked", f"{point.location}，须补宿主核实依据"))
            elif fact.observation is not None:
                raise ValueError("观察的调用与必查位置不一致")
            if key not in covered:
                item = conditions[key]
                findings.append(
                    Finding(
                        key,
                        "revise",
                        f"遗漏 {point.location}。{item.trigger}，{item.consequence}。{item.remedy}",
                    )
                )
        return tuple(findings)

    def _check_revision(
        self, original: Decision, submission: _Submission, fixes: tuple[Resolution, ...]
    ) -> None:
        # 宿主可直接判定的缺口每次重新计算，未解除前不重复派发。
        old = original.submission
        unresolved = {(row.key, row.verdict) for row in old.findings}
        if any((row.key, row.verdict) in unresolved for row in submission.findings):
            raise ValueError("原缺口仍未解除，停止重复派发")
        expected = {r.key: r for r in original.report.opinions if r.verdict != "pass"}
        if len(fixes) != len(expected) or {r.key for r in fixes} != set(expected):
            raise ValueError("须逐项核实原先未决意见和全局意见")
        used = {f.reference for item in self._history for f in item.submission.evidence}
        used.update(r.reference for item in self._history for r in item.submission.resolutions)
        # 只有上一版仍在使用的同一原件可以沿用。引用不能改绑、改内容或被撤下后重新启用。
        current = {row.reference: row for row in submission.evidence}
        for ref, row in current.items():
            if ref in used and row not in old.evidence:
                raise ValueError("历史引用不得跨项、换内容或重新启用")
        for fix in fixes:
            opinion = expected[fix.key]
            required = {"blocked": "evidence", "clarify": "user", "revise": "change"}
            if (
                fix.review_id != self._id
                or fix.version != old.version
                or fix.kind != required[opinion.verdict]
                or fix.reference in used
            ):
                raise ValueError("解决依据的来源、版本或类型不符")
            if fix.kind == "change":
                before = {t.key: t for t in old.proposal.treatments}
                after = {t.key: t for t in submission.proposal.treatments}
                if old.proposal == submission.proposal or (
                    fix.key != "global" and before.get(fix.key) == after.get(fix.key)
                ):
                    raise ValueError("待修订的提案位置没有变化")
            fact = current.get(fix.reference)
            if fix.kind == "evidence":
                if fact is None or fact.key != fix.key:
                    raise ValueError("缺少与原问题对应的新事实")
            elif fact is not None:
                raise ValueError("用户取舍或修订说明不能当作事实证据")
            used.add(fix.reference)

    def propose(
        self,
        proposal: Proposal,
        *,
        basis: ReviewBasis,
        evidence: tuple[Evidence, ...],
        parent: Decision | None = None,
        resolutions: tuple[Resolution, ...] = (),
    ) -> str:
        """只有成功创建新轮次时返回消息，未回执和重复请求都不产生第二份消息。"""
        self._verify_inputs(basis, proposal, evidence)
        if self._conditions is None or self._pending is not None:
            raise ValueError("须先核实首轮条件和上次调用结果")
        previous = self._history[-1] if self._history else None
        if parent is not previous or (not previous and resolutions):
            raise ValueError("须关联同一会话的上一版原件")
        proposal = Proposal.model_validate(proposal)
        evidence = tuple(Evidence.model_validate(row) for row in evidence)
        fixes = tuple(Resolution.model_validate(row) for row in resolutions)
        submission = _Submission(
            len(self._history) + 1, proposal, evidence, fixes, self._check_scope(proposal, evidence)
        )
        if previous:
            if previous.verdict == "pass":
                raise ValueError("原件已通过，变化后须重新核对，不能重放")
            self._check_revision(previous, submission, fixes)
        materials = self._materials()
        materials.update(
            evidence=[row.model_dump() for row in evidence],
            host_findings=[asdict(item) for item in submission.findings],
            previous={
                "proposal": previous.submission.proposal.model_dump(),
                "evidence": [row.model_dump() for row in previous.submission.evidence],
                "report": previous.report.model_dump(),
                "host_findings": [asdict(item) for item in previous.submission.findings],
            }
            if previous
            else None,
            resolutions=[fix.model_dump() for fix in fixes],
        )
        message = second_message(
            checklist=self._conditions,
            version=submission.version,
            proposal=proposal.model_dump_json(),
            materials=json.dumps(materials, ensure_ascii=False),
        )
        self._pending = submission
        return message

    def record(self, raw: str, *, manager: str, basis: ReviewBasis) -> Decision:
        self._verify(basis)
        if manager != self._manager or self._conditions is None:
            raise ValueError("回执来源与独立经理不符")
        report = parse_comparison(raw)
        if report.task_id != basis.handoff.task_id or report.review_id != self._id:
            raise ValueError("回执不属于本次评审")
        if report.version <= len(self._history):
            saved = self._history[report.version - 1]
            if saved.report != report:
                self._expired = True
                raise ValueError("同一版回执不能替换")
            return saved
        pending = self._pending
        if pending is None or pending.version != report.version:
            raise ValueError("本轮没有对应的待核提案")
        if {r.key for r in report.opinions} != {p.key for p in basis.required} | {"global"}:
            raise ValueError("须逐项和全局对照独立条件")
        opinions = tuple(
            Finding(r.key, r.verdict, r.reason) for r in report.opinions if r.verdict != "pass"
        )
        decision = Decision(pending, report, pending.findings + opinions)
        self._history.append(decision)
        self._pending = None
        return decision

    def verify_current(
        self,
        basis: ReviewBasis,
        decision: Decision,
        *,
        proposal: Proposal,
        evidence: tuple[Evidence, ...],
    ) -> None:
        """原生与直连的试点预审共用。通过后仍须在原入口重新核实授权和矩阵。"""
        self._verify_inputs(basis, proposal, evidence)
        if (
            not self._history
            or decision is not self._history[-1]
            or decision.verdict != "pass"
            or self._pending is not None
        ):
            raise ValueError("没有当前提案的有效通过意见")

    def verify_candidate(
        self,
        basis: ReviewBasis,
        decision: Decision,
        *,
        proposal: Proposal,
        evidence: tuple[Evidence, ...],
        reviewed_tree: str,
        actual_effects: tuple[str, ...] | None,
    ) -> None:
        """宿主查完实际差异再传该树和副作用。未知不能按空处理。"""
        # 先按当前版本核对实际差异，避免拿错回执时漏掉候选的变化。
        current = self._history[-1] if self._history else decision
        self.verify_current(basis, current, proposal=proposal, evidence=evidence)
        self._expired = True
        tree, paths = _snapshot_candidate(
            basis.handoff.baseline_commit, allowed_paths=frozenset(basis.handoff.allowed_paths)
        )
        if (
            tree != reviewed_tree
            or paths != frozenset(proposal.paths)
            or (actual_effects is None or set(actual_effects) != set(proposal.effects))
        ):
            raise ValueError("实际候选、路径或副作用未核实或已变化，须复评")
        self._expired = False
        if decision is not current:
            raise ValueError("候选须使用当前技术意见原件")
