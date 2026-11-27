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
