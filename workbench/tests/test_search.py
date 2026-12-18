"""在内存虚构源码中测试定义、歧义以及与测试用例的静态联系。"""

from workbench.retrieval.index import SourceIndex
from workbench.retrieval.search import search


def test_exact_names_ambiguity_and_path_hint() -> None:
    index = SourceIndex(
        {
            "pkg/card.py": "class Card:\n    def pay(self): pass",
            "pkg/cash.py": "def pay(): pass",
            "tests/test_fake.py": "def pay(): pass",
            "pkg/dup.py": "def retry(): pass\ndef retry(): pass",
            "pkg/error.py": "def bad(",
        }
    )
    assert index.errors == ("pkg/error.py",)
    card = index.symbols["pkg/card.py:Card.pay"]
    cash = index.symbols["pkg/cash.py:pay"]
    assert search(index, "核实 pay 实现", ()) == ([card, cash], True)
    assert search(index, "核实 Card.pay", ("cash",)) == ([card], False)
    assert search(index, "核实 cash.py 中的 pay", ()) == ([cash], False)
    assert search(index, "核实 other.py 中的 pay", ()) == ([], False)
    assert search(index, "核实 retry", ()) == ([], True)


def test_source_evidence_and_empty_answers() -> None:
    index = SourceIndex(
        {
            "pkg/box.py": 'def handle():\n    """仓库物料盘点。"""',
            "pkg/job.py": "class Run: pass",
            "tests/test_job.py": "def test_job(): return '退货付款'",
        }
    )
    box = index.symbols["pkg/box.py:handle"]
    assert search(index, "找出仓库物料盘点逻辑", ()) == ([box], False)
    assert search(index, "退货付款", ()) == ([], False)
    assert search(index, "无匹配，排除 handle", ("handle",)) == ([], False)
    assert search(index, "任务实例", ("Run",)) == ([index.symbols["pkg/job.py:Run"]], False)
    assert search(SourceIndex({}), "搜索 handle", ()) == ([], False)


def test_direct_alias_call_reference_and_test_budget() -> None:
    index = SourceIndex(
        {
            "pkg/cards.py": "def charge(): pass",
            "pkg/user.py": """
from .cards import charge as pay
class Client:
    def checkout(self): pay()
def get_handler(): return pay
def shadow(pay): pay()
""",
            "tests/test_cards.py": """
from pkg.cards import charge
def helper(): charge()
def test_transaction(): charge()
""",
        }
    )
    definitions, _ = search(index, "查找 charge", ())
    expected = [
        ("pkg/user.py:Client.checkout", "caller"),
        ("tests/test_cards.py:test_transaction", "test"),
        ("pkg/user.py:get_handler", "reference"),
        ("tests/test_cards.py:helper", "test"),
    ]
    for limit in (0, 1, 2, 3, 9):
        found = index.related(definitions, limit)
        assert [(item.name, kind) for item, kind in found] == expected[:limit]


def test_multiple_targets_report_caller_once_and_ignore_dynamic_bindings() -> None:
    index = SourceIndex(
        {
            "pkg/user.py": """
class Client:
    def prepare(self): pass
    def send(self): pass
    def dispatch(self):
        callback = self.prepare
        self.send()
    def dynamic(self):
        getattr(self, 'send')()
"""
        }
    )
    targets, _ = search(index, "找到 Client.prepare 和 Client.send", ())
    assert len(targets) == 2
    assert index.related(targets, 8) == [(index.symbols["pkg/user.py:Client.dispatch"], "caller")]


def test_limit_and_deterministic_order() -> None:
    files = {f"p{i}.py": "def save(): pass" for i in reversed(range(15))}
    results, ambiguous = search(SourceIndex(files), "save", ())
    assert ambiguous
    assert [s.name for s in results] == sorted(f"{p}:save" for p in files)[:8]


def test_tests_prefer_task_and_module_with_file_diversity() -> None:
    source = "from pkg.billing_models import Card\n"
    index = SourceIndex(
        {
            "pkg/billing_models.py": "class Card: pass",
            "tests/test_archive.py": source + "def test_save(): Card()",
            "tests/test_billing.py": source + "def test_charge(): Card()\ndef test_close(): Card()",
            "tests/test_mail.py": source + "def test_receipt(): Card()",
        }
    )
    targets, _ = search(index, "Card", ())
    rows = index.related(targets, 4, "Card receipt")
    assert [item.name.split(":")[1] for item, _ in rows] == [
        "test_receipt",
        "test_charge",
        "test_save",
        "test_close",
    ]
