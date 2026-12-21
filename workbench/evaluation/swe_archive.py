"""离线比较与问题复盘共用的作答回执、题面和度量身份校验。"""

from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from workbench.monitor.backend.json_body import parse_unique_json
from workbench.monitor.backend.swe_api import Outcome, load_report
from workbench.tools.file_snapshot import read_snapshot

from .swe_dataset import Task
from .swe_trial import RECEIPT_BYTES, Arm, TrialReceipt
from .trial_metrics import RoleMetrics, TrialMetrics

OUTPUT = Path(__file__).resolve().parents[2] / "output/tests"


def read_trial_receipt(dest: Path, arm: Arm) -> tuple[Path, TrialReceipt]:
    """读取同一次作答的累计消耗，不触发判分。"""

    def read(path: Path) -> TrialReceipt:
        raw = read_snapshot(path / "receipt.json", RECEIPT_BYTES)
        return TrialReceipt.model_validate(parse_unique_json(raw.decode("utf8")))

    receipt = read(dest)
    if receipt.rag_learning and not receipt.runtime_policy:
        raise ValueError("学习实验只支持新工作台实际策略")
    if receipt.native_agents and (
        arm != "direct" or receipt.runtime_policy or (dest / "continuation").exists()
    ):
        raise ValueError("原生多 Agent 回执与作答入口不符")
    if receipt.runtime_policy and arm != "platform":
        raise ValueError("实际调度策略仅适用于工作台")
    if (dest / "continuation").exists():
        dest = dest / "continuation"
        first = receipt
        receipt = read(dest)
        if (
            arm != "platform"
            or first.runtime_policy
            or receipt.runtime_policy
            or receipt.rag_learning
            or receipt.native_agents
            or first.status != "blocked"
            or not first.request_id
            or first.request_id != receipt.request_id
        ):
            raise ValueError("继续回执与原请求不符")
        # 平台用量按原请求编号汇总，耗时则按各次实际执行累加。
        receipt.elapsed_ms += first.elapsed_ms
    return dest, receipt


class _Calibration(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    baseline: dict[str, dict[str, bool]]


@dataclass(frozen=True)
class Sample:
    round_id: str
    outcome: Outcome
    archive: TrialMetrics | None
    conditions: tuple[object, ...]
    warmups: int | None
    red: int
    green: int

    @property
    def runs(self) -> list[RoleMetrics]:
        return self.archive.runs if self.archive else []

    @property
    def graded(self) -> bool:
        return self.outcome.status in ("resolved", "unresolved")


def load_sample(folder: Path, task: Task, *, receipt: TrialReceipt | None = None) -> Sample:
    try:
        report = load_report(folder / "report.json")
    except FileNotFoundError:
        report = load_report(folder / "dataset.json")
        if any(c.platform for c in report.cases):
            raise ValueError("题集不应包含成绩") from None
    case = next((c for c in report.cases if c.id == task.id), None)
    if (
        not case
        or report.id != folder.name
        or case.requirement != task.requirement
        or case.reference != task.reference
        or case.title != task.title
    ):
        raise ValueError("轮次或题面不匹配")
    side = case.platform
    dest = folder / f"{task.id}-platform"
    if side is None or (side.status == "blocked" and (dest / "continuation").exists()):
        latest = receipt or read_trial_receipt(dest, "platform")[1]
        if side and latest.request_id != side.request_id:
            raise ValueError("原请求不匹配")
        if latest.status not in ("blocked", "error") or (latest.patch_sha256 and receipt is None):
            raise ValueError("未判分的补丁不能计为失败")
        side = latest
    if side.status in ("resolved", "unresolved") and not side.request_id:
        raise ValueError("已判工作台无请求编号")
    raw = read_snapshot(folder / "calibration.json", 1024**2)
    calibration = _Calibration.model_validate(parse_unique_json(raw.decode("utf-8-sig")))
    checks = calibration.baseline.get(task.id, {})
    if sum(checks.values()) != case.green or len(checks) != case.red + case.green:
        raise ValueError("验收基线不匹配")
    calls = side.cache_calls or side.tool_trace
    warmups = sum(c.role == "warmup" for c in calls) if calls else None
    archive = TrialMetrics.load(folder, task.id, side.request_id)
    model = report.model
    runtime = False
    if model.startswith("runtime["):
        prefix, separator, _ = model.partition("] / base=")
        dataset = load_report(folder / "dataset.json")
        if (
            not separator
            or dataset.id != report.id
            or model != (prefix + separator + dataset.model)[:160]
        ):
            raise ValueError("校准模型不匹配")
        runtime = task.id in prefix.removeprefix("runtime[").split(",")
        model = dataset.model
    if isinstance(side, TrialReceipt):
        runtime = side.runtime_policy
    if runtime != bool(archive and archive.conditions.policy == "runtime"):
        raise ValueError("运行策略不匹配")
    if side.rag_learning != bool(archive and archive.conditions.rag_methods):
        raise ValueError("学习实验归档不匹配")
    conditions = (
        model,
        calibration.digest,
        case.base,
        checks,
        archive.conditions if archive else None,
    )
    return Sample(report.id, side, archive, conditions, warmups, case.red, case.green)
