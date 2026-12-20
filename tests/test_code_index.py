"""离线验证源码索引的范围、静态引用和歧义处理。"""

import pytest

from workbench.retrieval.code_index import Symbol, parse_symbols
from workbench.retrieval.index import SourceIndex


def test_direct_bases_use_only_resolved_classes_from_the_same_snapshot() -> None:
    index = SourceIndex(
        {
            "pkg/__init__.py": "from .models import Record as PublicRecord",
            "pkg/models.py": "class Record: pass\nclass Field: pass\n",
            "pkg/jobs.py": (
                "from pkg import PublicRecord as Row\n"
                "from .models import Field\n"
                "from external import Unknown\n"
                "class Audit: pass\n"
                "class Job(Row[int], Audit, Unknown):\n    user: Field\n"
                "class Pending(Job): pass\n"
                "class Loop(Loop): pass\n"
                "def factory(): pass\n"
                "class Unsupported(factory, Unknown): pass\n"
            ),
        }
    )
    job = "pkg/jobs.py:Job"
    assert index.direct_bases == {
        job: {"pkg/models.py:Record", "pkg/jobs.py:Audit"},
        "pkg/jobs.py:Pending": {job},
    }
    assert index.contracts[job] == {"pkg/models.py:Field"}
    assert index.symbols[job].refs == {
        "pkg.py:PublicRecord",
        "pkg/models.py:Record",
        "pkg/jobs.py:Audit",
        "external.py:Unknown",
        "pkg/models.py:Field",
    }
    assert not index.symbols[job].calls


def test_source_ranges_and_cards_never_require_imports() -> None:
    source = (
        "raise RuntimeError('do not execute')\r\n"
        "class Worker:\r\n"
        "    @unknown\r\n"
        "    async def read(self, a, /, *, b):\r\n"
        '        """读取   结果"""\r\n'
        "        return a + b\r\n"
        "# end\r\n"
    )
    rows = parse_symbols("pkg/x.py", source)
    key = "pkg/x.py:Worker.read"
    assert rows[key] == Symbol(
        key, 3, 6, "\n".join(source.splitlines()[2:6]), f"{key} (a,b) 读取 结果"
    )
    assert rows["pkg/x.py:Worker"].card == "pkg/x.py:Worker class"
    assert parse_symbols("pkg/x.py", "a = 0") == {}
    with pytest.raises(SyntaxError):
        parse_symbols("pkg/x.py", "def broken(")


def test_leading_fields_exclude_method_locals_and_shared_statement_lines() -> None:
    code = (
        "@decorate\nclass Invoice:\n    total: int = (\n        1\n    )\n"
        "    def settle(self):\n        tax: int = 2\n"
        "class Mixed:\n    amount: int = 1; save()\n    tax: int = 2\n"
        "class Late:\n    prepare()\n    amount: int = 1\n"
    )
    rows = parse_symbols("pkg/x.py", code)
    assert rows["pkg/x.py:Invoice"].fields_end == 5
    for name in ("Invoice.settle", "Mixed", "Late"):
        assert rows[f"pkg/x.py:{name}"].fields_end is None


def test_imports_owners_and_direct_references() -> None:
    rows = parse_symbols(
        "pkg/tasks/job.py",
        """
import pkg.store
import extra.api as api
from ..base import Base
from . import checks as verify
from .events import Event as E
from pkg.auth import allow as guard

def local(): pass

class Job(Base):
    @guard
    async def run(self, event: E):
        self.check()
        await api.push(event.read())
        pkg.store.save(local())

    @classmethod
    def start(cls):
        cls.check()
        Job.stop()

    def check(self):
        verify.check()

    def stop(self): pass
""",
    )
    job = "pkg/tasks/job.py:Job"
    assert rows[job + ".run"].refs == {
        job + ".check",
        "pkg/auth.py:allow",
        "pkg/tasks/events.py:Event",
        "pkg/tasks/events.py:Event.read",
        "extra/api.py:push",
        "pkg/store.py:save",
        "pkg/tasks/job.py:local",
    }
    assert rows[job + ".start"].refs == {job + ".check", job + ".stop", job}
    assert rows[job + ".check"].refs == {"pkg/tasks/checks.py:check"}
    assert {"pkg/base.py:Base", "pkg/tasks/checks.py:check"} <= rows[job].refs
    assert job not in rows[job].refs


def test_ambiguous_definitions_shadowing_and_dynamic_calls() -> None:
    rows = parse_symbols(
        "pkg/x.py",
        """
from .a import read
from .a import save
from .b import save
from .a import load
load = other

def twice(): pass
def twice(): pass
class Dup:
    def one(self): pass
class Dup:
    def two(self): pass

def run(read):
    twice()
    read()
    save()
    load()

class Worker:
    def check(self): pass
    @staticmethod
    def static(self):
        self.check()
    def dynamic(self, other):
        other.check()
        getattr(self, 'check')()
        read = other
        read()
    def rebound(self, other):
        self = other
        self.check()
""",
    )
    assert set(rows) == {
        "pkg/x.py:run",
        "pkg/x.py:Worker",
        "pkg/x.py:Worker.check",
        "pkg/x.py:Worker.static",
        "pkg/x.py:Worker.dynamic",
        "pkg/x.py:Worker.rebound",
    }
    assert all(not row.refs for row in rows.values())
