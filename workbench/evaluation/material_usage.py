"""G 源码与差异的签收统计。每份首次重读计一次，回执开销则逐次累计。"""

from collections.abc import Sequence
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from workbench.agents import Role
from workbench.monitor.backend.monitor_events import MonitorEvent

type _Count = Annotated[int, Field(ge=0, le=2**53 - 1)]


class MaterialCounts(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)
    deliveries: _Count
    reread_deliveries: _Count | None
    rereads: _Count
    before_tokens: _Count
    after_tokens: _Count
    reread_tokens: _Count

    @model_validator(mode="after")
    def check_counts(self) -> Self:
        distinct = self.reread_deliveries
        if (
            (not self.deliveries and (self.rereads or self.before_tokens or self.after_tokens))
            or min(self.before_tokens, self.after_tokens) < self.deliveries
            or self.reread_tokens < self.rereads
            or (
                distinct is not None
                and (
                    distinct > min(self.deliveries, self.rereads)
                    or bool(distinct) != bool(self.rereads)
                )
            )
            or (not self.rereads and self.reread_tokens)
        ):
            raise ValueError("精简签收与重读计量不一致")
        return self

    @property
    def reread_rate(self) -> float | None:
        if not self.deliveries or self.reread_deliveries is None:
            return None
        return self.reread_deliveries / self.deliveries

    @property
    def net_tokens(self) -> int:
        return self.before_tokens - self.after_tokens - self.reread_tokens

    @classmethod
    def combine(cls, rows: Sequence[Self]) -> Self:
        distinct = [r.reread_deliveries for r in rows if r.deliveries]
        return cls(
            deliveries=sum(r.deliveries for r in rows),
            reread_deliveries=(
                None if None in distinct else sum(x for x in distinct if x is not None)
            ),
            rereads=sum(r.rereads for r in rows),
            before_tokens=sum(r.before_tokens for r in rows),
            after_tokens=sum(r.after_tokens for r in rows),
            reread_tokens=sum(r.reread_tokens for r in rows),
        )


class MaterialUsage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)
    read: MaterialCounts
    diff: MaterialCounts

    @property
    def total(self) -> MaterialCounts:
        return MaterialCounts.combine([self.read, self.diff])


def _count(events: list[MonitorEvent], delivery: str, reread: str) -> MaterialCounts:
    delivered: dict[tuple[str, str], int] = {}
    repeated: set[tuple[str, str]] = set()
    unlinked: set[int] = set()
    deliveries = rereads = before = after = cost = 0
    for row in events:
        if row.event not in (delivery, reread):
            continue
        original, sent = row.before_tokens, row.after_tokens
        if row.event == delivery and row.elapsed_ms is not None:
            # 同名的模型调用只记耗时和用量，不代表交付。
            if original is not None or sent is not None:
                raise ValueError("混合的调用与交付事件")
            continue
        if not sent or row.elapsed_ms is not None:
            raise ValueError("缺少签收计量")
        key = (row.agent_call_id, row.item_id) if row.agent_call_id and row.item_id else None
        if row.event == delivery:
            if not original:
                raise ValueError("缺少原文计量")
            if key:
                if key in delivered:
                    raise ValueError("重复签收")
                delivered[key] = original
            else:
                # 旧日志只能统计次数和回执估值，不能按相同的估值推断编号。
                unlinked.add(original)
            deliveries += 1
            before += original
            after += sent
        else:
            if original is not None:
                raise ValueError("重读事件混入原件")
            if key:
                if delivered.get(key) != sent:
                    raise ValueError("原件签收与重读不匹配")
                repeated.add(key)
            elif sent not in unlinked:
                raise ValueError("缺少先前签收的原件")
            rereads += 1
            cost += sent
    return MaterialCounts(
        deliveries=deliveries,
        reread_deliveries=None if unlinked else len(repeated),
        rereads=rereads,
        before_tokens=before,
        after_tokens=after,
        reread_tokens=cost,
    )


def measure_materials(events: list[MonitorEvent]) -> MaterialUsage:
    """调用方已核对请求起止与身份。相同调用的编号不可跨角色或种类复用。"""
    owners: dict[str, Role | None] = {}
    kinds: dict[tuple[str, str], bool] = {}
    for row in events:
        if row.event not in (
            "material.read",
            "material.diff",
            "material.reread",
            "material.diff_reread",
        ):
            continue
        if row.agent_call_id:
            if owners.setdefault(row.agent_call_id, row.role) != row.role:
                raise ValueError("签收角色冲突")
            if row.item_id:
                key = (row.agent_call_id, row.item_id)
                diff = row.event in ("material.diff", "material.diff_reread")
                if kinds.setdefault(key, diff) != diff:
                    raise ValueError("签收材料类型冲突")
        elif row.item_id:
            raise ValueError("缺少签收角色调用")
    return MaterialUsage(
        read=_count(events, "material.read", "material.reread"),
        diff=_count(events, "material.diff", "material.diff_reread"),
    )
