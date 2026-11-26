import pytest

from dualify.phases.p03_smt_checking import CaseSpec
from scripts.research.oracle_comparison import compare


def test_contradictory_domain_conjuncts_survive_comparison():
    case = CaseSpec("control", {"x": "int"}, "int")
    result = compare(case, (["x >= 0", "x < 0"], "ret == x"), ([], "ret == x"))
    assert result["status"] == "non_equivalent"
    assert result["reason"] == "pre_xor_sat"
    assert result["checks"]["pre_xor"]["status"] == "sat"


def test_common_domain_can_prove_posts_with_different_vocabulary():
    case = CaseSpec("control", {"x": "int", "y": "int"}, "int")
    result = compare(case, (["x == y"], "ret == x + 1"), (["x == y"], "ret == y + 1"))
    assert result["status"] == "equivalent"
    assert result["lexical_diagnostic"] == "disjoint_post_vocab"
    assert result["checks"]["post_xor_on_common_domain"]["status"] == "unsat"


def test_mixed_tuple_projections_preserve_literal_strings_and_sort():
    case = CaseSpec("control", {}, "Tuple[int, int, str]")
    gold = ([], "And(ret[0] == 1, ret[ 2 ] == String('ret[2]'))")
    same = ([], "And(ret[0] == 1, ret[-1] == String('ret[2]'))")
    different = ([], "And(ret[0] == 1, ret[2] == String('_tuple_component_2'))")
    assert compare(case, gold, same)["status"] == "equivalent"
    assert compare(case, gold, different)["status"] == "non_equivalent"
    legacy = compare(case, gold, same, typed_tuple=False)
    assert legacy["status"] == "unclassified"


@pytest.mark.parametrize("post", ["ret[3] == 0", "ret[0:2] == 0", "ret[i] == 0", "ret[0]"])
def test_invalid_mixed_tuple_formulas_get_a_translation_error(post):
    case = CaseSpec("control", {"i": "int"}, "Tuple[int, int, str]")
    result = compare(case, ([], "Length(ret[2]) >= 0"), ([], post))
    assert result["status"] == "unclassified"
    assert result["reason"] == "translation_error"


def test_solver_unknown_stays_inconclusive_and_reports_reason():
    case = CaseSpec("control", {"x": "float"}, "int")
    result = compare(case, ([], "ret == 0"), ([], "And(ret == 0, 2**x != 3)"))
    assert result["status"] == "inconclusive"
    assert result["checks"]["post_xor_on_common_domain"]["reason_unknown"]
