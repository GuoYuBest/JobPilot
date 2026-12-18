"""用虚构 Python 片段核对首轮展示和补查范围。"""

import pytest

from workbench.context.source_lines import inspect_lines


def test_contract_labels_keep_constraints_on_the_same_line() -> None:
    code = """class Ticket(Record):
    options = config.ConfigDict(
        strict=True, extra="forbid", frozen=True
    )
    status: typing.Literal["open", "closed"] = Field()
    @field_validator("status", mode="before")
    def check(cls, value):
        return normalize(value)
    @model_validator(mode="after")
    def validate(self):
        return self"""
    assert inspect_lines(code, "normalize") == (set(), 8, set(), {"status": (5, 5)})
    assert inspect_lines('class Flag(StrEnum):\n    DONE = "done"', None) == (
        set(),
        None,
        set(),
        {},
    )
    assert inspect_lines('state: Literal["on", "off"] = "on"', None) == (set(), None, set(), {})


def test_field_ranges_require_unique_declarations_in_one_class() -> None:
    code = '''    class Ticket:
        """private
        ghost: int = 0
        """
        revision: int = Field(
            default=1, ge=1
        )
        value: int
        value = 2
        amount: int
        amount: float
        price: int
        def price(self): return 0
        if enabled:
            optional: int
        class Nested:
            unit: int'''
    assert inspect_lines(code, None)[3] == {"revision": (5, 7)}
    assert inspect_lines("class A: x: int\nclass B: y: int", None)[3] == {}
    assert inspect_lines("def run():\n    class A: x: int", None)[3] == {}


def test_sensitive_statements_and_non_enum_assignments_stay_hidden() -> None:
    code = """class Mode(Enum):
    PASSWORD = (
        "FakeValue"
    )
    settings.value = "private"
    ALIAS = OTHER = "value"
    SAFE = "open"
    secret: Literal[
        "another"
    ]"""
    assert inspect_lines(code, None)[0] == {2, 3, 4, 5, 6, 8, 9, 10}


def test_non_code_is_distinct_from_missing_logic() -> None:
    code = '''    def apply(self):
        """private
        details"""
        # comment

        value = "private"
        return value  # comment'''
    assert inspect_lines(code, "value") == ({2, 3, 4, 6, 7}, 6, {2, 3, 4, 5}, {})
    assert inspect_lines('def apply(): "private"; return 1', None) == ({1}, None, set(), {})
    assert inspect_lines('def apply():\n    "private"; return 1', None) == ({2}, None, set(), {})


@pytest.mark.parametrize(
    "expr",
    [
        'ConfigDict(extra="forbid", label="private")',
        'ConfigDict(extra="private")',
        'other(extra="forbid")',
        'field_validator(get_name("private"))',
        'model_validator(mode="private")',
        'Literal["private text"]',
        'Literal["token12345678"]',
        'Literal["one" + "two"]',
        '"private"',
        'b"private"',
        "12345678",
    ],
)
def test_unverified_literals_are_not_complete(expr: str) -> None:
    assert inspect_lines("value = " + expr, None) == ({1}, None, set(), {})


def test_literal_default_must_be_declared() -> None:
    assert inspect_lines('state: Literal["on", "off"] = "other"', None) == ({1}, None, set(), {})


@pytest.mark.parametrize("prefix", ["", "f", "r", "b"])
def test_multiline_strings_are_fully_omitted(prefix: str) -> None:
    code = "def run():\n    return " + prefix + '"""private\n{value}\nmore"""'
    assert inspect_lines(code, None) == ({2, 3, 4}, None, set(), {})
