"""Compare opt-in DEV references on the 100 frozen final contracts, without generation."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from itertools import product
from math import comb
from pathlib import Path
from typing import Any

import yaml
import z3

from dualify.gold_scoring import _gold_formulas, load_gold_benchmark
from dualify.phases.p03_smt_checking import CaseSpec, check_equivalence

if __package__:
    from scripts.research.oracle_audit import (
        ARCHIVE,
        FORMULA,
        ROOT,
        Terms,
        extraction,
        load_dev,
        query,
        translate,
    )
else:
    from oracle_audit import ARCHIVE, FORMULA, ROOT, Terms, extraction, load_dev, query, translate

RESEARCH = ROOT / "docs/rq1/research"
OVERLAY = RESEARCH / "corrected-gold"
CANONICAL = (
    ROOT / "benchmark/dataset/runs/2026_05_05_08_59_47/clean/canonical_records.jsonl"
)
HELPERS = {
    "zipped_pairs": "crosshair_examples::icontract::correct_code::showcase.py::zip_exact",
    "determine_column": "python_by_contract::correct::aoc2020::day_5_binary_boarding.py::apply",
}


def corpus_records(ids: set[str]) -> dict[str, dict]:
    fields = [f'"benchmark_id": {json.dumps(benchmark_id)}' for benchmark_id in ids]
    with CANONICAL.open() as source:
        relevant = {
            row["benchmark_id"]: row
            for line in source
            if any(field in line for field in fields)
            if (row := json.loads(line))["benchmark_id"] in ids
        }
    assert relevant.keys() == ids
    return relevant


def native_score(case: CaseSpec, reference: FORMULA, candidate: FORMULA) -> dict[str, Any]:
    result = check_equivalence(case, extraction(case, reference), extraction(case, candidate))
    if result.equivalent:
        status = "equivalent"
    elif result.reason in ("solver_unknown", "vacuous_equivalence"):
        status = "inconclusive"
    elif result.counterexample is not None:
        status = "non_equivalent"
    else:
        status = "unclassified"
    return {
        "status": status,
        "reason": result.reason,
        "counterexample": result.counterexample,
        "solver_status": (result.diagnostics or {}).get("solver_status"),
    }


def value(data: Any, sort: z3.SortRef) -> z3.ExprRef:
    if data is None:
        # The solve overlay explicitly encodes None as the empty sequence.
        return z3.Empty(sort)
    if isinstance(data, str):
        return z3.StringVal(data)
    if isinstance(data, int):
        return z3.IntVal(data)
    if sort.kind() == z3.Z3_DATATYPE_SORT:
        constructor = sort.constructor(0)
        return constructor(*(value(item, constructor.domain(i)) for i, item in enumerate(data)))
    units = [z3.Unit(value(item, sort.basis())) for item in data]
    if not units:
        return z3.Empty(sort)
    return units[0] if len(units) == 1 else z3.Concat(*units)


def unroll_ground(expression: z3.BoolRef, limit: int) -> z3.BoolRef:
    """Expand the quantifiers in our concrete probes after proving their bounds."""
    if z3.is_quantifier(expression):
        variables = [z3.FreshInt("index") for _ in range(expression.num_vars())]
        body = z3.substitute_vars(expression.body(), *reversed(variables))
        if expression.is_forall():
            if not z3.is_implies(body):
                raise ValueError("Unrolling requires a guarded universal body")
            guard = body.arg(0)
            combine = z3.And
        else:
            if not expression.is_exists() or not z3.is_and(body):
                raise ValueError("Unrolling requires a conjunctive existential body")
            guard = z3.And(*[
                formula
                for formula in body.children()
                if z3.is_le(formula) or z3.is_lt(formula)
                or z3.is_ge(formula) or z3.is_gt(formula)
            ])
            combine = z3.Or
        outside = z3.Or(*(z3.Or(i < 0, i >= limit) for i in variables))
        if query(z3.And(guard, outside))["status"] != "unsat":
            raise ValueError(f"Unrolling bound {limit} is not implied by {guard}")
        return combine(*(
            unroll_ground(z3.substitute(body, *zip(
                variables, map(z3.IntVal, indices), strict=True,
            )), limit)
            for indices in product(range(limit), repeat=len(variables))
        ))
    if z3.is_and(expression) or z3.is_or(expression):
        operands = []
        for child in expression.children():
            operand = z3.simplify(unroll_ground(child, limit))
            if (z3.is_and(expression) and z3.is_false(operand)
                    or z3.is_or(expression) and z3.is_true(operand)):
                return operand
            operands.append(operand)
        return expression.decl()(*operands)
    if z3.is_implies(expression):
        guard, consequent = expression.children()
        before = z3.simplify(unroll_ground(guard, limit))
        if z3.is_false(before):
            return z3.BoolVal(True)
        return z3.Implies(before, unroll_ground(consequent, limit))
    if z3.is_not(expression):
        return z3.Not(unroll_ground(expression.arg(0), limit))
    return z3.simplify(expression)


def ground(
    terms: Terms, inputs: dict[str, Any], result: Any,
) -> dict[str, str]:
    bindings = [
        (terms.scope[name], value(data, terms.scope[name].sort()))
        for name, data in {**inputs, "ret": result}.items()
    ]
    limit = max(len(data) for data in inputs.values() if not isinstance(data, int))
    answers = {}
    for label, predicate in (("pre", terms.gold_pre), ("post", terms.gold_post)):
        bound = z3.simplify(unroll_ground(z3.substitute(predicate, *bindings), limit))
        truth, falsehood = query(bound)["status"], query(z3.Not(bound))["status"]
        if falsehood == "unsat":
            answers[label] = "true"
        elif truth == "unsat":
            answers[label] = "false"
        else:
            answers[label] = "undecided"
    return answers


def probes(case: CaseSpec, function: Any) -> list[tuple[dict, Any, str, str]]:
    name = case.benchmark_id.rsplit("::", 1)[-1]
    if name == "swap":
        return [
            ({"things": (2, 1)}, (1, 2, 0), "true", "false"),
            ({"things": (2, 1)}, function((2, 1)), "true", "true"),
            ({"things": (2, 1, 3)}, function((2, 1, 3)), "false", "true"),
        ]
    if name == "zipped_pairs":
        return [
            ({"x": values}, function(values), "true", "true")
            for values in ([], [1], [1, 2], [1, 2, 3], [2, 2, -1])
        ] + [({"x": [1, 2]}, [(2, 1)], "true", "false")]
    if name == "determine_column":
        identifiers = ["".join(chars) for chars in product("LR", repeat=3)]
        return [
            ({"identifier": name}, function(name), "true", "true") for name in identifiers
        ] + [({"identifier": "LRR"}, 0, "true", "false")]
    if name == "parse_input":
        return [
            ({"lines": values}, function(values), pre, post)
            for values, pre, post in [
                (["..", "##"], "true", "true"),
                (["..", "#"], "false", "false"),
                (["", ""], "true", "true"),
            ]
        ]
    assert name == "solve"
    return [
        ({"puzzle_input": values, "preamble_length": 2}, function(values, 2), "true", "true")
        for values in ([5, 5, 10], [3, 7, 10], [3, 7, 10, 20], [-1, 2, 1])
    ] + [
        ({"puzzle_input": [5, 5, 10], "preamble_length": 2}, None, "true", "false"),
        ({"puzzle_input": [3, 7, 11], "preamble_length": 2}, (2, 11, 0), "true", "false"),
    ]


def assess_reference(
    case: CaseSpec, original: FORMULA, corrected: FORMULA, source: str, helper: str,
) -> dict[str, Any]:
    name = case.benchmark_id.rsplit("::", 1)[-1]
    use_typed_tuple = name == "parse_input"
    original_terms = translate(case, original, original, typed_tuple=use_typed_tuple)
    corrected_terms = translate(case, corrected, corrected, typed_tuple=use_typed_tuple)
    namespace: dict[str, Any] = {}
    contents = f"from __future__ import annotations\n{helper}\n{source}"
    exec(compile(contents, f"<{case.benchmark_id}>", "exec", dont_inherit=True), namespace)
    observations = []
    for inputs, result, expected_pre, expected_post in probes(case, namespace[name]):
        old = ground(original_terms, inputs, result)
        new = ground(corrected_terms, inputs, result)
        assert new == {"pre": expected_pre, "post": expected_post}, (name, inputs, result, new)
        observations.append({"inputs": inputs, "output": result, "original": old, "corrected": new})
    assert any(row["original"] != row["corrected"] for row in observations), name
    details = {
        "native_original_self": native_score(case, original, original),
        "native_corrected_self": native_score(case, corrected, corrected),
        "native_between_references": native_score(case, original, corrected),
        "ground_translation": "typed_tuple" if use_typed_tuple else "native",
        "ground_observations": observations,
    }
    if use_typed_tuple:
        terms = translate(case, corrected, corrected, typed_tuple=True)
        details["typed_self_xor"] = {
            "pre": query(z3.Xor(terms.gold_pre, terms.candidate_pre)),
            "post_on_pre": query(z3.And(
                terms.gold_pre, z3.Xor(terms.gold_post, terms.candidate_post),
            )),
        }
        assert all(item["status"] == "unsat" for item in details["typed_self_xor"].values())
    return details


def typed_parse_input_controls(
    case: CaseSpec, original: FORMULA, corrected: FORMULA, candidate: FORMULA,
) -> dict[str, Any]:
    outcomes = {}
    for label, gold in (("original", original), ("overlay", corrected)):
        terms = translate(case, gold, candidate, typed_tuple=True)
        # No empty input returns normally. Both references reject it.
        lines = terms.scope["lines"]
        witness = z3.simplify(z3.substitute(
            z3.And(z3.Not(terms.gold_pre), terms.candidate_pre),
            (lines, z3.Empty(lines.sort())),
        ))
        outcomes[label] = query(witness)
        assert outcomes[label]["status"] == "sat"
    return {"input": [], "witness": "candidate_accepts_gold_rejected_input", **outcomes}


def scoped_swap_control(case: CaseSpec, gold: FORMULA, candidate: FORMULA) -> dict[str, Any]:
    terms = translate(case, gold, candidate)
    input_shape = z3.Length(terms.scope["things"]) == 2
    output_shape = z3.Length(terms.scope["ret"]) == 2
    pre_difference = query(z3.And(input_shape, z3.Xor(terms.gold_pre, terms.candidate_pre)))
    post_difference = query(z3.And(
        input_shape, output_shape, terms.gold_pre, terms.candidate_pre,
        z3.Xor(terms.gold_post, terms.candidate_post),
    ))
    assert pre_difference["status"] == post_difference["status"] == "unsat"
    return {"pre_xor_with_type_shape": pre_difference, "post_xor_with_type_shape": post_difference}


def zipped_pairs_control(case: CaseSpec, gold: FORMULA, candidate: FORMULA) -> dict[str, Any]:
    terms = translate(case, gold, candidate)
    proposed = Terms(
        terms.scope, terms.candidate_pre, terms.candidate_post, terms.gold_pre, terms.gold_post,
    )
    for source, output in (([1, 2], [(2, 1)]), ([1], [])):
        original = ground(terms, {"x": source}, output)
        generated = ground(proposed, {"x": source}, output)
        if (original["pre"] == generated["pre"] == "true"
                and {original["post"], generated["post"]} == {"true", "false"}):
            return {"input": source, "output": output, "overlay": original, "candidate": generated}
    raise AssertionError("No ground witness reproduced for the archived zipped_pairs formula")


def confirmed_coverage(rows: list[dict], records: dict) -> dict[str, Any]:
    coverage = {}
    for channel in ("spec", "code"):
        coverage[channel] = {}
        for reference in ("original_native", "overlay_native"):
            successful = Counter(
                row["slot_id"].rsplit(":", 3)[0] for row in rows
                if row["arm"] == "treatment" and row["channel"] == channel
                and row[reference]["status"] == "equivalent"
            )
            coverage[channel][reference] = {
                "task_count": len(records),
                "tasks_with_confirmed_success": len(successful),
                "confirmed_pass_at_k": {
                    str(k): sum(1 - comb(4 - successful[bid], k) / comb(4, k) for bid in records)
                    / len(records)
                    for k in (1, 2, 4)
                },
            }
    return coverage


def compare(records: dict, finals: list, historical: dict) -> dict[str, Any]:
    overlays = load_gold_benchmark(OVERLAY, require_unique_ids=True)
    assert overlays and overlays.keys() <= records.keys()
    freeze = json.loads(ARCHIVE.with_name("dev-2026-11-22-vpn-freeze.json").read_text())
    archive_hash = hashlib.sha256(ARCHIVE.read_bytes()).hexdigest()
    assert archive_hash == freeze["archive_sha256"]
    source_records = corpus_records(set(records) | set(HELPERS.values()))
    comparisons = {}
    for bid, gold in overlays.items():
        task = records[bid]
        path = ROOT / task["gold_path"]
        overlay = yaml.safe_load((OVERLAY / path.name).read_text())
        assert overlay["original_gold_sha256"] == task["gold_sha256"]
        frozen = yaml.safe_load(path.read_text())
        case = CaseSpec(bid, gold.arg_types, gold.return_type)
        assert case.arg_types == frozen["arg_types"] and case.return_type == frozen["return_type"]
        original, corrected = _gold_formulas(frozen), (gold.domain_constraints, gold.postcondition)
        helper_id = HELPERS.get(gold.qualname)
        source = (ROOT / task["input_path"]).read_text()
        helper = source_records[helper_id]["function_source"] if helper_id else ""
        evidence = assess_reference(case, original, corrected, source, helper)
        expected_self = "unclassified" if gold.qualname == "parse_input" else "equivalent"
        assert evidence["native_corrected_self"]["status"] == expected_self, (bid, evidence)
        comparisons[bid] = case, original, corrected, {
            "kind": overlay["provenance"],
            "overlay_path": str((OVERLAY / path.name).relative_to(ROOT)),
            "overlay_sha256": hashlib.sha256((OVERLAY / path.name).read_bytes()).hexdigest(),
            "frozen_gold_path": task["gold_path"],
            "frozen_gold_sha256": task["gold_sha256"],
            "helper_id": helper_id,
            **evidence,
        }

    rows = []
    scores: dict[tuple, tuple[dict, dict, dict | None]] = {}
    for final in finals:
        slot = final["slot_id"]
        archived = historical[slot]
        generated = final["extraction"]
        bid = generated["benchmark_id"]
        control = None
        if bid not in comparisons:
            original = corrected = {"status": archived["status"], "reason": archived["reason"]}
        else:
            case, original_gold, corrected_gold, _ = comparisons[bid]
            candidate = (generated["domain_constraints"], generated["postcondition"])
            key = bid, tuple(candidate[0]), candidate[1]
            if key not in scores:
                if bid.endswith("::parse_input"):
                    control = typed_parse_input_controls(
                        case, original_gold, corrected_gold, candidate,
                    )
                elif bid.endswith("::swap"):
                    control = scoped_swap_control(case, corrected_gold, candidate)
                elif bid.endswith("::zipped_pairs"):
                    control = zipped_pairs_control(case, corrected_gold, candidate)
                scores[key] = (
                    native_score(case, original_gold, candidate),
                    native_score(case, corrected_gold, candidate),
                    control,
                )
            original, corrected, control = scores[key]
            assert original["status"] == archived["status"], (slot, original, archived)
        rows.append({
            "slot_id": slot,
            "edited": bid in comparisons,
            "channel": final["channel"],
            "arm": slot.rsplit(":", 2)[1],
            "final": {
                "pre": generated["domain_constraints"], "post": generated["postcondition"],
            },
            "archived_status": archived["status"],
            "original_native": original,
            "overlay_native": corrected,
            "transcription_only_native": corrected if bid.endswith("::parse_input") else original,
            **({"independent_control": control} if control is not None else {}),
        })

    return {
        "inputs": {
            "tasks": len(records), "archived_finals": len(finals),
            "archive_path": str(ARCHIVE.relative_to(ROOT)),
            "archive_sha256": archive_hash,
            "canonical_id_to_author_contracts": {
                bid: source_records[bid]["raw_contract_blocks"] for bid in records
            },
            "z3_version": z3.get_full_version(), "native_timeout_ms": 5000,
        },
        "references": {bid: item[3] for bid, item in comparisons.items()},
        "summary": {
            key: {
                label: dict(Counter(row[label]["status"] for row in subset))
                for label in ("original_native", "transcription_only_native", "overlay_native")
            }
            for key, subset in (
                ("all", rows), ("edited", [row for row in rows if row["edited"]]),
                ("spec_treatment", [
                    row for row in rows if row["channel"] == "spec" and row["arm"] == "treatment"
                ]),
                ("code_treatment", [
                    row for row in rows if row["channel"] == "code" and row["arm"] == "treatment"
                ]),
            )
        },
        "confirmed_coverage": confirmed_coverage(rows, records),
        "rows": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, default=RESEARCH / "artifacts/corrected-gold-audit.json",
    )
    args = parser.parse_args()
    report = compare(*load_dev())
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
