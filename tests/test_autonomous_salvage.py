from dualify.phases.p03_smt_checking import CaseSpec
from scripts.research.autonomous_salvage import preserve_boolean_clauses


def test_preserve_independent_clause_without_rewriting_domain():
    case = CaseSpec("research::f", {"x": "int"}, "int")
    result = preserve_boolean_clauses(
        case, ["x >= 0"], "And(ret == x, Length(x) >= 1, ret == ret)"
    )
    assert result == ("ret == x", ["Length(x) >= 1", "ret == ret"])


def test_missing_precondition_translation_cannot_trigger_weakening():
    case = CaseSpec("research::f", {"x": "int"}, "int")
    assert preserve_boolean_clauses(case, ["Length(x) > 0"], "And(ret == x, 2)") is None
