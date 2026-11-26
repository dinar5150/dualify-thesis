import pytest

from scripts.research.dev_repair import remove_surplus_closers


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        ("And(Length(ret) == 2, x > 0)))", "And(Length(ret) == 2, x > 0)"),
        ("And(x > 0,\n    x < 5))", "And(x > 0,\n    x < 5)"),
        ("Contains(x, ')')", "Contains(x, ')')"),
        ("And(x > 0)) + 5", "And(x > 0)) + 5"),
        ("Or(x > 0,", "Or(x > 0,"),
        ("x + 2)", "x + 2"),
    ],
)
def test_only_surplus_trailing_parentheses_are_recovered(formula, expected):
    assert remove_surplus_closers(formula) == expected
