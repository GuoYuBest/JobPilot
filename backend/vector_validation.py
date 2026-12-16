"""模型输出和余弦向量存储共用的数值约束。"""

import math
from collections.abc import Sequence
from numbers import Real


def measure_vector_norm(vector: Sequence[float], dimension: int) -> float:
    """检查维度和数值，再返回可用于归一化的 L2 范数。"""
    if len(vector) != dimension:
        raise ValueError(f"向量维度应为 {dimension}，实际为 {len(vector)}")
    if any(isinstance(v, bool) or not isinstance(v, Real) for v in vector):
        raise ValueError("向量元素必须是实数")
    norm = math.hypot(*vector)
    if not math.isfinite(norm) or norm == 0:
        raise ValueError("余弦向量的范数必须是有限正数")
    return norm
