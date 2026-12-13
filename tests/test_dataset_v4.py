"""Регрессии validation layer Dataset v4 и проверка offline inference."""

import json
from pathlib import Path

import pytest
import z3

from dualify.phases import p03_smt_checking as p03
from dualify.types import SmtResult
from experiments.synthetic import contracts as scoring
from experiments.synthetic.audit import audit_dataset
from experiments.synthetic.contracts import score
from experiments.synthetic.evaluate import evaluate
from experiments.synthetic.generate import dataset_hash, plan, request_body, save_json
from experiments.synthetic.v4 import validate_contract


def case(args=None, result="int", mode="exact", name="v4_fixture"):
    return {
        "dataset_version": 4,
        "id": name,
        "arg_types": {"x": "int"} if args is None else args,
        "return_type": result,
        "contract_kind": mode,
    }


def contract(post, *pre):
    return {"domain_constraints": list(pre), "postcondition": post}


def test_nonempty_id_preserves_length():
    task = case({"xs": "List[int]"})
    gold = contract("ret == Length(xs)")
    assert p03._canonicalize_expression(gold["postcondition"], "") != gold["postcondition"]
    assert validate_contract(task, gold)["status"] == "valid"
    assert validate_contract({**task, "id": ""}, gold)["reason"] == "invalid_case"
    assert validate_contract({**task, "id": "Length"}, gold)["reason"] == "normalization_changed"


def test_rewrites_are_rejected_before_solving():
    task = case({"xs": "List[int]", "i": "int"})
    pre = ["0 <= i", "i < Length(xs)"]
    assert validate_contract(task, contract("ret == xs[i]", *pre))["status"] == "valid"
    rejected = validate_contract(task, contract("xs[i] == ret", *pre))
    assert rejected["reason"] == "normalization_changed"
    assert "ret[0]" in rejected["details"]
    removed = validate_contract(case(), contract("ret == x", "x >= 0", "x < 0"))
    assert removed["reason"] == "normalization_changed"
    dropped = validate_contract(task, contract("And(ret == 0, All_Distinct([x for x in xs]))"))
    assert dropped["status"] == "invalid"
    literal = validate_contract(case({}, "str"), contract("ret == String('a.b')"))
    assert literal["reason"] == "normalization_changed"


@pytest.mark.parametrize(
    ("post", "pre", "reason"),
    [
        ("ret == x", ["x >= 1", "x <= 0"], "unsatisfiable_pre"),
        ("And(ret > x, ret < x)", [], "unsatisfiable_post"),
        ("ret == ret", [], "tautological_post"),
        ("And(x > 0, ret == 0)", [], "partial_post"),
        ("ret >= x", [], "non_unique_post"),
        ("ret + x", [], "invalid_formula"),
        ("ret == x + True", [], "invalid_formula"),
        ("ret == x + y", [], "invalid_formula"),
    ],
)
def test_invalid_contracts(post, pre, reason):
    verdict = validate_contract(case(), contract(post, *pre))
    assert verdict["status"] == "invalid"
    assert verdict["reason"] == reason
    if reason in {"partial_post", "non_unique_post"}:
        assert verdict["checks"][-1]["model"]


def test_binding_and_limited_quantifiers():
    task = case({"xs": "List[int]"}, "bool")
    quant = "Exists([i], And(0 <= i, i < Length(xs), xs[i] == 8))"
    assert validate_contract(task, contract(f"ret == {quant}"))["status"] == "valid"
    for post in [
        f"And(ret == {quant}, i == 0)",
        "ret == Exists([xs], And(0 <= xs, xs < 5, xs != 3))",
        "ret == ForAll([i], i >= 0)",
        "ret == Exists([i], And(0 <= i, i < Length(xs), xs[i + 1] == 8))",
    ]:
        assert validate_contract(task, contract(post))["status"] == "invalid"


