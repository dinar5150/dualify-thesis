"""Score saved DEV candidates in the E0–E6 matrix without calling a model."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
from collections import Counter
from collections.abc import Iterable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from statistics import mean
from typing import Any

import yaml
import z3

from dualify.formula_parser import extract_quantifier_binders, validate_formula
from dualify.gold_scoring import _gold_formulas
from dualify.phases import p03_smt_checking as native
from dualify.phases.p01_spec_to_logic import _ALLOWED_CALLS
from dualify.rq1_report import CHANNELS, K_VALUES, POOL_SIZE, _pass_at_k
from scripts.research.autonomous_data import COMPANION
from scripts.research.autonomous_live import string_literals
from scripts.research.corrected_gold_audit import native_score, unroll_ground, value
from scripts.research.oracle_audit import (
    ARCHIVE,
    FORMULA,
    ROOT,
    TIMEOUT_MS,
    Terms,
    any_counterexample,
    load_dev,
    query,
    translate,
)
from scripts.research.oracle_comparison import (
    TRANSLATION_ERRORS,
    _csv_counterexample,
    obligation,
)

ARMS = {
    "E0": ("archived", "original", "original"),
    "E1": ("compact", "original", "original"),
    "E2": ("archived", "original", "improved"),
    "E3": ("native", "corrected", "original"),
    "E4": ("native", "corrected", "improved"),
    "E5": ("compact", "original", "improved"),
    "E6": ("compact", "corrected", "improved"),
}
ALLOWED_CALLS = _ALLOWED_CALLS | {"Char", "String", "IndexOf"}
FIXED_ARITIES = {
    "Abs": {1}, "Char": {1}, "Contains": {2}, "Extract": {3}, "If": {3},
    "Implies": {2}, "IndexOf": {2, 3}, "Length": {1}, "Not": {1},
    "PrefixOf": {2}, "String": {1}, "SuffixOf": {2}, "Unit": {1},
}
SlotKey = tuple[int, str, str, str, str, int]
GROUND_TIMEOUT_MS = 300


@dataclass(frozen=True)
class Reference:
    case: native.CaseSpec
    original: FORMULA
    corrected: FORMULA
    changes: dict[str, bool]
    provenance: dict[str, Any]
    controls: list[dict[str, Any]]


def _check_scopes(node: ast.AST, visible: set[str]) -> None:
    if isinstance(node, ast.Name) and node.id not in visible:
        raise ValueError(f"Identifier outside scope: {node.id}")
    if isinstance(node, ast.Call):
        name = node.func.id  # validate_formula already requires an ast.Name call target.
        if name not in ALLOWED_CALLS:
            raise ValueError(f"Unsupported DSL call: {name}")
        if name in FIXED_ARITIES and len(node.args) not in FIXED_ARITIES[name]:
            raise ValueError(f"Incorrect number of arguments for {name}")
        if name in {"ForAll", "Exists"}:
            if len(node.args) != 2:
                raise ValueError(f"{name} requires binders and a Boolean body")
            binder, body = node.args
            names = binder.elts if isinstance(binder, (ast.List, ast.Tuple)) else [binder]
            if not names or any(not isinstance(symbol, ast.Name) for symbol in names):
                raise ValueError("Expected named quantifier binders")
            _check_scopes(body, visible | {symbol.id for symbol in names})
            return
        for argument in node.args:
            _check_scopes(argument, visible)
        return
    for child in ast.iter_child_nodes(node):
        _check_scopes(child, visible)


def _check_formula(
    case: native.CaseSpec, formula: FORMULA, *, legacy: bool = False,
) -> bool:
    """Constrain model text to the expression language before delegated evaluation."""
    post_mentions_ret = False
    for index, expression in enumerate([*formula[0], formula[1]]):
        is_post = index == len(formula[0])
        canonical = native._canonicalize_expression(expression, case.benchmark_id).strip()
        if not legacy and string_literals(expression) != string_literals(canonical):
            raise ValueError("Native canonicalization changes a string literal")
        binders = extract_quantifier_binders(canonical)
        parsed = ast.parse(canonical, mode="eval")
        if legacy:
            # Preserve the historical scorer's scope rules within the safe expression vocabulary.
            names = {node.id for node in ast.walk(parsed) if isinstance(node, ast.Name)}
        else:
            if binders & (set(case.arg_types) | {"ret"} | ALLOWED_CALLS):
                raise ValueError("Quantifier binder shadows a signature symbol or DSL operation")
            names = set(case.arg_types) | ({"ret"} if is_post else set())
        errors = validate_formula(canonical, names | binders)
        if errors:
            raise ValueError(errors[0])
        if legacy:
            if any(node.func.id not in ALLOWED_CALLS for node in ast.walk(parsed)
                   if isinstance(node, ast.Call)):
                raise ValueError("Unsupported DSL call")
        else:
            _check_scopes(parsed, names)
        if is_post:
            post_mentions_ret = any(
                isinstance(node, ast.Name) and node.id == "ret" for node in ast.walk(parsed)
            )
    return post_mentions_ret


def _typed_tuple(case: native.CaseSpec) -> bool:
    return "".join(case.return_type.split()).lower() == "tuple[int,int,str]"


def _shape(symbol: z3.ExprRef, type_name: str) -> z3.BoolRef:
    type_name = "".join(type_name.split()).lower()
    if type_name == "tuple[int,int]":
        return z3.Length(symbol) == 2
    if type_name == "optional[tuple[int,int]]":
        # The existing DSL represents None by the empty sequence.
        return z3.Or(z3.Length(symbol) == 0, z3.Length(symbol) == 2)
    if type_name == "list[tuple[t,t]]":
        k = z3.FreshInt("type_index")
        return z3.ForAll([k], z3.Implies(
            z3.And(k >= 0, k < z3.Length(symbol)), z3.Length(symbol[k]) == 2,
        ))
    return z3.BoolVal(True)


def _exists_output(ret: z3.ExprRef, post: z3.BoolRef, type_name: str) -> z3.BoolRef:
    kind = "".join(type_name.split()).lower()
    if kind in {"tuple[int,int]", "optional[tuple[int,int]]"}:
        # Exactly two unit sequences can represent every value of the fixed tuple sort.
        fields = [z3.FreshInt("field"), z3.FreshInt("field")]
        pair = z3.Concat(*(z3.Unit(field) for field in fields))
        pair_exists = z3.Exists(fields, z3.substitute(post, (ret, pair)))
        if kind.startswith("optional"):
            return z3.Or(pair_exists, z3.substitute(post, (ret, z3.Empty(ret.sort()))))
        return pair_exists
    return z3.Exists([ret], z3.And(_shape(ret, type_name), post))


def _checks(case: native.CaseSpec, terms: Terms, mentions_ret: bool) -> dict[str, Any]:
    gp, gq, cp, cq = terms.gold_pre, terms.gold_post, terms.candidate_pre, terms.candidate_post
    ret = terms.scope["ret"]
    input_shape = z3.And(*(
        _shape(terms.scope[name], type_name) for name, type_name in case.arg_types.items()
    ))
    output_shape = _shape(ret, case.return_type)
    common = z3.And(input_shape, gp, cp, output_shape)
    checks: dict[str, dict[str, str]] = {}

    def check(name: str, expression: z3.BoolRef) -> str:
        simplified = z3.simplify(expression)
        checks[name] = obligation(simplified)
        return checks[name]["status"]

    dropped_input = check("gold_input_rejected", z3.And(input_shape, gp, z3.Not(cp)))
    extra_input = check("additional_candidate_input", z3.And(input_shape, cp, z3.Not(gp)))
    dropped_output = check("gold_output_rejected", z3.And(common, gq, z3.Not(cq)))
    extra_output = check("additional_candidate_output", z3.And(common, cq, z3.Not(gq)))
    domain = any_counterexample(dropped_input, extra_input)
    formal = any_counterexample(dropped_input, extra_input, dropped_output, extra_output)
    soundness, completeness = any_counterexample(extra_output), any_counterexample(dropped_output)

    if domain != "proved":
        relation = "different_domain" if domain == "refuted" else "undecided_domain"
    else:
        relation = {
            ("proved", "proved"): "equivalent",
            ("proved", "refuted"): "stronger_post",
            ("refuted", "proved"): "weaker_post",
            ("refuted", "refuted"): "different_post",
        }.get((soundness, completeness), "undecided_post")

    domain_status = check("candidate_domain", z3.And(input_shape, cp))
    ret_alt = z3.FreshConst(ret.sort(), "alternate_return")
    informative = "unsat"
    if mentions_ret and domain_status != "unsat":
        # Both returns use the same input. Pure input restrictions are not informative.
        informative = check("candidate_output_restriction", z3.And(
            input_shape, cp, output_shape, cq,
            z3.substitute(z3.And(output_shape, z3.Not(cq)), (ret, ret_alt)),
        ))

    infeasible = "unknown"
    if domain_status != "unsat" and (informative == "unsat" or formal == "proved"):
        infeasible = check("candidate_infeasible_input", z3.And(
            input_shape, cp, z3.Not(_exists_output(ret, cq, case.return_type)),
        ))
    vacuity = None
    if domain_status == "unsat":
        vacuity = "empty_domain"
    elif not mentions_ret:
        vacuity = "missing_return"
    elif infeasible == "sat":
        vacuity = "infeasible_output"
    elif informative == "unsat":
        vacuity = "uninformative_post" if infeasible == "unsat" else "no_informative_output"

    if formal == "refuted":
        status, reason = "non_equivalent", relation
    elif vacuity:
        status, reason = "vacuous", vacuity
    elif formal == "undecided":
        status, reason = "inconclusive", "solver_unknown"
    elif (domain_status, informative) == ("sat", "sat"):
        status, reason = "equivalent", "informative_gold_equivalence_proved"
    else:
        status, reason = "inconclusive", "nonvacuity_undecided"
    return {
        "status": status, "reason": reason, "formal_equivalence": formal, "relation": relation,
        "domain_equivalence": domain, "post_soundness": soundness,
        "post_completeness": completeness, "candidate_vacuity": vacuity,
        "output_totality": any_counterexample(infeasible) if
        "candidate_infeasible_input" in checks else "not_checked",
        "mentions_return": mentions_ret, "checks": checks,
    }


def _ground_value(data: Any, sort: z3.SortRef) -> z3.ExprRef:
    if sort.kind() == z3.Z3_REAL_SORT:
        return z3.RealVal(str(data))
    if sort.kind() == z3.Z3_BOOL_SORT:
        return z3.BoolVal(data)
    if sort.kind() == z3.Z3_DATATYPE_SORT and isinstance(data, (list, tuple)):
        constructor = sort.constructor(0)
        if len(data) != constructor.arity():
            raise ValueError("Ground tuple has the wrong arity")
        return constructor(*(_ground_value(item, constructor.domain(i))
                             for i, item in enumerate(data)))
    if sort.kind() == z3.Z3_SEQ_SORT and isinstance(data, (list, tuple)) and data:
        units = [z3.Unit(_ground_value(item, sort.basis())) for item in data]
        return units[0] if len(units) == 1 else z3.Concat(*units)
    return value(data, sort)


def _truth(formula: z3.BoolRef, limit: int) -> str:
    try:
        simplified = z3.simplify(unroll_ground(formula, limit))
    except (AssertionError, *TRANSLATION_ERRORS):
        # Other formula shapes still get a direct query on the concrete binding.
        simplified = z3.simplify(formula)
    if z3.is_true(simplified) or query(z3.Not(simplified), GROUND_TIMEOUT_MS)["status"] == "unsat":
        return "true"
    if z3.is_false(simplified) or query(simplified, GROUND_TIMEOUT_MS)["status"] == "unsat":
        return "false"
    return "undecided"


def _probe(case: native.CaseSpec, terms: Terms, control: dict) -> dict:
    inputs, observed = control["inputs"], control["python"]
    ret = terms.scope["ret"]
    bindings = [(terms.scope[n], _ground_value(v, terms.scope[n].sort()))
                for n, v in inputs.items()]
    limit = max((len(v) for v in inputs.values() if isinstance(v, (str, list))), default=0)

    def ground(formula: z3.BoolRef) -> z3.BoolRef:
        return z3.substitute(formula, *bindings) if bindings else formula

    input_shape = z3.And(*(
        _shape(terms.scope[name], type_name) for name, type_name in case.arg_types.items()
    ))
    row = {"inputs": inputs, "author_domain": control.get("author_domain"),
           "gold_pre": _truth(ground(z3.And(input_shape, terms.gold_pre)), limit),
           "candidate_pre": _truth(ground(z3.And(input_shape, terms.candidate_pre)), limit),
           "python": observed}
    if "return" not in observed:
        return row
    actual = _ground_value(observed["return"], ret.sort())
    shape = _shape(ret, case.return_type)
    post = ground(terms.candidate_post)
    row["candidate_admits_python_output"] = _truth(
        z3.substitute(z3.And(shape, post), (ret, actual)), limit,
    )
    if row["candidate_pre"] == row["gold_pre"] == "true":
        for wrong in control.get("test_only_comparison_returns", []):
            alternate = _ground_value(wrong, ret.sort())
            admits_alternate = _truth(z3.substitute(
                z3.And(shape, post, ret != actual), (ret, alternate),
            ), limit)
            if admits_alternate == "true":
                row["alternative_output_exists"] = "true"
            if _truth(z3.substitute(z3.And(shape, z3.Not(post)), (ret, alternate)),
                      limit) == "true":
                row["ground_rejected_return"] = wrong
        if "alternative_output_exists" not in row:
            # The input is concrete and the alternate return remains symbolic.
            extra = z3.And(shape, post, ret != actual)
            extra_status = query(z3.simplify(extra), GROUND_TIMEOUT_MS)["status"]
            row["alternative_output_exists"] = {"sat": "true", "unsat": "false"}.get(
                extra_status, "undecided",
            )
    return row


def _bounded(case: native.CaseSpec, terms: Terms, controls: list[dict]) -> dict[str, Any]:
    """Check only the supplied ground Python observations for this signature."""
    results = []
    for control in controls:
        inputs = control["inputs"]
        if inputs.keys() != case.arg_types.keys():
            continue
        try:
            results.append(_probe(case, terms, control))
        except (*TRANSLATION_ERRORS, AssertionError, AttributeError, IndexError) as exc:
            results.append({"inputs": inputs, "undecided": str(exc)})

    live = [row for row in results if row.get("gold_pre") == "true"]
    if any(row.get("candidate_pre") == "false"
           or row.get("candidate_admits_python_output") == "false"
           or row.get("candidate_pre") == "true" and "exception" in row["python"]
           for row in live):
        soundness = "refuted_on_observation"
    elif live and all(row.get("candidate_pre") == row.get("candidate_admits_python_output")
                      == "true" for row in live) and all(
        "undecided" not in row and row.get("gold_pre") != "undecided" for row in results
    ):
        soundness = "passed_observed_gold_domain"
    else:
        soundness = "undecided_or_no_observations"
    if any(row.get("alternative_output_exists") == "true" for row in live):
        completeness = "refuted_on_observation"
    elif soundness == "passed_observed_gold_domain" and all(
        row.get("alternative_output_exists") == "false" for row in live
    ):
        completeness = "passed_observed_gold_domain"
    else:
        completeness = "undecided_or_no_observations"
    return {
        "soundness": soundness, "completeness": completeness, "observations": results,
        "n_gold_admitted": len(live),
        "n_gold_domain_undecided": sum(
            row.get("gold_pre") in (None, "undecided") for row in results
        ),
    }


def assess_improved(
    case: native.CaseSpec, gold: FORMULA, candidate: FORMULA, controls: list[dict] | None = None,
    *, self_check: bool = False,
) -> dict[str, Any]:
    try:
        if self_check:
            if candidate != gold:
                raise ValueError("Self-check requires the same trusted contract")
            mentions_ret = any(node.id == "ret" for node in ast.walk(ast.parse(gold[1]))
                               if isinstance(node, ast.Name))
        else:
            mentions_ret = _check_formula(case, candidate)
    except TRANSLATION_ERRORS as exc:
        return {"status": "invalid", "reason": "candidate_formula_error", "error": str(exc)}

    typed = _typed_tuple(case)
    try:
        terms = translate(case, gold, candidate, typed_tuple=typed)
    except (*TRANSLATION_ERRORS, AttributeError, IndexError) as exc:
        try:
            translate(case, gold, gold, typed_tuple=typed)
        except (*TRANSLATION_ERRORS, AttributeError, IndexError):
            return {"status": "inconclusive", "reason": "gold_translation_error",
                    "error": str(exc), "mentions_return": mentions_ret}
        return {"status": "invalid", "reason": "candidate_type_error", "error": str(exc),
                "mentions_return": mentions_ret}

    result = _checks(case, terms, mentions_ret)
    if (case.benchmark_id.endswith("::csv_first_column")
            and result["formal_equivalence"] == "undecided"):
        witness = _csv_counterexample(terms)
        kind = witness.get("kind")
        if kind and witness["checks"][kind]["status"] == "sat":
            result.update(status="non_equivalent", reason=f"singleton_csv_{kind}_sat",
                          formal_equivalence="refuted", singleton_csv_witness=witness)
    if controls:
        bounded = _bounded(case, terms, controls)
        result["bounded_python"] = bounded
        if result["reason"] == "nonvacuity_undecided":
            witness = next((
                row for row in bounded["observations"]
                if row.get("candidate_pre") == row.get("candidate_admits_python_output") == "true"
                and "ground_rejected_return" in row
            ), None)
            if witness is not None:
                # A concrete input with two type-valid returns proves existence only.
                # The four UNSAT obligations above proved equivalence independently.
                result.update(status="equivalent", reason="informative_gold_equivalence_proved",
                              nonvacuity_ground_witness=witness)
    return result


def summarize_slots(rows: list[dict[str, Any]], cases: Iterable[str]) -> dict[str, Any]:
    """Compute combinatorial pass@k over four planned slots and all DEV tasks."""
    case_ids = sorted(cases)
    indexed = {(r["benchmark_id"], r["channel"], r["sample"]): r for r in rows}
    if len(indexed) != len(rows):
        raise ValueError("Duplicate slot in a single arm/run")
    report = {}
    for channel in CHANNELS:
        tasks = {}
        for bid in case_ids:
            pool = [indexed.get((bid, channel, i), {"status": "missing"})
                    for i in range(POOL_SIZE)]
            statuses = Counter(row["status"] for row in pool)
            possible = sum(statuses[key] for key in (
                "equivalent", "inconclusive", "unclassified", "missing",
            ))
            total_proved = sum(
                row["status"] == "equivalent" and row.get("output_totality") == "proved"
                for row in pool
            )
            tasks[bid] = {
                "status_counts": dict(statuses), "passes": _pass_at_k(statuses["equivalent"]),
                "observed_prefix_success": {
                    str(k): any(row["status"] == "equivalent" for row in pool[:k])
                    for k in K_VALUES
                },
                "possible_passes": _pass_at_k(possible),
                "proved_total_passes": _pass_at_k(total_proved),
            }
        totals: Counter[str] = Counter()
        for task in tasks.values():
            totals.update(task["status_counts"])
        report[channel] = {
            "task_count": len(case_ids), "slot_count": len(case_ids) * POOL_SIZE,
            "status_counts": dict(totals),
            "observed_prefix_success": {
                str(k): mean(task["observed_prefix_success"][str(k)] for task in tasks.values())
                for k in K_VALUES
            },
            **{field: {str(k): mean(task[field][str(k)] for task in tasks.values())
                       for k in K_VALUES} for field in (
                           "passes", "possible_passes", "proved_total_passes",
                       )},
            "per_task": tasks,
        }
    return report


def _checked_yaml(path: Path, digest: str) -> dict:
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError(f"Gold hash mismatch for {path}")
    return yaml.safe_load(raw)


def _load_references(records: dict[str, dict]) -> dict[str, Reference]:
    manifest = json.loads((COMPANION / "manifest.json").read_text())
    cases = {row["benchmark_id"]: row for row in manifest["cases"]}
    if len(cases) != len(manifest["cases"]) or cases.keys() != records.keys():
        raise ValueError("Corrected gold must contain exactly the ten frozen DEV cases")
    evidence_path = COMPANION / "evidence.json"
    evidence = json.loads(evidence_path.read_text())["cases"] if evidence_path.exists() else {}
    references = {}
    for bid, record in records.items():
        row = cases[bid]
        if row["frozen_gold_sha256"] != record["gold_sha256"]:
            raise ValueError(f"Corrected gold is not anchored to the frozen reference for {bid}")
        original = _checked_yaml(ROOT / record["gold_path"], record["gold_sha256"])
        corrected = _checked_yaml(COMPANION / row["gold_path"], row["gold_sha256"])
        for field in ("benchmark_id", "arg_types", "return_type"):
            if original[field] != corrected[field]:
                raise ValueError(f"Corrected gold changes {field} for {bid}")
        case = native.CaseSpec(bid, original["arg_types"], original["return_type"])
        references[bid] = Reference(
            case, _gold_formulas(original), _gold_formulas(corrected),
            {channel: row[f"{channel}_changed"] for channel in CHANNELS}, row,
            evidence.get(bid, {}).get("controls", []),
        )
    return references


def _load_frozen(
    finals: list[dict], scores: dict[str, dict],
) -> dict[tuple[str, str, int], dict[str, Any]]:
    archived = {}
    for row in finals:
        slot = row["slot_id"]
        bid, channel, kind, sample = slot.rsplit(":", 3)
        if kind != "treatment":
            continue
        archived[bid, channel, int(sample) - 1] = {
            **row["extraction"], "slot_id": slot,
            "historical": scores[slot], "syntax_ok": True,
            "logical_calls": scores[slot].get("logical_calls"),
        }
    return archived


def _index_candidates(
    rows: list[dict], references: dict[str, Reference], improved_method: str,
) -> dict[SlotKey, dict]:
    indexed = {}
    slot_ids = set()
    for row in rows:
        run = row["run"]
        variant, method = row["input_variant"], row["method"]
        if method not in {"native", improved_method}:
            continue
        bid, channel, sample = row["benchmark_id"], row["channel"], row["sample"]
        key = run, variant, method, bid, channel, sample
        if (type(run) is not int or run < 0 or variant not in {"original", "corrected"}
                or bid not in references
                or channel not in CHANNELS or type(sample) is not int
                or not 0 <= sample < POOL_SIZE or key in indexed or row["slot_id"] in slot_ids):
            raise ValueError(f"Unexpected or duplicate saved candidate slot {key}")
        indexed[key] = row
        slot_ids.add(row["slot_id"])
    return indexed


def _select_candidate(
    live: dict[SlotKey, dict], frozen: dict[tuple[str, str, int], dict], run: int,
    method: str, variant: str, bid: str, channel: str, sample: int, changed: bool,
) -> tuple[dict | None, str]:
    if method == "archived":
        return frozen.get((bid, channel, sample)), "frozen_archive"
    exact_key = run, variant, method, bid, channel, sample
    if exact_key in live:
        return live[exact_key], f"saved_{method}_{variant}"
    if variant == "corrected" and not changed:
        original = live.get((run, "original", method, bid, channel, sample))
        if original is not None:
            return original, "same_input_same_run"
        if method == "native" and run == 0:
            return frozen.get((bid, channel, sample)), "same_input_frozen_archive"
    return None, "missing_saved_candidate"


def _assess_original(case: native.CaseSpec, gold: FORMULA, candidate: FORMULA) -> dict[str, Any]:
    try:
        mentions_ret = _check_formula(case, candidate, legacy=True)
    except TRANSLATION_ERRORS as exc:
        return {"status": "invalid", "reason": "candidate_formula_error", "error": str(exc)}
    try:
        result = native_score(case, gold, candidate)
    except (*TRANSLATION_ERRORS, AttributeError, IndexError) as exc:
        result = {"status": "unclassified", "reason": f"formula_parse_error: {exc}"}
    if result["status"] == "unclassified" and result["reason"].startswith("formula_parse_error"):
        try:
            translate(case, gold, gold)
        except (*TRANSLATION_ERRORS, AttributeError, IndexError):
            result["error_attribution"] = "gold_translation_error"
        else:
            try:
                translate(case, candidate, candidate)
            except (*TRANSLATION_ERRORS, AttributeError, IndexError):
                result.update(status="invalid", error_attribution="candidate_type_error")
    if not mentions_ret:
        result["candidate_vacuity"] = "missing_return"
    return {**result, "mentions_return": mentions_ret}


def _assess_job(job: tuple[Reference, str, FORMULA, FORMULA]) -> dict[str, Any]:
    reference, scorer, gold, candidate = job
    result = (assess_improved(reference.case, gold, candidate, reference.controls)
              if scorer == "improved" else _assess_original(reference.case, gold, candidate))
    return {**result, "benchmark_id": reference.case.benchmark_id, "scorer": scorer,
            "gold": gold, "candidate": candidate}


def _score_arm(
    method: str, variant: str, scorer: str, run: int, references: dict[str, Reference],
    live: dict[SlotKey, dict], frozen: dict[tuple[str, str, int], dict], cache: dict,
    *, gold_variant: str | None = None, executor: ProcessPoolExecutor | None = None,
) -> dict[str, Any]:
    gold_variant = gold_variant or variant
    rows = []
    pending = {}
    resolved_rows = []
    for bid, reference in references.items():
        gold = getattr(reference, gold_variant)
        for channel in CHANNELS:
            for sample in range(POOL_SIZE):
                source, origin = _select_candidate(
                    live, frozen, run, method, variant, bid, channel, sample,
                    reference.changes[channel],
                )
                row = {
                    "benchmark_id": bid, "channel": channel, "sample": sample, "source": origin,
                    "gold_partial": reference.provenance[f"{gold_variant}_partial"],
                }
                rows.append(row)
                if source is None:
                    row.update(status="missing", reason="missing_saved_candidate")
                    continue
                row["source_slot_id"] = source["slot_id"]
                row["syntax_ok"] = bool(source.get("syntax_ok"))
                row["direct_tautology"] = source.get("postcondition") in {"ret == ret", "True"}
                if "call_ids" in source:
                    row["call_ids"] = source["call_ids"]
                if "logical_calls" in source:
                    row["logical_calls"] = source["logical_calls"]
                if (scorer == "original" and "historical" in source
                        and gold == reference.original):
                    historical = source["historical"]
                    row.update(status=historical["status"], reason=historical["reason"],
                               score_origin="archived_verdict")
                    continue
                pre, post = source["domain_constraints"], source["postcondition"]
                if not source.get("syntax_ok") or pre is None or post is None:
                    row.update(status="invalid", reason="candidate_syntax_error",
                               errors=source.get("formula_errors", []))
                    continue
                key = bid, scorer, tuple(gold[0]), gold[1], tuple(pre), post
                if key not in cache:
                    pending[key] = reference, scorer, gold, (pre, post)
                resolved_rows.append((row, key))
    assess = map if executor is None else executor.map
    for key, verdict in zip(pending, assess(_assess_job, pending.values()), strict=True):
        cache[key] = {**verdict, "comparison_id": len(cache) + 1}
    for row, key in resolved_rows:
        verdict = cache[key]
        summary_fields = ("status", "reason", "comparison_id", "formal_equivalence",
                          "output_totality", "candidate_vacuity")
        row.update({field: verdict[field] for field in summary_fields if field in verdict})
        if "bounded_python" in verdict:
            bounded = verdict["bounded_python"]
            row.update(bounded_soundness=bounded["soundness"],
                       bounded_completeness=bounded["completeness"])
    summaries = summarize_slots(rows, references)
    for channel, summary in summaries.items():
        channel_rows = [row for row in rows if row["channel"] == channel]
        summary["reason_counts"] = dict(Counter(row["reason"] for row in channel_rows))
        summary["syntax_ok_count"] = sum(row.get("syntax_ok", False) for row in channel_rows)
        summary["direct_tautology_count"] = sum(
            row.get("direct_tautology", False) for row in channel_rows
        )
        summary["tasks_with_assessable_candidate"] = sum(
            any(counts.get(status, 0) for status in ("equivalent", "non_equivalent", "vacuous"))
            for task in summary["per_task"].values() for counts in [task["status_counts"]]
        )
    if scorer == "original":
        for summary in summaries.values():
            summary.pop("proved_total_passes")
            for task in summary["per_task"].values():
                task.pop("proved_total_passes")
    else:
        for channel, summary in summaries.items():
            for field in ("formal_equivalence", "output_totality", "candidate_vacuity",
                          "bounded_soundness", "bounded_completeness"):
                values = (row.get(field) for row in rows if row["channel"] == channel)
                summary[f"{field}_counts"] = dict(Counter(value for value in values if value))
    return {
        "method": method, "input_variant": variant, "gold_variant": gold_variant, "scorer": scorer,
        "by_channel": summaries, "slots": rows,
    }


def _contrast(before: dict, after: dict) -> dict[str, Any]:
    comparison = {}
    for channel in CHANNELS:
        left, right = [arm["by_channel"][channel] for arm in (before, after)]
        paired_tasks = sum(
            tasks[bid]["status_counts"].get("missing", 0) == 0
            and right["per_task"][bid]["status_counts"].get("missing", 0) == 0
            for tasks in [left["per_task"]] for bid in tasks
        )
        comparison[channel] = {
            "task_count": left["task_count"], "complete_paired_tasks": paired_tasks,
            "confirmed_pass_delta": {
                str(k): right["passes"][str(k)] - left["passes"][str(k)] for k in K_VALUES
            },
        }
    return comparison


def build_report(
    candidates: list[dict], improved_method: str = "compact", workers: int = 1,
) -> dict[str, Any]:
    if workers < 1:
        raise ValueError("At least one scoring worker is required")
    if workers == 1:
        return _build_report(candidates, improved_method, None)
    with ProcessPoolExecutor(max_workers=workers) as executor:
        return _build_report(candidates, improved_method, executor)


def _build_report(
    candidates: list[dict], improved_method: str, executor: ProcessPoolExecutor | None,
) -> dict[str, Any]:
    if improved_method in {"native", "archived"}:
        raise ValueError(f"Expected an improved pipeline method, found {improved_method}")
    archive_sha256 = hashlib.sha256(ARCHIVE.read_bytes()).hexdigest()
    freeze = json.loads(ARCHIVE.with_name("dev-2026-11-22-vpn-freeze.json").read_text())
    if archive_sha256 != freeze["archive_sha256"]:
        raise ValueError("Historical candidate archive no longer matches its freeze")
    records, finals, historical_scores = load_dev()
    references = _load_references(records)
    frozen = _load_frozen(finals, historical_scores)
    live = _index_candidates(candidates, references, improved_method)
    cache: dict[tuple, dict] = {}
    runs = {}
    data_ablation = {}
    for run in sorted({key[0] for key in live} or {0}):
        runs[str(run)] = {
            arm: _score_arm(improved_method if method == "compact" else method, variant, scorer,
                            run, references, live, frozen, cache, executor=executor)
            for arm, (method, variant, scorer) in ARMS.items()
        }
        data_ablation[str(run)] = {
            f"{inputs}_input_{gold}_gold": _score_arm(
                improved_method, inputs, "improved", run, references, live, frozen, cache,
                gold_variant=gold, executor=executor,
            )
            for inputs, gold in (("original", "corrected"), ("corrected", "original"))
        }

    gold_only = {scorer: _score_arm("archived", "original", scorer, 0, references,
                                   live, frozen, cache, gold_variant="corrected",
                                   executor=executor)
                 for scorer in ("original", "improved")}
    contrasts = [("E0", "E1"), ("E0", "E2"), ("E0", "E3"), ("E3", "E4"),
                 ("E1", "E5"), ("E2", "E5"), ("E5", "E6"), ("E4", "E6")]
    return {
        "methodology": {
            "pass_at_k": "Combinatorial estimator on four planned slots per task/channel. "
                         "The conservative numerator counts only equivalent; uncaptured slots "
                         "remain missing and partial arms are descriptive lower bounds.",
            "observed_prefix_success": "Tasks with a confirmed candidate among the first k "
                                       "actual slot positions in fixed generation order.",
            "possible_passes": "Scenario where all inconclusive, unclassified and missing "
                               "slots are successful. This upper bound is separate from the "+
                               "confirmed result.",
            "formal_equivalence": "Two domain differences and two output differences "
                                  "on the common domain, in the translated SMT semantics.",
            "improved_success": "Equivalence to the declared gold scope, nonempty candidate "
                                "domain and informative postcondition. Proved infeasibility "
                                "of any accepted input excludes success.",
            "proved_total_passes": "Additional proof that every candidate input admits some "
                                   "output. Unknown totality is excluded from this metric.",
            "post_soundness": "Every candidate-admissible output is gold-admissible "
                              "on the common domain.",
            "post_completeness": "Every gold-admissible output is candidate-admissible "
                                 "on the common domain.",
            "bounded_python": "Saved observations cannot prove any of the four equivalence "
                              "obligations. Two type-valid returns at the same admitted input "
                              "can witness nonvacuity. On observed gold-admitted inputs, "
                              "soundness admits the actual return and completeness disallows "
                              "extra returns.",
            "runs": "Live repeats shown separately. E0/E2 reuse a single frozen draw of four "
                    "treatment candidates per case/channel. Unchanged native inputs may reuse "
                    "the archive in E3/E4, with source recorded per slot.",
            "contrasts": "Comparisons pair over the same DEV tasks. If either arm is partial, "
                         "the confirmed pass delta compares descriptive lower bounds.",
            "types": "Mixed tuple uses typed projections; native homogeneous tuples use "
                     "sequence encodings with declared arity in the improved scorer. "
                     "Generic T uses the existing integer encoding.",
        },
        "inputs": {
            "archive": str(ARCHIVE.relative_to(ROOT)),
            "archive_sha256": archive_sha256,
            "tasks": len(records), "live_slots": len(live), "n": POOL_SIZE,
            "z3_version": z3.get_full_version(), "timeout_per_query_ms": TIMEOUT_MS,
            "bounded_timeout_per_query_ms": GROUND_TIMEOUT_MS,
            "improved_pipeline_method": improved_method,
        },
        "references": {bid: ref.provenance for bid, ref in references.items()},
        "runs": runs, "gold_only_frozen_candidates": gold_only, "data_ablation": data_ablation,
        "contrasts": {
            run: {f"{after}-{before}": _contrast(arms[before], arms[after])
                  for before, after in contrasts}
            for run, arms in runs.items()
        },
        "gold_only_contrasts": {
            scorer: _contrast(next(iter(runs.values()))[arm], gold_only[scorer])
            for scorer, arm in (("original", "E0"), ("improved", "E2"))
        },
        "comparisons": {str(row["comparison_id"]): row for row in cache.values()},
    }


def gold_self_checks() -> dict:
    records, _, _ = load_dev()
    return {
        bid: {
            variant: {
                "original_checker": native_score(reference.case, formula, formula),
                "improved_checker": assess_improved(
                    reference.case, formula, formula, reference.controls, self_check=True,
                ),
            }
            for variant, formula in (("original", reference.original),
                                     ("corrected", reference.corrected))
        }
        for bid, reference in _load_references(records).items()
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidates", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--method", default="compact")
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--self-checks", action="store_true")
    args = parser.parse_args()
    candidates = json.loads(args.candidates.read_text()) if args.candidates else []
    report = build_report(candidates, improved_method=args.method, workers=args.workers)
    if args.self_checks:
        report["gold_self_checks"] = gold_self_checks()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    for run, arms in report["runs"].items():
        for arm, block in arms.items():
            for channel, summary in block["by_channel"].items():
                print(run, arm, channel, summary["passes"], summary["status_counts"])


if __name__ == "__main__":
    main()
