"""只运行本文件内固定的虚构样例，从 Python 调用帧独立观察分派。"""

import inspect
import sys
from collections.abc import Callable
from types import FrameType, ModuleType

import pytest
from pydantic import ValidationError

from workbench.retrieval.impact import ImpactIndex, Observation, Site

_RULE = "def resolve(): return trace()\n"


def _qualified(frame: FrameType) -> str:
    code = frame.f_code
    return code.co_filename + ":" + code.co_qualname.replace(".<locals>.", ".")


def _execute(sources: dict[str, str], trace: Callable[[], str], **inputs: object) -> None:
    with pytest.MonkeyPatch.context() as patch:
        for path, code in sources.items():
            module = ModuleType(path.removesuffix(".py"))
            patch.setitem(sys.modules, module.__name__, module)
            module.__dict__.update(inputs, trace=trace)
            exec(compile(code, path, "exec"), module.__dict__)
        module.run()


def _run(sources: dict[str, str], **inputs: object) -> dict[tuple[str, int], str]:
    events: dict[tuple[str, int], str] = {}

    def trace() -> str:
        called = sys._getframe(1)
        caller = called.f_back
        assert caller is not None
        key = (_qualified(caller), caller.f_lineno)
        assert key not in events
        events[key] = _qualified(called)
        return events[key]

    _execute(sources, trace, **inputs)
    return events


def observe_reimport(enabled: bool = True) -> tuple[ImpactIndex, Site, Observation]:
    sources = {
        "primary.py": _RULE,
        "override.py": _RULE,
        "dispatch.py": """from primary import resolve
if enabled:
    from override import resolve
def run():
    return resolve()
""",
    }
    index = ImpactIndex(sources)
    site = Site(
        consumer="dispatch.py:run", line=5, target="primary.py:resolve", branch=f"{enabled=}"
    )
    events = _run(sources, enabled=enabled)
    observation = Observation(
        revision=index.revision,
        site=site,
        actual=events[site.consumer, site.line],
        reference="trace:reimport",
    )
    return index, site, observation


def test_n09_reimport_and_unknown_branch_do_not_inherit_static_binding() -> None:
    index, site, observation = observe_reimport()
    assert ("dispatch.py:run", "caller") in index.leads(site.target, 2)
    assert observation.actual == "override.py:resolve"
    assert index.assess(site, observation).status == "excluded"

    _, unchanged, original = observe_reimport(False)
    assert index.assess(unchanged, original).status == "confirmed"
    assert index.assess(unchanged, observation).status == "unknown"
    unknown = site.model_copy(update={"branch": "enabled=?"})
    pending = observation.model_copy(update={"site": unknown, "actual": None})
    result = index.assess(unknown, pending)
    assert result.status == "unknown" and "补" in result.reason


@pytest.mark.parametrize("decorator", ["", "@builtins.staticmethod", "@alias"])
def test_n10_method_binding_comes_from_receiver_not_parameter_name(decorator: str) -> None:
    call = "Local.invoke(Other())" if decorator else "Local().invoke()"
    sources = {
        "methods.py": f"""import builtins
from builtins import staticmethod as alias
class Other:
    def check(self): return trace()
class Local:
    def check(self): return trace()
    {decorator}
    def invoke(self):
        return self.check()
def run(): return {call}
"""
    }
    index = ImpactIndex(sources)
    site = Site(
        consumer="methods.py:Local.invoke", line=9, target="methods.py:Local.check", branch="run"
    )
    actual = _run(sources)[site.consumer, site.line]
    observation = Observation(
        revision=index.revision, site=site, actual=actual, reference="trace:method"
    )
    assert index.assess(site, None).status == "unknown"
    assert index.assess(site, observation).status == ("excluded" if decorator else "confirmed")
    assert actual == ("methods.py:Other.check" if decorator else site.target)


