"""Compare the frozen DEV oracle verdicts with an experimental offline checker."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from ctypes import ArgumentError
from pathlib import Path
from statistics import mean
from typing import Any

import yaml
import z3

from dualify.gold_scoring import _gold_formulas
from dualify.phases import p03_smt_checking as native
from dualify.rq1_report import _pass_at_k
from scripts.research.oracle_audit import (
    ARCHIVE,
    FORMULA,
    ROOT,
    TIMEOUT_MS,
    Terms,
    load_dev,
    model_mismatches,
    native_outcome,
    sequence,
    translate,
    unfold_csv_at_length_one,
)

OUTPUT = ROOT / "docs/rq1/research/artifacts/oracle-comparison.json"
STATUS_COLUMNS = ("historical", "direct", "typed", "experimental")
TRANSLATION_ERRORS = (z3.Z3Exception, ArgumentError, ValueError, TypeError, SyntaxError, NameError)
SEMANTIC_DIFFERENCES = {
    "negative_modulus": "SMT div/mod uses a nonnegative Euclidean remainder.",
    "negative_floor_division": "SMT div rounds up for a negative divisor. Python // floors.",
    "integer_true_division": "Z3Py uses integer div for / on two Int terms.",
    "negative_sequence_index": "SMT seq.nth is underspecified outside its nonnegative range.",
    "empty_digit_string": "The translated ASCII digit regex repeats zero or more times.",
    "unicode_digit_string": "The translated digit regex recognizes only ASCII 0 through 9.",
    "none_is_not_empty_sequence": "The DSL lowers None to an empty sequence in this encoding.",
    "unsupported_operation": "The formula parser provides no general sum over a sequence.",
    "modular_power_sort_error": "The native symbolic power result has a sort incompatible with %.",
}


def obligation(expression: z3.BoolRef) -> dict[str, str]:
    solver = z3.Solver()
    solver.set(timeout=TIMEOUT_MS)
    solver.add(expression)
    outcome = solver.check()
    result = {"status": str(outcome), "smt2": solver.to_smt2()}
    if outcome == z3.unknown:
        result["reason_unknown"] = solver.reason_unknown()
    elif outcome == z3.sat:
        result["model"] = solver.model().sexpr()
    return result


def _solve(terms: Terms) -> tuple[str, str, dict[str, dict[str, str]]]:
    gp, gq = terms.gold_pre, terms.gold_post
    cp, cq = terms.candidate_pre, terms.candidate_post
    checks = {"pre_xor": obligation(z3.Xor(gp, cp))}
    if checks["pre_xor"]["status"] == "sat":
        return "non_equivalent", "pre_xor_sat", checks

    checks["post_xor_on_common_domain"] = obligation(z3.And(gp, cp, z3.Xor(gq, cq)))
    if checks["post_xor_on_common_domain"]["status"] == "sat":
        return "non_equivalent", "post_xor_sat", checks
    if any(check["status"] == "unknown" for check in checks.values()):
        return "inconclusive", "solver_unknown", checks
    return "equivalent", "both_xor_unsat", checks


def compare(
    case: native.CaseSpec, gold: FORMULA, candidate: FORMULA, *,
    typed_tuple: bool = True,
) -> dict[str, Any]:
    """Check logical equivalence in the translated SMT semantics."""
    uses_mixed_tuple = typed_tuple and "".join(case.return_type.split()).lower() == (
        "tuple[int,int,str]"
    )
    diagnostic = native._check_post_well_formedness(gold[1], candidate[1])
    try:
        terms = translate(case, gold, candidate, typed_tuple=uses_mixed_tuple)
    except TRANSLATION_ERRORS as error:
        return {
            "status": "unclassified", "reason": "translation_error", "error": str(error),
            "lexical_diagnostic": diagnostic, "checks": {},
        }

    status, reason, checks = _solve(terms)
    return {"status": status, "reason": reason, "lexical_diagnostic": diagnostic, "checks": checks}


def _csv_counterexample(terms: Terms) -> dict[str, Any]:
    input_lines = ["a,b"]
    wrong_return = ["x"]
    lines, ret = terms.scope["lines"], terms.scope["ret"]
    bindings = (
        (lines, sequence(input_lines, lines.sort())),
        (ret, sequence(wrong_return, ret.sort())),
    )
    outside: list[dict[str, Any]] = []

    def reduce(expression: z3.BoolRef) -> z3.BoolRef:
        return unfold_csv_at_length_one(z3.substitute(expression, *bindings), outside)

    checks = {}
    result = {"input": input_lines, "proposed_wrong_return": wrong_return,
              "outside_index_checks": outside, "checks": checks}
    try:
        gp, cp = reduce(terms.gold_pre), reduce(terms.candidate_pre)
        checks["pre_xor"] = obligation(z3.Xor(gp, cp))
        if checks["pre_xor"]["status"] == "sat":
            return {**result, "kind": "pre_xor"}

        gq, cq = reduce(terms.gold_post), reduce(terms.candidate_post)
        checks["post_xor"] = obligation(z3.And(gp, cp, z3.Xor(gq, cq)))
        return {**result, "kind": "post_xor"}
    except (ValueError, z3.Z3Exception) as error:
        return {**result, "error": str(error)}


def _with_csv_counterexample(
    case: native.CaseSpec, gold: FORMULA, candidate: FORMULA, direct: dict[str, Any],
) -> dict[str, Any]:
    if direct["status"] == "unclassified":
        return direct
    witness = _csv_counterexample(translate(case, gold, candidate))
    result = {**direct, "singleton_csv_witness": witness}
    kind = witness.get("kind")
    if kind and witness["checks"][kind]["status"] == "sat":
        if direct["status"] == "equivalent":
            raise RuntimeError("Verified local counterexample contradicts a global proof")
        if direct["status"] == "inconclusive":
            return {**result, "status": "non_equivalent", "reason": f"singleton_csv_{kind}_sat"}
    return result


def _summaries(rows: list[dict[str, Any]]) -> dict[str, Any]:
    totals = {field: dict(Counter(row[field] for row in rows)) for field in STATUS_COLUMNS}
    transitions = {}
    for field in STATUS_COLUMNS[1:]:
        transitions[field] = dict(Counter(
            f"{row['historical']} -> {row[field]}" for row in rows
        ))

    per_task_channel = []
    for task, channel in sorted({(row["task"], row["channel"]) for row in rows}):
        group = [row for row in rows if (row["task"], row["channel"]) == (task, channel)]
        baseline = next(row for row in group if row["arm"] == "baseline")
        treatment = [row for row in group if row["arm"] == "treatment"]
        per_task_channel.append({
            "task": task, "channel": channel,
            "baseline": {field: baseline[field] for field in STATUS_COLUMNS},
            "treatment": {
                field: dict(Counter(row[field] for row in treatment)) for field in STATUS_COLUMNS
            },
        })

    confirmed_pass = {}
    for channel in ("spec", "code"):
        groups = [row["treatment"] for row in per_task_channel if row["channel"] == channel]
        confirmed_pass[channel] = {}
        for field in STATUS_COLUMNS:
            passes = [_pass_at_k(row[field].get("equivalent", 0)) for row in groups]
            confirmed_pass[channel][field] = {
                f"pass@{k}": mean(pool[k] for pool in passes) for k in passes[0]
            }
    return {"totals": totals, "transitions_from_historical": transitions,
            "per_task_channel": per_task_channel, "confirmed_treatment_pass_at_k": confirmed_pass}


def build_report() -> dict[str, Any]:
    records, finals, scores = load_dev()
    rows = []
    comparisons = {}
    comparison_ids = {}
    references = {
        bid: yaml.safe_load((ROOT / record["gold_path"]).read_text())
        for bid, record in records.items()
    }
    for final in finals:
        slot, generated = final["slot_id"], final["extraction"]
        arm = slot.rsplit(":", 2)[1]
        bid = generated["benchmark_id"]
        reference = references[bid]
        task = reference["qualname"]
        case = native.CaseSpec(bid, reference["arg_types"], reference["return_type"])
        gold = _gold_formulas(reference)
        candidate = (generated["domain_constraints"], generated["postcondition"])
        key = bid, tuple(candidate[0]), candidate[1]
        if key not in comparison_ids:
            direct = compare(case, gold, candidate, typed_tuple=False)
            typed = compare(case, gold, candidate) if task == "parse_input" else direct
            experimental = (
                _with_csv_counterexample(case, gold, candidate, direct)
                if task == "csv_first_column" else typed
            )
            comparison_ids[key] = slot
            comparisons[slot] = {
                "case": vars(case), "gold": gold, "candidate": candidate, "direct": direct,
                "typed": typed if task == "parse_input" else None,
                "csv": experimental if task == "csv_first_column" else None,
            }
        representative = comparison_ids[key]
        comparison = comparisons[representative]
        typed = comparison["typed"] or comparison["direct"]
        experimental = comparison["csv"] or typed
        original = scores[slot]
        rows.append({
            "slot_id": slot, "comparison_id": representative, "task": task,
            "channel": final["channel"], "arm": arm, "historical": original["status"],
            "historical_reason": original["reason"], "direct": comparison["direct"]["status"],
            "typed": typed["status"], "experimental": experimental["status"],
            "experimental_reason": experimental["reason"],
        })

    parse_bid, parse_gold = next(
        (bid, reference) for bid, reference in references.items()
        if reference["qualname"] == "parse_input"
    )
    parse_case = native.CaseSpec(parse_bid, parse_gold["arg_types"], parse_gold["return_type"])
    parse_formula = _gold_formulas(parse_gold)
    return {
        "inputs": {
            "archive": str(ARCHIVE.relative_to(ROOT)),
            "archive_sha256": hashlib.sha256(ARCHIVE.read_bytes()).hexdigest(),
            "dev_tasks": len(records), "candidate_slots": len(rows),
            "distinct_task_and_candidate_formula_pairs": len(comparisons),
            "gold": "original frozen DEV YAML files verified against the manifest",
            "z3": z3.get_full_version(), "timeout_per_query_ms": TIMEOUT_MS,
        },
        "methods": {
            "historical": "archived original oracle verdicts",
            "direct": "domain and common-domain postcondition XOR with all conjuncts. "
            "The lexical check is diagnostic.",
            "typed": "direct with fixed mixed tuple projections for parse_input",
            "experimental": "typed plus independently discharged singleton CSV obligations",
            "confirmed_treatment_pass_at_k": "confirmed equivalent slots on the same ten tasks",
        },
        "summary": _summaries(rows),
        "parse_input_gold_self_check": {
            "historical_checker": native_outcome(parse_case, parse_formula, parse_formula),
            "typed_checker": compare(parse_case, parse_formula, parse_formula),
        },
        "python_translation_controls": [
            {**row, "explanation": SEMANTIC_DIFFERENCES[row["name"]]}
            for row in model_mismatches(include_model_values=True)
        ],
        "slots": rows, "comparisons": comparisons,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    report = build_report()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(report["summary"]["totals"], indent=2))


if __name__ == "__main__":
    main()
