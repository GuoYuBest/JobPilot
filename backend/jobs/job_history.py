"""按同一标准岗位下的两个快照对比解析字段，保留双方的证据。"""

from dataclasses import dataclass
from uuid import UUID

from backend.job_parser import JobField, ParsedJob

from .job_store import JobStore
from .job_transaction import JobConflictError


@dataclass(frozen=True, slots=True)
class FieldChange:
    before: JobField
    after: JobField


def _collect_values(field: JobField) -> tuple[str, ...]:
    """按解析优先级保留不同候选，忽略同值重复出现或证据位置改变。"""
    return tuple(dict.fromkeys(item.value for item in field.evidence if item.value is not None))


def compare_snapshots(store: JobStore, before_id: UUID, after_id: UUID) -> dict[str, FieldChange]:
    """按调用方指定顺序比较。缺失快照或岗位归属不符时不能返回空差异。"""
    with store.transaction() as tx:
        before = tx.get_snapshot(before_id)
        after = tx.get_snapshot(after_id)
        if before is None or after is None:
            raise LookupError("岗位快照不存在")
        if before.source_id != after.source_id:
            first = tx.get_source(before.source_id)
            second = tx.get_source(after.source_id)
            if first is None or second is None or first.job_id != second.job_id:
                raise JobConflictError("只能对比同一岗位的快照")

    changes = {}
    for name in ParsedJob.model_fields:
        old: JobField = getattr(before.parsed, name)
        new: JobField = getattr(after.parsed, name)
        if _collect_values(old) != _collect_values(new):
            changes[name] = FieldChange(old, new)
    return changes
