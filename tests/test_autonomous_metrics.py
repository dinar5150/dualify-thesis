import pytest

from dualify.phases.p03_smt_checking import CaseSpec
from scripts.research.autonomous_metrics import (
    Reference,
    _score_arm,
    assess_improved,
    summarize_slots,
)


def test_restricting_the_gold_output_set_is_not_equivalence():
    case = CaseSpec("control", {"x": "int"}, "int")
    result = assess_improved(case, ([], "ret >= x"), ([], "ret == x"))

    assert result["status"] == "non_equivalent"
    assert result["post_soundness"] == "proved"
    assert result["post_completeness"] == "refuted"
    assert result["relation"] == "stronger_post"


@pytest.mark.parametrize(
    ("formula", "reason"),
    [
        ((["x > 0", "x < 0"], "ret == x"), "empty_domain"),
        (([], "ret == ret"), "uninformative_post"),
        (([], "And(ret == x, x > 0)"), "infeasible_output"),
    ],
)
def test_proved_equivalence_can_still_be_vacuous(formula, reason):
    case = CaseSpec("control", {"x": "int"}, "int")
    result = assess_improved(case, formula, formula)

    assert result["formal_equivalence"] == "proved"
    assert result["status"] == "vacuous"
    assert result["reason"] == reason


def test_fixed_tuple_arity_removes_only_type_invalid_counterexamples():
    case = CaseSpec("swap", {"xs": "Tuple[int, int]"}, "Tuple[int, int]")
    gold = ([], "And(ret[0] == xs[1], ret[1] == xs[0])")
    same = (["Length(xs) == 2"], "And(Length(ret) == 2, ret[0] == xs[1], ret[1] == xs[0])")
    wrong = ([], "And(ret[0] == xs[0], ret[1] == xs[1])")

    assert assess_improved(case, gold, same)["status"] == "equivalent"
    assert assess_improved(case, gold, wrong)["status"] == "non_equivalent"


def test_unknown_and_missing_slots_keep_the_full_task_denominator():
    rows = [
        {"benchmark_id": "a", "channel": "spec", "sample": 0, "status": "equivalent"},
        {"benchmark_id": "a", "channel": "spec", "sample": 1, "status": "inconclusive"},
        {"benchmark_id": "b", "channel": "code", "sample": 0, "status": "non_equivalent"},
    ]
    result = summarize_slots(rows, ["a", "b"])

    assert result["spec"]["passes"] == pytest.approx({"1": 0.125, "2": 0.25, "4": 0.5})
    assert result["spec"]["task_count"] == 2
    assert result["spec"]["status_counts"] == {"equivalent": 1, "inconclusive": 1, "missing": 6}
    assert result["code"]["passes"] == {"1": 0, "2": 0, "4": 0}


def test_candidate_security_and_signature_checks_refuse_untrusted_ast():
    case = CaseSpec("control", {"x": "int"}, "int")
    gold = ([], "ret == x")

    assert assess_improved(case, gold, ([], "ret.__class__ == x"))["status"] == "invalid"
    assert assess_improved(case, gold, ([], "ret == extra"))["status"] == "invalid"
    assert assess_improved(case, gold, (["ret > 0"], "ret == x"))["status"] == "invalid"
    escaped_binder = ([], "Or(Exists([i], And(i > 0, ret == i)), ret == i)")
    assert assess_improved(case, gold, escaped_binder)["status"] == "invalid"


def test_exact_partial_gold_can_allow_wrong_returns_on_concrete_inputs():
    case = CaseSpec("control", {"x": "int"}, "int")
    partial = ([], "ret >= x")
    controls = [{"inputs": {"x": 2}, "python": {"return": 2}, "author_domain": True}]

    result = assess_improved(case, partial, partial, controls)

    assert result["status"] == "equivalent"
    assert result["output_totality"] == "proved"
    assert result["bounded_python"]["soundness"] == "passed_observed_gold_domain"
    assert result["bounded_python"]["completeness"] == "refuted_on_observation"


def test_changed_input_cannot_borrow_archived_candidate_when_live_slot_is_missing():
    bid = "test::f"
    case = CaseSpec(bid, {"x": "int"}, "int")
    original = ([], "ret == x")
    corrected = (["x >= 0"], "ret == x")
    reference = Reference(case, original, corrected, {"spec": True, "code": False},
                          {"original_partial": False, "corrected_partial": False}, [])
    archived = {"slot_id": "old", "domain_constraints": [], "postcondition": "ret == x",
                "syntax_ok": True, "historical": {"status": "equivalent", "reason": "frozen"}}
    pool = {(bid, "spec", 0): archived, (bid, "code", 0): archived}

    arm = _score_arm("native", "corrected", "improved", 0, {bid: reference}, {}, pool, {})
    spec, code = arm["slots"][0], arm["slots"][4]
    gold_only = _score_arm("archived", "corrected", "original", 0,
                           {bid: reference}, {}, pool, {})

    assert spec["status"] == "missing"
    assert code["source"] == "same_input_frozen_archive"
    assert code["status"] == "non_equivalent"
    assert gold_only["slots"][0]["status"] == "non_equivalent"