def test_partial_operations_need_proven_guards():
    task = case({"x": "int", "d": "int"})
    assert validate_contract(task, contract("ret == x % d", "d > 0"))["status"] == "valid"
    assert validate_contract(task, contract("ret == x // d", "d > 0"))["status"] == "valid"
    assert validate_contract(task, contract("ret == x / d", "d > 0"))["reason"] == "invalid_formula"
    assert validate_contract(task, contract("ret == (1 + 1) // 3"))["reason"] == "invalid_formula"
    assert validate_contract(task, contract("ret == IntVal(2) // 3"))["status"] == "valid"
    assert (
        validate_contract(task, contract("ret == x % d", "d >= 0"))["reason"] == "unsafe_operation"
    )
    indexed = validate_contract(case({"xs": "List[int]"}), contract("ret == xs[0]"))
    assert indexed["reason"] == "unsafe_operation"
    assert "xs" in indexed["checks"][-1]["model"]
    assert validate_contract(task, contract("ret == If(d > 0, x % d, 0)"))["status"] == "valid"


def test_property_does_not_require_unique_result():
    gold = contract("And(ret >= x, ret <= x + 1)")
    task = {**case(mode="property"), "gold": gold}
    assert validate_contract(task, gold)["status"] == "valid"
    assert score(task, gold)["status"] == "equivalent"
    assert score(task, contract("ret == x"))["status"] == "non_equivalent"
    assert validate_contract(case(), gold)["reason"] == "non_unique_post"


def test_baseline_vacuous_equivalence_is_not_accepted():
    gold = contract("ret == 0", "x >= 1", "x <= 0")
    task = {**case(), "gold": gold}
    assert score({**task, "dataset_version": 3}, gold)["status"] == "equivalent"
    verdict = score(task, gold)
    assert verdict["status"] == "invalid"
    assert verdict["reason"] == "unsatisfiable_pre"


@pytest.mark.parametrize("reason", ["timeout", "incomplete quantifiers"])
def test_unknown_is_inconclusive_with_original_reason(monkeypatch, reason):
    class Unknown:
        def add(self, *terms):
            pass

        def set(self, *args):
            pass

        def check(self):
            return z3.unknown

        def reason_unknown(self):
            return reason

    monkeypatch.setattr(z3, "Solver", Unknown)
    result = validate_contract(case(), contract("ret == x"))
    assert result["status"] == "inconclusive"
    assert result["reason"] == "solver_unknown"
    assert result["checks"] == [{"query": "pre_sat", "status": "unknown", "reason_unknown": reason}]


def test_native_timeout_after_admission_is_inconclusive(monkeypatch):
    class Timeout:
        def set(self, *args):
            pass

        def check(self):
            return z3.unknown

        def reason_unknown(self):
            return "timeout"

    def undecided(signature, expected, actual):
        assert p03._check_with_status(Timeout()) == z3.unknown
        return SmtResult(
            signature.benchmark_id,
            False,
            "solver_unknown",
            None,
            diagnostics={"solver_status": {"post_mismatch_check": "unknown"}},
        )

    monkeypatch.setattr(scoring, "check_equivalence", undecided)
    gold = contract("ret == x")
    result = score({**case(), "gold": gold}, gold)
    assert result["status"] == "inconclusive"
    assert result["solver_unknown_reasons"] == [
        {"query": "post_mismatch_check", "reason_unknown": "timeout"}
    ]


DEMOS = Path(__file__).resolve().parents[1] / "experiments/synthetic/examples/dataset-v4.json"


def demo_cases():
    return json.loads(DEMOS.read_text())