@pytest.mark.parametrize("local", [True, False])
def test_same_instance_call_with_two_receiver_types(local: bool) -> None:
    sources = {
        "receiver.py": """class Local:
    def check(self): return trace()
class Other:
    def check(self): return trace()
def invoke(receiver):
    return receiver.check()
def run(): return invoke(Local() if local else Other())
"""
    }
    index = ImpactIndex(sources)
    site = Site(
        consumer="receiver.py:invoke", line=6, target="receiver.py:Local.check", branch=f"{local=}"
    )
    actual = _run(sources, local=local)[site.consumer, site.line]
    assert actual == ("receiver.py:Local.check" if local else "receiver.py:Other.check")
    observed = Observation(
        revision=index.revision, site=site, actual=actual, reference="trace:instance"
    )
    assert index.assess(site, None).status == "unknown"
    assert index.assess(site, observed).status == ("confirmed" if local else "excluded")


def test_nested_parameter_shadows_static_method_alias_only_inside_inner() -> None:
    sources = {
        "alias.py": """class Local:
    @staticmethod
    def check(): return trace()
class Other:
    @staticmethod
    def check(): return trace()
def run():
    alias = Local.check
    def inner(alias):
        return alias()
    inner(Other.check)
    return alias()
"""
    }
    index = ImpactIndex(sources)
    events = _run(sources)
    assert events == {
        ("alias.py:run.inner", 10): "alias.py:Other.check",
        ("alias.py:run", 12): "alias.py:Local.check",
    }
    for (consumer, line), actual in events.items():
        site = Site(consumer=consumer, line=line, target="alias.py:Local.check", branch="recovery")
        observed = Observation(
            revision=index.revision, site=site, actual=actual, reference="trace:static-alias"
        )
        assert index.assess(site, None).status == "unknown"
        assert index.assess(site, observed).status == ("excluded" if line == 10 else "confirmed")


def test_nested_decorator_alias_does_not_change_outer_static_method() -> None:
    sources = {
        "decorators.py": """from builtins import staticmethod as alias
class Other:
    def check(self): return trace()
def run():
    def inner(alias):
        class Local:
            def check(self): return trace()
            @alias
            def invoke(self): return self.check()
        return Local().invoke()
    inner(lambda fn: fn)
    class Local:
        def check(self): return trace()
        @alias
        def invoke(self): return self.check()
    return Local.invoke(Other())
"""
    }
    index = ImpactIndex(sources)
    events = _run(sources)
    assert events == {
        ("decorators.py:run.inner.Local.invoke", 9): "decorators.py:run.inner.Local.check",
        ("decorators.py:run.Local.invoke", 15): "decorators.py:Other.check",
    }
    for (consumer, line), actual in events.items():
        target = consumer.removesuffix("invoke") + "check"
        site = Site(consumer=consumer, line=line, target=target, branch="run")
        observed = Observation(
            revision=index.revision, site=site, actual=actual, reference="trace:decorator"
        )
        assert index.assess(site, None).status == "unknown"
        assert index.assess(site, observed).status == ("confirmed" if line == 9 else "excluded")


def test_n11_nested_parameters_unexecuted_calls_and_outer_recovery() -> None:
    sources = {
        "scope.py": """def resolve(): return trace()
def other(): return trace()
def run():
    label: resolve()
    assigned: str = resolve()
    def idle():
        return resolve()
    def inner(resolve):
        return resolve()
    inner(other)
    return resolve()
"""
    }
    index = ImpactIndex(sources)
    events = _run(sources)
    outer = "scope.py:run"
    assert set(events) == {(outer, 5), (outer + ".inner", 9), (outer, 11)}
    for consumer, line, status in (
        (outer, 4, "unknown"),
        (outer, 5, "confirmed"),
        (outer + ".idle", 7, "unknown"),
        (outer + ".inner", 9, "excluded"),
        (outer, 11, "confirmed"),
    ):
        site = Site(consumer=consumer, line=line, target="scope.py:resolve", branch="recovery")
        observation = Observation(
            revision=index.revision,
            site=site,
            actual=events.get((consumer, line)),
            reference="trace:recovery",
        )
        assert index.assess(site, observation).status == status
    # 即使有人把真实观察误抄到注解或内层的行号，程序也能发现位置不符。
    for line in (4, 7, 9):
        misplaced = site.model_copy(update={"line": line})
        wrong = observation.model_copy(update={"site": misplaced})
        assert index.assess(misplaced, wrong).status == "unknown"


