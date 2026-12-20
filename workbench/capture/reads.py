"""按角色调用关联后续搜读，只保存已校验的计数。"""

import json
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path

from workbench.agents import Role
from workbench.tools.read_metrics import current_read_requests, measure_read_requests

from .decisions import _actor
from .session import current


@contextmanager
def capture_reads(phase: str | None, task_id: int | None, rounds: int) -> Iterator[None]:
    scope = current()
    if not scope or current_read_requests() is not None:
        yield
        return
    stages = scope.settings.stages
    if not (stages.has_retrieval or stages.g or stages.h):
        yield
        return
    track = stages.has_retrieval or stages.g
    with measure_read_requests(track_coverage=True) if track else nullcontext() as sample:
        try:
            yield
        finally:
            try:
                actor = _actor()
                if actor:
                    role = actor["role"]
                    reads = sample.snapshot().get(role) if sample else None
                    coverage = sample.coverage().get(role) if sample else None
                    scope.append(
                        json.dumps(
                            {
                                "event": "role",
                                **actor,
                                "phase": phase
                                if phase
                                in ("document", "breakdown", "task", "test", "repair", "review")
                                else None,
                                "task_id": task_id,
                                "round": rounds + int(phase == "repair"),
                                "tracking_reads": track,
                                "requests": reads.model_dump() if reads else None,
                                "coverage": coverage.model_dump() if coverage else None,
                            }
                        )
                    )
            except Exception:
                scope.warn()


def observe_batch(
    root: Path, role: Role, calls: list[tuple[str, object]], results: list[dict[str, object]]
) -> None:
    if (scope := current()) and (sample := current_read_requests()):
        try:
            sample.record(root, role, calls, results)
        except Exception:
            scope.warn()
