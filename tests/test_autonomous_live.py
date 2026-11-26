from scripts.research.autonomous_live import compact_prompt, prepare


def test_typed_prompt_uses_only_the_supplied_source_channel():
    spec = compact_prompt("f(x: int) -> int", "spec", "Return twice x.", typed=True)
    assert "Return twice x." in spec
    assert "Natural-language specification:" in spec
    assert "Python implementation:" not in spec


def test_candidate_is_recovered_only_through_known_syntax():
    result = prepare({"domain_constraints": [], "postcondition": "And(ret == x, x >= 0))"}, {"x"})
    assert result["syntax_ok"]
    assert result["postcondition"] == "And(ret == x, x >= 0)"
    bad = prepare({"domain_constraints": [], "postcondition": "ret == mystery(x)"}, {"x"})
    assert not bad["syntax_ok"]


def test_missing_model_output_remains_unavailable():
    result = prepare({}, {"x"})
    assert result["postcondition"] is None
    assert not result["syntax_ok"]
