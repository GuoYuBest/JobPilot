"""单次 SWE 作答共享的定位结果。只保留限定名与校验摘要，不跨角色缓存源码。"""

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from workbench.agents import Role

DENIALS = frozenset(
    {
        "invalid_arguments",
        "invalid_item",
        "change_check_failed",
        "unlisted_path",
        "unsupported_selector",
        "invalid_range",
        "unlisted_symbol",
    }
)


@dataclass(repr=False)
class EvidenceScope:
    root: Path
    prompt: str
    change_request: str
    force_gemma: bool = field(default=False, kw_only=True)
    production_paths: tuple[str, ...] = field(default=(), kw_only=True)
    reference_path: str | None = field(default=None, kw_only=True)
    attempted: bool = False
    primary: tuple[str, ...] = ()
    choices: dict[Role, tuple[str, ...]] = field(default_factory=dict)
    candidates: frozenset[str] = frozenset()
    supplement: dict[str, bytes] | None = None
    known: frozenset[str] = frozenset()
    denials: dict[str, Counter[str]] = field(default_factory=dict)

    def record_denial(self, role: Role, reason: str) -> None:
        if reason not in DENIALS:
            raise ValueError("未知的补读拒绝原因")
        self.denials.setdefault(role.value, Counter())[reason] += 1


_active = ContextVar[EvidenceScope | None]("swe_gemma_only", default=None)


def current_evidence() -> EvidenceScope | None:
    return _active.get()


@contextmanager
def use_evidence(
    root: Path,
    prompt: str,
    change_request: str,
    *,
    force_gemma: bool = False,
    production_paths: tuple[str, ...] = (),
    reference_path: str | None = None,
) -> Iterator[EvidenceScope]:
    scope = EvidenceScope(
        root,
        prompt,
        change_request,
        force_gemma=force_gemma,
        production_paths=production_paths,
        reference_path=reference_path,
    )
    token = _active.set(scope)
    try:
        yield scope
    finally:
        _active.reset(token)