@pytest.mark.parametrize(
    ("name", "equivalent", "different", "inputs", "expected"),
    [
        (
            "v4_adjust_counter",
            "ret == If(locked, 0 - Abs(offset), max(0, 2 + offset))",
            "ret == If(locked, -Abs(offset) + 1, max(0, offset + 2))",
            [(-3, False), (2, True), (2, False)],
            [0, -2, 4],
        ),
        (
            "v4_exposure_duration",
            "ret == energy / rate + RealVal('0')",
            "ret == energy / rate + RealVal('1')",
            [(0.0, 0.5), (1.0, 2.0), (3.0, 4.0)],
            [0.0, 0.5, 0.75],
        ),
        (
            "v4_advance_queue",
            "ret == Concat(Extract(queue, 1, Length(queue) - 1), Unit(1 + queue[0]))",
            "ret == Concat(Extract(queue, 1, Length(queue) - 1), Unit(queue[0]))",
            [([4],), ([4, 8, 1],)],
            [[5], [8, 1, 5]],
        ),
        (
            "v4_pack_credits",
            "ret == Concat(Unit(credits // pack + 1 - 1), Unit(credits % pack))",
            "ret == Concat(Unit(credits // pack + 1), Unit(credits % pack))",
            [(0, 4), (8, 4), (11, 4)],
            [(0, 0), (2, 0), (2, 3)],
        ),
        (
            "v4_reframe_message",
            "ret == Concat(Extract(message, 1, Length(message) - 1), "
            "If(And(Contains(message, '!'), message[0] == Char('Z')), String('?'), String('-')))",
            "ret == Concat(Extract(message, 1, Length(message) - 1), String('-'))",
            [("Z!",), ("Za",), ("X!",), ("Z",)],
            ["!?", "a-", "!-", "-"],
        ),
        (
            "v4_screen_label_pair",
            "ret == And(labels[0] != blocked, labels[1] != blocked)",
            "ret == (labels[0] != blocked)",
            [((2, 3), 9), ((2, 9), 9), ((9, 2), 9)],
            [True, False, False],
        ),
        (
            "v4_find_alarm_code",
            "ret == Contains(recent, Unit(IntVal(9)))",
            "ret == Contains(recent, Unit(IntVal(8)))",
            [([],), ([8],), ([3, 9],)],
            [False, False, True],
        ),
        (
            "v4_select_relay",
            "Or(ret == backup, ret == primary)",
            "ret == primary",
            [(1, 2), (-1, 2)],
            [1, 2],
        ),
        (
            "v4_toggle_latch",
            "ret == Not(armed == flags[0])",
            "ret == (armed == flags[0])",
            [([False], False), ([True], False), ([True], True)],
            [False, True, False],
        ),
        (
            "v4_offset_pair",
            "ret == Concat(Unit(RealVal('0.5') + readings[0]), "
            "Unit(readings[1] + RealVal('-0.5')))",
            "ret == Concat(Unit(readings[0] - RealVal('0.5')), Unit(readings[1] - RealVal('0.5')))",
            [([0.0, 0.0],), ([-1.0, 2.0, 4.0],)],
            [(0.5, -0.5), (-0.5, 1.5)],
        ),
    ],
)
def test_demo_gold_controls_and_python_examples(name, equivalent, different, inputs, expected):
    task = next(item for item in demo_cases() if item["id"] == name)
    gold = task["gold"]
    for formula, status in (
        (gold["postcondition"], "equivalent"),
        (equivalent, "equivalent"),
        (different, "non_equivalent"),
    ):
        result = score(task, {**gold, "postcondition": formula})
        assert result["status"] == status, result
        if status == "non_equivalent":
            witness = result["diagnostics"]["debug"]["witness_model"]["post_mismatch_check"]
            assert witness is not None
    # Исполняется только фиксированный демонстрационный fixture из репозитория.
    scope = {"List": list, "Tuple": tuple}
    exec(task["code"], scope)
    for args, returned in zip(inputs, expected, strict=True):
        actual = scope[name](*args)
        assert actual == returned
        values = {**dict(zip(task["arg_types"], args, strict=True)), "ret": actual}
        types = {**task["arg_types"], "ret": task["return_type"]}
        ground = {
            key: ground_value(value, p03._sort_for_type(types[key]))
            for key, value in values.items()
        }
        for formula in [*gold["domain_constraints"], gold["postcondition"]]:
            predicate = p03._safe_eval(formula, ground, name)
            solver = z3.Solver()
            solver.add(z3.Not(predicate))
            assert p03._check_with_status(solver) == z3.unsat