def test_ground_csv_guards_and_informative_witness():
    from scripts.research.autonomous_metrics import _load_references, load_dev

    records, _, _ = load_dev()
    reference = next(ref for ref in _load_references(records).values()
                     if ref.case.benchmark_id.endswith("::csv_first_column"))
    result = assess_improved(
        reference.case, reference.original, reference.original, reference.controls,
    )

    assert result["status"] == "equivalent"
    probes = result["bounded_python"]["observations"]
    assert probes[0]["candidate_pre"] == "true"
    assert probes[0]["candidate_admits_python_output"] == "true"
    assert probes[0]["ground_rejected_return"] == ["a,b", "", "a"]
    assert probes[2]["candidate_pre"] == "false"


def test_ground_metrics_exclude_inputs_outside_the_declared_tuple_shape():
    case = CaseSpec("swap", {"xs": "Tuple[int, int]"}, "Tuple[int, int]")
    gold = ([], "And(ret[0] == xs[1], ret[1] == xs[0])")
    candidate = (["Length(xs) == 2"], "And(ret[0] == xs[1], ret[1] == xs[0])")
    controls = [
        {"inputs": {"xs": [2, 1]}, "python": {"return": [1, 2]}},
        {"inputs": {"xs": [2, 1, 3]}, "python": {"return": [1, 2]}},
    ]

    result = assess_improved(case, gold, candidate, controls)["bounded_python"]

    assert result["soundness"] == "passed_observed_gold_domain"
    assert result["n_gold_admitted"] == 1
    assert result["observations"][1]["gold_pre"] == "false"


def test_second_run_cannot_borrow_missing_native_slots_from_archive():
    from scripts.research.autonomous_metrics import _select_candidate

    archive = {("bid", "spec", 0): {"slot_id": "old"}}
    result = _select_candidate({}, archive, 1, "native", "corrected", "bid", "spec", 0, False)

    assert result == (None, "missing_saved_candidate")



def test_ground_truth_does_not_prove_out_of_bound_quantifier_as_vacuous():
    import z3

    from scripts.research.autonomous_metrics import _truth

    i = z3.Int("i")
    formula = z3.ForAll([i], z3.Implies(i == 1, i == 0))
    assert _truth(formula, limit=1) == "false"


def test_improved_check_rejects_string_literal_changes_by_native_canonicalizer():
    case = CaseSpec("test::f", {"s": "str"}, "str")
    gold = ([], "ret == String('a and b')")
    changed_text = ([], "Or(ret == String('a&&b'), ret == String(''))")

    result = assess_improved(case, gold, changed_text)

    assert result["status"] == "invalid"
    assert "string literal" in result["error"]


def test_z3_python_context_parameter_cannot_consume_a_third_implication_operand():
    case = CaseSpec("test::f", {"x": "int"}, "int")
    gold = ([], "Implies(x <= 0, ret == 1)")
    candidate = ([], "Implies(x <= 0, ret == 1, ret == 2)")

    assert assess_improved(case, gold, candidate)["status"] == "invalid"


def test_legacy_replay_classifies_a_bad_z3_ffi_argument_as_invalid():
    from scripts.research.autonomous_metrics import _assess_original

    case = CaseSpec("test::f", {"x": "int"}, "int")
    gold = ([], "ret == x")
    candidate = ([], "ret == If(Exists([i], x > i, x), 1, 0)")

    result = _assess_original(case, gold, candidate)

    assert result["status"] == "invalid"
    assert result["error_attribution"] == "candidate_type_error"


def test_optional_pair_shape_preserves_none_and_rejects_extra_fields():
    from scripts.research.autonomous_metrics import _assess_original

    case = CaseSpec("test::f", {"x": "int"}, "Optional[Tuple[int, int]]")
    gold = ([], "Or(Length(ret) == 0, ret[0] == x)")
    with_arity = ([], "Or(Length(ret) == 0, And(Length(ret) == 2, ret[0] == x))")

    assert _assess_original(case, gold, with_arity)["status"] == "non_equivalent"
    assert assess_improved(case, gold, with_arity)["status"] == "equivalent"
