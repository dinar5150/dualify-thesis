"""Проверки нового экспериментального кода; никаких платных или live-запросов."""

import json

import pytest

from experiments.synthetic.audit import audit_dataset
from experiments.synthetic.contracts import score
from experiments.synthetic.dataset import build_dataset
from experiments.synthetic.evaluate import (
    confidence,
    evaluate_pool,
    ordered_metrics,
    parse_response,
    pass_at_k,
    random_metrics,
    search_pairs,
)
from experiments.synthetic.generate import plan, prompt


def test_dataset_split_and_audit():
    cases = build_dataset(1)
    assert len(cases) == 8
    dev = {case["family"] for case in cases if case["split"] == "dev"}
    heldout = {case["family"] for case in cases if case["split"] == "eval"}
    assert dev and heldout and not dev & heldout
    assert audit_dataset(cases)["passed"] is True


def test_checker_accepts_semantic_equivalence():
    case = next(c for c in build_dataset(1) if c["family"] == "affine")
    alternative = {"domain_constraints": [], "postcondition": "ret == x + x + 3"}
    assert score(case, alternative)["status"] == "equivalent"
    alternative["postcondition"] = "ret == x + x + 4"
    assert score(case, alternative)["status"] == "non_equivalent"
    alternative["postcondition"] = "ret == x.__class__"
    assert score(case, alternative)["status"] == "invalid"
    alternative["postcondition"] = "ret + x"
    assert score(case, alternative)["status"] == "invalid"


def test_prompt_only_contains_requested_source():
    case = next(c for c in build_dataset(1) if c["family"] == "cap")
    spec = prompt(case, "spec", 8)
    code = prompt(case, "code", 8)
    assert case["spec"] in spec
    assert case["code"] not in spec
    assert case["code"] in code
    assert case["spec"] not in code
    assert case["gold"]["postcondition"] not in spec
    assert case["gold"]["postcondition"] not in code


def test_plan_has_separate_single_and_eight_independent_calls():
    jobs = plan(build_dataset(1), {
        "split": "dev", "channels": ["spec"], "methods": ["single", "independent", "joint"],
        "seed": 42,
    })
    assert len(jobs) == 30
    assert len({job["id"] for job in jobs}) == 30
    assert sum(job["count"] == 8 for job in jobs) == 3


def test_truncated_batch_keeps_missing_slots():
    response = {
        "id": "test", "choices": [{"finish_reason": "length",
        "message": {"content": json.dumps({"candidates": [{"confidence": 0.4}]})}}]
    }
    slots, info = parse_response({"response_text": json.dumps(response)}, 8)
    assert len(slots) == 8 and slots[1:] == [None] * 7
    assert info["finish_reason"] == "length"
    slots, info = parse_response({"response_text": '{"broken"'}, 8)
    assert slots == [None] * 8 and "parse_error" in info


def test_coverage_and_ranking_metrics():
    statuses = ["non_equivalent", "equivalent", "invalid", "inconclusive"]
    metrics = ordered_metrics(statuses, [0, 1, 2, 3])
    assert metrics["coverage"] == {"1": 0, "2": 1, "4": 1}
    assert metrics["reciprocal_rank"] == 0.5
    assert metrics["checks_until_success_or_exhaustion"] == 2
    assert pass_at_k(4, 1, 2) == 0.5
    assert random_metrics(statuses)["checks_until_success_or_exhaustion"] == 2.5
    assert random_metrics(["invalid"] * 8)["reciprocal_rank"] == 0
    assert confidence({"confidence": True}) == -1


def test_confidence_ranking_uses_same_pool():
    case = next(c for c in build_dataset(1) if c["family"] == "affine")
    good = {**case["gold"], "confidence": 0.9}
    bad = {"domain_constraints": [], "postcondition": "ret == x", "confidence": 0.1}
    pool = evaluate_pool(case, [bad, good] + [None] * 6, "joint")
    assert pool["generation_order"]["top1"] == 0
    assert pool["confidence_ranking"]["top1"] == 1
    assert pool["confidence_order"][0] == 2
    assert pool["generation_order"]["coverage"]["8"] == 1
    assert pool["confidence_ranking"]["coverage"]["8"] == 1


@pytest.mark.parametrize("c", [0, 1, 4, 8])
def test_pass_at_k_endpoints(c):
    assert pass_at_k(8, c, 1) == c / 8
    assert pass_at_k(8, c, 8) == int(c > 0)


def test_pair_search_without_gold_can_match_wrong_contracts():
    case = next(c for c in build_dataset(1) if c["family"] == "affine")
    wrong = {"domain_constraints": [], "postcondition": "ret == x", "confidence": 0.9}
    right = {**case["gold"], "confidence": 0.1}
    # Выбор не знает gold и принимает совпадающую, но неверную пару.
    source_only = {key: value for key, value in case.items() if key != "gold"}
    match = search_pairs(source_only, [right, wrong], [right, wrong])
    assert match["matched"] and match["positions"] == [2, 2]
    assert score(case, wrong)["status"] == "non_equivalent"