def ground_value(value, sort):
    if sort == z3.IntSort():
        return z3.IntVal(value)
    if sort == z3.RealSort():
        return z3.RealVal(str(value))
    if sort == z3.BoolSort():
        return z3.BoolVal(value)
    if sort == z3.StringSort():
        return z3.StringVal(value)
    units = [z3.Unit(ground_value(item, sort.basis())) for item in value]
    return z3.Concat(z3.Empty(sort), *units) if units else z3.Empty(sort)


def test_v4_offline_replay_with_validated_and_rejected_candidates(tmp_path):
    task = next(row for row in demo_cases() if row["contract_kind"] == "property")
    dataset = tmp_path / "demo.json"
    save_json(dataset, [task])
    run = tmp_path / "run"
    requests = run / "requests"
    requests.mkdir(parents=True)
    config = {
        "split": "dev",
        "channels": ["spec"],
        "methods": ["joint"],
        "seed": 42,
        "model": "offline-fixture",
        "temperature": 0.6,
        "single_tokens": 256,
        "joint_tokens": 1000,
        "reasoning_effort": None,
        "dataset_sha256": dataset_hash(dataset),
    }
    save_json(run / "manifest.json", config)
    (job,) = plan([task], config)
    assert "property" in job["prompt"]
    assert task["gold"]["postcondition"] not in job["prompt"]
    assert task["code"] not in job["prompt"]
    candidates = [contract("ret == ret"), task["gold"]]
    response = {
        "id": "offline-request",
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"content": json.dumps({"candidates": candidates})},
            }
        ],
    }
    save_json(
        requests / f"{job['id']}.json",
        {
            "job_id": job["id"],
            "request": request_body(job, config),
            "http_status": 200,
            "response_text": json.dumps(response),
            "seconds": 0.1,
        },
    )
    report = evaluate(dataset, run)
    assert report["complete"]
    pool = report["pools"][0]
    assert pool["status_counts"] == {"invalid": 1, "equivalent": 1, "missing": 6}
    assert pool["verdicts"][0]["validation"]["second"]["reason"] == "tautological_post"


def test_v4_dataset_rejects_duplicate_ids_and_split_leakage():
    rows = demo_cases()
    assert audit_dataset(rows)["passed"]
    first = rows[0]
    with pytest.raises(ValueError, match="duplicate case ID"):
        audit_dataset([first, first])
    with pytest.raises(ValueError, match="family spans multiple splits"):
        audit_dataset([first, {**first, "id": "other_case", "split": "eval"}])


def test_tuple_shape_is_required_and_alone_is_tautological():
    result_type = "Tuple[int, int]"
    task = case(result=result_type, mode="property")
    shape = validate_contract(task, contract("Length(ret) == 2"))
    assert shape["reason"] == "tautological_post"
    assert validate_contract(task, contract("Length(ret) > 0"))["reason"] == "invalid_tuple_shape"
    mismatched = validate_contract(case({"pair": "Tuple[int, str]"}), contract("ret == 0"))
    assert mismatched["reason"] == "invalid_case"


def test_v4_single_matches_pilot_prompts():
    from experiments.synthetic.generate import prompt

    pilot = Path(__file__).parents[1] / "experiments/synthetic/pilot"
    tasks = json.loads((pilot / "dataset_v4_pilot.json").read_text())
    lines = (pilot / "train_reasoning.jsonl").read_text().splitlines()
    sources = ((task, channel) for task in tasks for channel in ("spec", "code"))
    for (task, channel), line in zip(sources, lines, strict=True):
        message = prompt(task, channel, 1)
        assert message == json.loads(line)["prompt"][0]["content"]
        assert "confidence" not in message and "reasoning" in message
