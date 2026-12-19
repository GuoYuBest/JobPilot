"""一次代码检索内的本机 Gemma 调用与用量，不保存任务或模型输出。"""

from collections.abc import Iterator
from contextlib import contextmanager

from workbench.models.query_features import extract_features, select_candidates


class GemmaSession:
    """按检索请求创建，累计调用尝试、失败和有依据的 Token 数。"""

    def __init__(self) -> None:
        self.calls = 0
        self.failures = 0
        self.tokens: int | None = None
        self.usage_reports = 0

    def _record_tokens(self, count: int) -> None:
        self.usage_reports += 1
        self.tokens = (self.tokens or 0) + count

    @contextmanager
    def _track_call(self) -> Iterator[None]:
        self.calls += 1
        try:
            yield
        except (ValueError, RuntimeError):
            self.failures += 1
            raise

    def keywords(self, task: str) -> tuple[str, ...]:
        """生成检索词。调用方仅可用它们在已授权范围内匹配源码。"""
        with self._track_call():
            return extract_features(task, for_code=True, record_tokens=self._record_tokens)

    def select(
        self, task: str, cards: list[str], *, for_definitions: bool = False
    ) -> tuple[int, ...]:
        """候选卡按传入顺序从 1 编号，空选为有效结果。"""
        with self._track_call():
            return select_candidates(
                task, cards, record_tokens=self._record_tokens, for_definitions=for_definitions
            )
