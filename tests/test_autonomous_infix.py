from scripts.research.autonomous_infix import normalize_infix


def test_normalizes_comparisons_under_boolean_precedence_and_preserves_literal():
    source = "ret == 'a && b' || x > 0 And x < 10"
    assert normalize_infix(source) == "Or(ret == String('a && b'), And(x > 0, x < 10))"


def test_recognizes_function_calls_beside_a_spelled_infix_operator():
    source = "And(x > 0, x < 10) Or And(x < 0, ret == x)"
    assert normalize_infix(source) == "Or(And(x > 0, x < 10), And(x < 0, ret == x))"


def test_does_not_repair_missing_operands_or_rewrite_string_literals():
    assert normalize_infix("ret == 'Or &&'") == "ret == 'Or &&'"
    assert normalize_infix("ret == x &&") == "ret == x &&"
    assert normalize_infix("ret == (x > 0 ? 1 : 0)") == "ret == (x > 0 ? 1 : 0)"



def test_normalization_never_discards_a_comprehension():
    formula = "ret == x && All_Distinct([item for item in xs])"
    assert normalize_infix(formula) == formula
