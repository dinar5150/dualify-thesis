from scripts.research.autonomous_joint import parse_batch


def test_slot_positions_survive_invalid_entries_and_only_returned_positions_are_selectable():
    valid = {"domain_constraints": [], "postcondition": "ret == x"}

    rows, selected = parse_batch({"candidates": [None, valid], "selected": 2})
    assert rows[:3] == [{}, valid, {}]
    assert len(rows) == 8
    assert selected == 1

    assert parse_batch({"candidates": [valid], "selected": 2})[1] is None
    assert parse_batch({"candidates": [valid], "selected": True})[1] is None

def test_selection_must_follow_the_candidates_it_ranks():
    assert parse_batch({"selected": 1, "candidates": [{"postcondition": "x == ret"}]})[1] is None


def test_python_bridge_requests_the_implementation_before_the_formula():
    from scripts.research.autonomous_joint import joint_prompt

    direct = joint_prompt("f(x: int) -> int", "Return x.")
    bridge = joint_prompt("f(x: int) -> int", "Return x.", prompt_mode="python")

    assert 'include "python_body"' in bridge
    assert 'include "python_body"' not in direct
    suffix = "Signature:\nf(x: int) -> int\n\nNatural-language specification:\nReturn x."
    assert bridge.endswith(suffix)
    assert bridge.index('include "python_body"') < bridge.index("Then write its domain_constraints")


def test_counterexample_prompt_adds_a_check_to_the_direct_spec_request():
    from scripts.research.autonomous_joint import joint_prompt

    signature, spec = "f(x: int) -> int", "Return x."
    source = f"\n\nSignature:\n{signature}\n\nNatural-language specification:\n{spec}"
    direct = joint_prompt(signature, spec)
    treatment = joint_prompt(signature, spec, prompt_mode="counterexample")

    assert treatment.endswith(source)
    assert treatment.startswith(direct.removesuffix(source))
    assert "output that the contract allows but the specification forbids" in treatment
    assert "python_body" not in treatment
    assert "exactly eight contracts" in treatment


def test_python_bridge_checks_function_syntax_without_running_the_body():
    from scripts.research.autonomous_joint_eval import _python_shape

    args = {"x": "int"}
    assert _python_shape("raise RuntimeError('never evaluated')", args) is not None
    assert _python_shape("return (x", args) is None
    assert _python_shape("break", args) is None
    assert _python_shape("", args) is None
    assert _python_shape("return x", args) == _python_shape("  return x", args)



def test_the_serialized_python_body_must_precede_both_formula_fields():
    from scripts.research.autonomous_joint_eval import _implementation_first

    assert _implementation_first({"python_body": "return x",
                                  "domain_constraints": [], "postcondition": "ret == x"})
    assert not _implementation_first({"postcondition": "ret == x",
                                      "python_body": "return x", "domain_constraints": []})