def test_dynamic_registration_without_leads_needs_an_observation_of_the_selected_handler() -> None:
    sources = {
        "registry.py": """def run():
    def handler(): return trace()
    registry = {'resume': handler}
    return registry[mode]()
"""
    }
    index = ImpactIndex(sources)
    site = Site(
        consumer="registry.py:run", line=4, target="registry.py:run.handler", branch="resume"
    )
    assert index.leads(site.target, 5) == ()
    assert index.assess(site, None).status == "unknown"
    observation = Observation(
        revision=index.revision,
        site=site,
        actual=_run(sources, mode="resume")[site.consumer, site.line],
        reference="trace:registry",
    )
    assert index.assess(site, observation).status == "confirmed"


def _observe_calls(source: str) -> tuple[ImpactIndex, list[Observation]]:
    sources = {"calls.py": source}
    index = ImpactIndex(sources)
    observed: list[Observation] = []

    def trace() -> str:
        called = sys._getframe(1)
        caller = called.f_back
        assert caller is not None
        position = inspect.getframeinfo(caller, context=0).positions
        assert position is not None and position.col_offset is not None
        site = Site(
            consumer=_qualified(caller),
            line=caller.f_lineno,
            column=position.col_offset,
            target="calls.py:resolve",
            branch="normal",
        )
        actual = _qualified(called)
        observed.append(
            Observation(
                revision=index.revision,
                site=site,
                actual=actual,
                reference=f"trace:{site.line}:{site.column}",
            )
        )
        return actual

    _execute(sources, trace)
    return index, observed


def test_same_line_alias_needs_matching_utf8_byte_column_for_each_observation() -> None:
    line = "def run(): return '中' + resolve() + other()"
    index, observed = _observe_calls(_RULE + "other = resolve\n" + line)
    assert [obs.site.column for obs in observed] == [
        line.encode().index(b"resolve"),
        line.encode().index(b"other"),
    ]
    for obs in observed:
        assert obs.actual == "calls.py:resolve"
        assert index.assess(obs.site, obs).status == "confirmed"
        for column in (None, line.index("resolve"), 999):
            wrong = obs.site.model_copy(update={"column": column})
            assert index.assess(wrong, obs.model_copy(update={"site": wrong})).status == "unknown"
    assert index.assess(observed[0].site, observed[1]).status == "unknown"


@pytest.mark.parametrize(
    "statement",
    [
        "return resolve(), (x for x in resolve())",
        "return resolve(), (lambda x=resolve(): x)",
        "return (x for x in resolve())",
        "return lambda x=resolve(): x",
        "return lambda *, x=resolve(): x",
        "def inner(x=resolve()): pass",
        "def inner(*, x=resolve()): pass",
        "def inner(x=resolve(), *, y=resolve()): pass",
    ],
)
def test_immediate_calls_in_nested_expressions_belong_to_outer_frame(statement: str) -> None:
    line = "    " + statement
    index, observed = _observe_calls(_RULE + "def run():\n" + line)
    columns = [i for i in range(len(line)) if line.startswith("resolve()", i)]
    assert [obs.site.column for obs in observed] == columns
    for obs in observed:
        assert (obs.site.consumer, obs.site.line, obs.actual) == (
            "calls.py:run",
            3,
            "calls.py:resolve",
        )
        assert index.assess(obs.site, obs).status == "confirmed"
        row = obs.site.model_copy(update={"column": None})
        expected = "unknown" if len(columns) > 1 else "confirmed"
        assert index.assess(row, obs.model_copy(update={"site": row})).status == expected


def test_decorator_expression_and_base_class_are_evaluated_by_the_defining_frame() -> None:
    source = """def resolve(value): trace(); return value
def run():
    @resolve(lambda fn: fn)
    def inner(): pass
    class Child(resolve(object)): pass
"""
    index, observed = _observe_calls(source)
    assert [(obs.site.line, obs.site.column) for obs in observed] == [(3, 5), (5, 16)]
    for obs in observed:
        assert obs.site.consumer == "calls.py:run" and obs.actual == "calls.py:resolve"
        assert index.assess(obs.site, obs).status == "confirmed"


