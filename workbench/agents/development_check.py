"""已开工任务的人工自检辅助。只建议下一步，不读写任务，也不签收。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints

_ID = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")]
_CONFIG = ConfigDict(frozen=True, strict=True, extra="forbid", revalidate_instances="always")
type Advice = Literal[
    "preserve",
    "verify_original",
    "check_preflight",
    "check_receipt",
    "reassess",
    "investigate",
    "correct_and_recheck",
]


class Counterexample(BaseModel):
    """同一任务内已核实的反例与被推翻的判断。用稳定编号关联原件。"""

    model_config = _CONFIG
    case_id: _ID
    assumption_id: _ID


class SelfCheck(BaseModel):
    """只输入核实后的事实。前次反例指紧邻的上一次尝试，首次填 None。"""

    model_config = _CONFIG
    source: Literal["self_check", "preflight", "formal", "unknown"]
    is_paused: bool
    has_unknown_effect: bool
    # 尚未核清授权、入口、影响或归因时使用 unknown。
    impact: Literal["local", "design", "unknown"]
    current: Counterexample | None
    previous: Counterexample | None
    has_new_evidence: bool

    def advise(self) -> Advice:
        """核对相邻反例，不能以局部修正依据覆盖暂停、未决动作或正式结果。"""
        if self.is_paused:
            return "preserve"
        if self.has_unknown_effect or self.source == "unknown":
            return "verify_original"
        if self.source == "preflight":
            return "check_preflight"
        if self.source == "formal":
            return "check_receipt"
        if self.impact == "design":
            return "reassess"
        if self.current is None:
            return "investigate"
        if (
            self.previous is not None
            and self.previous.case_id != self.current.case_id
            and self.previous.assumption_id == self.current.assumption_id
        ):
            return "reassess"
        if self.impact == "unknown" or not self.has_new_evidence:
            return "investigate"
        return "correct_and_recheck"