def test_deferred_frames_and_unevaluated_annotations_are_not_outer_calls() -> None:
    source = """from __future__ import annotations
def resolve(): return trace()
def run():
    callback = lambda: resolve()
    items = (resolve() for x in (1,))
    def inner(value: resolve() = None):
        return resolve()
    label: resolve()
    return callback(), next(items), inner()
"""
    index, observed = _observe_calls(source)
    assert [(obs.site.consumer, obs.site.line) for obs in observed] == [
        ("calls.py:run.<lambda>", 4),
        ("calls.py:run.<genexpr>", 5),
        ("calls.py:run.inner", 7),
    ]
    for obs in observed:
        assert obs.actual == "calls.py:resolve"
        assert obs.site.column == source.splitlines()[obs.site.line - 1].index("resolve()")
    nested = observed[-1]
    assert index.assess(nested.site, nested).status == "confirmed"
    for line in (4, 5, 6, 7, 8):
        column = source.splitlines()[line - 1].index("resolve()")
        for start in (column, None):
            misplaced = nested.site.model_copy(
                update={"consumer": "calls.py:run", "line": line, "column": start}
            )
            wrong = nested.model_copy(update={"site": misplaced})
            assert index.assess(misplaced, wrong).status == "unknown"


@pytest.mark.parametrize("expression", ["factory()()", "resolve()"])
def test_shared_start_and_incorrect_column_are_not_unique_coordinates(expression: str) -> None:
    line = "def run(): return " + expression
    sources = {"calls.py": _RULE + "def factory(): return resolve\n" + line}
    index = ImpactIndex(sources)
    column = line.index(expression)
    actual = _run(sources)["calls.py:run", 3]
    assert actual == "calls.py:resolve"
    for start in (None, column, column + 1):
        site = Site(
            consumer="calls.py:run", line=3, column=start, target="calls.py:resolve", branch="run"
        )
        obs = Observation(
            revision=index.revision, site=site, actual=actual, reference="trace:chain"
        )
        expected = "confirmed" if expression == "resolve()" and start != column + 1 else "unknown"
        assert index.assess(site, obs).status == expected
    with pytest.raises(ValidationError):
        Site.model_validate({**site.model_dump(), "column": -1})


def test_snapshot_is_read_only_and_observations_are_not_portable() -> None:
    sources = {"sample.py": _RULE + "def run(): return resolve()\n"}
    index = ImpactIndex(sources)
    site = Site(consumer="sample.py:run", line=2, target="sample.py:resolve", branch="normal")
    observation = Observation(
        revision=index.revision,
        site=site,
        actual=_run(sources)[site.consumer, site.line],
        reference="trace:direct",
    )
    sources["sample.py"] += "raise RuntimeError('must not execute')\n"
    newer = ImpactIndex(sources)
    assert newer.revision != index.revision
    assert index.assess(site, observation).status == "confirmed"
    assert newer.assess(site, observation).status == "unknown"
    assert index.leads(site.target, 0) == ()
    assert index.assess(site, None).status == "unknown"
    for key in ("other.py:resolve", "sample.py:missing"):
        wrong = observation.model_copy(update={"actual": key})
        assert index.assess(site, wrong).status == "unknown"
        for field in ("consumer", "target"):
            invalid = site.model_copy(update={field: key})
            wrong = observation.model_copy(update={"site": invalid})
            assert index.assess(invalid, wrong).status == "unknown"
    with pytest.raises(ValidationError):
        Site.model_validate({**site.model_dump(), "line": True})
    with pytest.raises(ValidationError):
        Observation.model_validate({**observation.model_dump(), "reference": " "})
    for invalid_sources in ({"other.ts": ""}, {"../fake.py": ""}, {"a.py": "", "A.py": ""}):
        with pytest.raises(ValueError):
            ImpactIndex(invalid_sources)


@pytest.mark.parametrize(
    "body",
    ["def run(:", "def run(): resolve(); resolve()", "def run(): resolve()\n" + _RULE],
)
def test_ambiguous_or_unparseable_site_cannot_confirm(body: str) -> None:
    index = ImpactIndex({"sample.py": _RULE + body})
    site = Site(consumer="sample.py:run", line=2, target="sample.py:resolve", branch="normal")
    events = _run({"sample.py": _RULE + "def run(): resolve()"})
    suspect = Observation(
        revision=index.revision,
        site=site,
        actual=events[site.consumer, site.line],
        reference="trace:misattributed",
    )
    assert index.assess(site, suspect).status == "unknown"
