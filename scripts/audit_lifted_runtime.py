"""Offline audit of the original Dualify gold contracts and a fixed set of DSL probes."""

from __future__ import annotations

import argparse
import ast
import json
import platform
import subprocess
import sys
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from typing import Any

import yaml
import z3

from dualify.discovery import discover_python_cases
from dualify.formula_parser import extract_quantifier_binders, normalize_formula, validate_formula
from dualify.gold_scoring import load_gold_benchmark
from dualify.phases import p01_spec_to_logic as p01
from dualify.phases import p02_code_to_logic as p02
from dualify.phases import p03_smt_checking as smt
from dualify.types import ExtractionResult

ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = "7ffd1ae37822096d5b7b573785ee46e877903185"


def git(*args: str) -> str:
    return subprocess.check_output(["git", "-C", str(ROOT), *args], text=True).strip()


def status(solver: z3.Solver, result: z3.CheckSatResult) -> dict[str, Any]:
    return {
        "status": str(result),
        "reason_unknown": solver.reason_unknown() if result == z3.unknown else None,
    }


def compare(case: smt.CaseSpec, first: ExtractionResult, second: ExtractionResult) -> dict:
    checks: list[dict] = []

    def observe(frame, event, result):
        # Читаем статус исходного вызова, сохраняя настройки checker'а.
        if (
            event == "return"
            and frame.f_code is smt._check_with_status.__code__
            and result is not None
        ):
            checks.append(status(frame.f_locals["solver"], result))

    start = perf_counter()
    previous = sys.getprofile()
    try:
        sys.setprofile(observe)
        verdict = asdict(smt.check_equivalence(case, first, second))
    except Exception as error:
        verdict = {"reason": "checker_exception", "error": f"{type(error).__name__}: {error}"}
    finally:
        sys.setprofile(previous)
    diagnostics = verdict.get("diagnostics") or {}
    native = diagnostics.get("solver_status", {})
    assert not native or list(native.values()) == [check["status"] for check in checks]
    for name, check in zip(native, checks, strict=bool(native)):
        check["query"] = name
    # SMT-термы уже сохраняются отдельно для каждой формулы.
    if diagnostics:
        debug = diagnostics.pop("debug")
        diagnostics["witness_model"] = debug["witness_model"]
    return {**verdict, "queries": checks, "elapsed_s": round(perf_counter() - start, 4)}


def solve(terms: list[z3.BoolRef], scope: dict[str, Any]) -> dict:
    solver = z3.Solver()
    solver.add(*terms)
    start = perf_counter()
    result = smt._check_with_status(solver)
    row = {**status(solver, result), "elapsed_s": round(perf_counter() - start, 4)}
    if result == z3.sat:
        model = solver.model()
        row["model"] = {
            name: model.eval(symbol, model_completion=True).sexpr()
            for name, symbol in scope.items()
        }
    return row


def compile_formula(formula: str, scope: dict, case_id: str) -> tuple[dict, Any]:
    expression = smt._canonicalize_expression(formula, case_id)
    row: dict[str, Any] = {"canonical": expression}
    try:
        value = smt._safe_eval(expression, scope, case_id)
    except Exception as error:
        return {**row, "error": f"{type(error).__name__}: {error}", "boolean": False}, None
    if isinstance(value, bool):
        value = z3.BoolVal(value)
    row["boolean"] = z3.is_bool(value)
    row["sort"] = value.sort().sexpr() if isinstance(value, z3.ExprRef) else type(value).__name__
    if isinstance(value, z3.ExprRef):
        row["smt"] = value.sexpr()
    return row, value


def audit_contract(case: smt.CaseSpec, pre: list[str], post: str) -> dict:
    expressions = [*pre, post]
    names = set(case.arg_types) | {"ret"}
    scope = {name: smt._make_var(name, kind) for name, kind in case.arg_types.items()}
    scope["ret"] = smt._make_var("ret", case.return_type)
    canonical_pre = [smt._canonicalize_expression(expr, case.benchmark_id) for expr in pre]
    effective_pre = smt._strip_exhaustive_zero_split_constraints(canonical_pre)
    smt._augment_scope_from_formulas(
        scope, names.copy(), [*effective_pre, smt._canonicalize_expression(post, case.benchmark_id)]
    )
    formulas = []
    terms = []
    for formula in expressions:
        normalized = normalize_formula(formula)
        allowed = names | extract_quantifier_binders(normalized)
        compiled, value = compile_formula(formula, scope, case.benchmark_id)
        formulas.append({
            "formula": formula,
            "normalized": normalized,
            "dsl_errors": validate_formula(normalized, allowed),
            "p01_errors": p01._validate_expression(formula, names),
            "p02_errors": p02._validate_expression(formula, names),
            "canonical_empty_id": smt._canonicalize_expression(formula, ""),
            **compiled,
        })
        terms.append(value)
    pre_ok = all(row["boolean"] for row in formulas[:-1])
    post_ok = formulas[-1]["boolean"]
    if effective_pre == canonical_pre:
        effective_terms = terms[:-1] if pre_ok else None
    else:
        compiled_pre = [compile_formula(expr, scope, case.benchmark_id) for expr in effective_pre]
        effective_terms = (
            [value for _, value in compiled_pre]
            if all(row["boolean"] for row, _ in compiled_pre)
            else None
        )
    return {
        "arg_types": case.arg_types,
        "return_type": case.return_type,
        "sorts": {name: symbol.sort().sexpr() for name, symbol in scope.items()},
        "inferred_symbols": sorted(scope.keys() - names),
        "formulas": formulas,
        "z3_typecheck": pre_ok and post_ok,
        "native_is_parseable": smt.is_parseable(case, extraction(case, pre, post)),
        "native_extraction_parseable": smt.extraction_parseable(
            case.arg_types, case.return_type, pre, post
        ),
        "effective_pre": effective_pre,
        "pre_sat": solve(terms[:-1], scope) if pre_ok else None,
        "effective_pre_sat": (
            solve(effective_terms, scope)
            if effective_pre != canonical_pre and effective_terms is not None
            else None
        ),
        "pre_and_post_sat": (
            solve([*effective_terms, terms[-1]], scope)
            if effective_terms is not None and post_ok
            else None
        ),
    }


def extraction(case: smt.CaseSpec, pre: list[str], post: str) -> ExtractionResult:
    return ExtractionResult(
        case.benchmark_id, list(case.arg_types), case.return_type, pre, post, "audit", ""
    )


def benchmark_audit() -> list[dict]:
    py_dir = ROOT / "benchmark/lifted_auto_eval"
    yaml_dir = ROOT / "benchmark/lifted"
    gold = list(load_gold_benchmark(yaml_dir).values())
    discovered = discover_python_cases(py_dir, ROOT)
    inputs = {Path(case.file).stem: case for case in discovered}
    assert len(gold) == len(inputs) == len(discovered) == 40
    assert {item.safe_id for item in gold} == set(inputs)
    assert {path.stem for path in yaml_dir.glob("*.yaml")} == set(inputs)
    assert {path.stem for path in py_dir.glob("*.py")} == set(inputs)
    records = []
    for number, item in enumerate(gold, 1):
        print(f"{number:02d}/40 {item.qualname}", file=sys.stderr, flush=True)
        py = inputs[item.safe_id]
        yaml_path = yaml_dir / f"{item.safe_id}.yaml"
        source = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        # Gold scoring использует ID из discovery и типы из YAML.
        case = smt.CaseSpec(py.benchmark_id, item.arg_types, item.return_type)
        reference = replace(
            extraction(case, item.domain_constraints, item.postcondition), args=item.args
        )
        detail = audit_contract(case, item.domain_constraints, item.postcondition)
        neg_post = f"Not({item.postcondition})"
        records.append({
            "number": number,
            "safe_id": item.safe_id,
            "benchmark_id": item.benchmark_id,
            "checker_case_id": case.benchmark_id,
            "qualname": item.qualname,
            "python_qualname": py.qualname,
            "in_fragment": item.in_fragment,
            "curation_status": source["status"],
            "files_sha256": {
                str(yaml_path.relative_to(ROOT)): sha256(yaml_path.read_bytes()).hexdigest(),
                py.file: sha256((ROOT / py.file).read_bytes()).hexdigest(),
            },
            "python_arg_types": py.arg_types,
            "python_return_type": py.return_type,
            "gold_loader_args": item.args,
            "raw_ast_errors": {
                f"pre[{index}]": error
                for index, formula in enumerate(source["reference_pre"] or [])
                if (error := syntax_error(formula))
            } | ({"post": error} if (error := syntax_error(source["reference_post"])) else {}),
            "contract": detail,
            "self": compare(case, reference, reference),
            "negative_pre": compare(
                case, reference, replace(reference, domain_constraints=["False"])
            ),
            "negative_post": {
                "postcondition": neg_post,
                **compare(case, reference, replace(reference, postcondition=neg_post)),
            },
        })
    return records


def syntax_error(formula: str) -> str | None:
    try:
        ast.parse(formula, mode="eval")
    except SyntaxError as error:
        return str(error)
    return None


# Эталон, контроль и дополнительный кандидат заданы вручную.
# Сравнение может показать расхождение с ожидаемой семантикой.
PROBES = [
    ("int_affine", {"x": "int", "y": "int"}, "int", ["-10 <= x", "x < 10"],
     "ret == 2*x - y + 3", "ret == x + x + 3 - y", "ret == 2*x - y + 4"),
    ("booleans", {"x": "int", "b": "bool"}, "bool", [],
     "ret == And(Or(b, x > 0), Not(x < 0), Implies(b, x != 0))",
     "ret == And(x >= 0, Or(And(b, x != 0), And(Not(b), x > 0)))", None),
    ("if_abs_min_max", {"x": "int", "y": "int"}, "int", [],
     "ret == If(x < 0, Abs(x), max(x, min(x, y)))",
     "ret == If(x < 0, -x, x)", None),
    ("real_ideal", {"x": "float"}, "float", [],
     "ret == (x + 1.0) - x", "ret == 1.0", None),
    ("int_nonlinear", {"x": "int", "y": "int"}, "int", [],
     "ret == x*y", "ret == y*x", None),
    ("int_div_mod_positive", {"x": "int"}, "int", [],
     "ret == x // 3", "And(3*ret <= x, x < 3*ret + 3, x == 3*ret + x % 3)", None),
    ("int_slash", {"x": "int"}, "float", ["x == 3"],
     "ret == x / 2", "ret == 1.5", "ret == 1.0"),
    ("negative_divisor", {"x": "int"}, "int", ["x == 5"],
     "ret == x % -3", "ret == -1", "ret == 2"),
    ("guarded_mod", {"x": "int", "d": "int"}, "int", ["d != 0"],
     "ret == x % d", "ret == x % d", None),
    ("positive_mod_guard", {"x": "int", "d": "int"}, "int", ["d > 0"],
     "ret == x % d", "ret == x % d", None),
    ("zero_div_mod", {"x": "int"}, "int", ["x == 1"],
     "And(ret == x / 0, ret == x % 0)", "ret == 0", None),
    ("floor", {"x": "float"}, "int", [],
     "ret == floor(x)", "And(ret <= x, x < ret + 1)", None),
    ("power_square", {"x": "int"}, "int", [],
     "ret == x**2", "ret == x*x", None),
    ("pow_symbolic", {"x": "int", "y": "int"}, "int", ["x >= 2", "y >= 0"],
     "ret == pow(x, y)", "ret >= 1", None),
    ("pow_symbolic_law", {"x": "int", "y": "int"}, "int", ["x >= 2", "y >= 0"],
     "ret == pow(x, y + 1)", "ret == x * pow(x, y)", None),
    ("pow_mod", {"x": "int", "y": "int"}, "int", [],
     "ret == pow(x, y, 7)", "ret == 0", None),
    ("sqrt", {"x": "float"}, "float", ["x >= 0"],
     "ret == sqrt(x)", "And(ret >= 0, ret*ret == x)", None),
    ("seq_length", {"xs": "List[int]"}, "int", [],
     "ret == Length(xs)", "ret == len(xs)", None),
    ("seq_index", {"xs": "List[int]", "i": "int"}, "int", ["0 <= i < Length(xs)"],
     "ret == xs[i]", "ret == Extract(xs, i, 1)[0]", None),
    ("seq_symbolic_index_equality", {"xs": "List[int]", "i": "int"}, "int",
     ["0 <= i < Length(xs)"], "xs[i] == ret", "ret == xs[i]", None),
    ("seq_negative_index", {"xs": "List[int]"}, "int", ["Length(xs) > 0"],
     "ret == xs[-1]", "ret == xs[Length(xs) - 1]", None),
    ("seq_concat", {"xs": "List[int]", "x": "int"}, "List[int]", [],
     "ret == Concat(xs, Unit(x))", "ret == xs + Unit(x)", None),
    ("seq_slices", {"xs": "List[int]"}, "List[int]", [],
     "ret == xs[1:3]", "ret == Extract(xs, 1, 2)", None),
    ("seq_negative_slice", {"xs": "List[int]", "x": "int"}, "List[int]", ["xs == Unit(x)"],
     "ret == xs[-2:]", "ret == xs", None),
    ("seq_step_slice", {"xs": "List[int]"}, "List[int]", [],
     "ret == xs[::2]", "ret == xs", None),
    ("seq_contains", {"xs": "List[int]", "x": "int"}, "bool", [],
     "ret == Contains(xs, Unit(x))", "ret == (x in xs)", None),
    ("seq_literal", {}, "List[int]", [],
     "ret == [1, 2]", "ret == Concat(Unit(1), Unit(2))", None),
    ("unit_literal", {}, "List[int]", [],
     "ret == Unit(1)", "And(Length(ret) == 1, ret[0] == 1)", None),
    ("tuple_shape", {"x": "int", "y": "int"}, "Tuple[int, int]", [],
     "ret == (x, y)", "And(Length(ret) == 2, ret[0] == x, ret[1] == y)",
     "And(ret[0] == x, ret[1] == y)"),
    ("tuple_mixed", {}, "Tuple[int, str]", [],
     "Length(ret[1]) == 1", "ret[0] == 0", None),
    ("tuple_variadic", {}, "Tuple[str, ...]", [],
     "ret[0] == String('a')", "Length(ret) > 0", None),
    ("set_duplicates", {"x": "int"}, "Set[int]", [],
     "ret == Concat(Unit(x), Unit(x))", "ret == Unit(x)", None),
    ("mapping_index", {"x": "int"}, "MutableMapping[int]", [],
     "And(Length(ret) == 1, ret[0] == x)", "ret == Unit(x)", None),
    ("optional_seq", {}, "Optional[List[int]]", [],
     "ret == None", "Length(ret) == 0", None),
    ("optional_scalar", {}, "Optional[int]", [],
     "ret == None", "ret == 0", None),
    ("alias_opaque", {"x": "alias"}, "alias", [],
     "ret == x", "Not(ret != x)", None),
    ("flattened_field", {"self": "object"}, "int", [],
     "ret == self.value", "ret == self_value", None),
    ("str_operations", {"s": "str"}, "str", ["Length(s) > 0"],
     "ret == Concat(s, 'a')",
     "And(Length(ret) == Length(s) + 1, PrefixOf(s, ret), SuffixOf('a', ret))", None),
    ("str_contains", {"s": "str"}, "bool", [],
     "ret == Contains(s, 'ab')", "ret == (s == 'ab')", None),
    ("str_char", {"s": "str"}, "bool", ["Length(s) == 1"],
     "ret == (s[0] == 'L')", "ret == (s == 'L')", None),
    ("str_list_literal_comparison", {"xs": "List[str]"}, "bool", ["Length(xs) > 0"],
     "ret == (xs[0] == 'abc')", "ret == (xs[0] == String('abc'))", None),
    ("str_digit", {"s": "str"}, "bool", ["s == ''"],
     "ret == IsDigitString(s)", "ret == False", "ret == True"),
    ("quant_scalar", {"x": "int"}, "bool", [],
     "ret == And(ForAll([i], i + x >= i), Exists([j], j == x))", "ret == (x >= 0)", None),
    ("quant_seq_bound", {"xs": "List[int]"}, "bool", ["Length(xs) == 1"],
     "ret == ForAll([i], Implies(And(0 <= i, i < Length(xs)), xs[i] > 0))",
     "ret == (xs[0] > 0)", None),
    ("quant_shadow", {"i": "str"}, "bool", [],
     "ret == Exists([i], i > 0)", "ret == True", None),
    ("quant_leaked_name", {}, "bool", [],
     "And(Exists([i], i == 0), ret == (i == 0))", "ret == True", None),
    ("python_aggregate", {"xs": "List[int]"}, "int", [],
     "ret == sum(xs)", "ret == 0", None),
    ("python_comprehension", {"xs": "List[int]"}, "bool", [],
     "ret == all(x > 0 for x in xs)", "ret == True", None),
    ("dropped_distinct", {"xs": "List[int]"}, "bool", [],
     "And(ret, All_Distinct([xs[i] for i in range(2)]))", "ret", None),
    ("non_boolean_post", {"x": "int"}, "int", [],
     "ret + x", "ret == x", None),
    ("malformed_syntax", {"x": "int"}, "int", [],
     "ret == (x +", "ret == x", None),
    ("no_ret", {"x": "int"}, "int", [],
     "x > 0", "ret == x", None),
    ("vacuous_pre", {"x": "int"}, "int", ["x >= 1", "x <= 0"],
     "ret == 0", "ret == 1", None),
    ("stripped_pre", {"x": "int"}, "int", ["x >= 0", "x < 0"],
     "ret == 0", "ret == 1", None),
]


def probe_audit() -> list[dict]:
    rows = []
    for name, arg_types, return_type, pre, post, control, extra in PROBES:
        print(f"probe {name}", file=sys.stderr, flush=True)
        case = smt.CaseSpec(f"audit_{name}", arg_types, return_type)
        reference = extraction(case, pre, post)
        comparisons = {"comparison": control, "negative": f"Not({post})"}
        if extra is not None:
            comparisons["extra"] = extra
        rows.append({
            "id": name,
            "contract": audit_contract(case, pre, post),
            "self": compare(case, reference, reference),
            **{
                label: {"postcondition": formula,
                        **compare(case, reference, replace(reference, postcondition=formula))}
                for label, formula in comparisons.items()
            },
        })
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.output.exists():
        parser.error(f"output already exists: {args.output}")
    protected = ("src/dualify", "benchmark/lifted", "benchmark/lifted_auto_eval")
    git("diff", "--exit-code", UPSTREAM, "--", *protected)
    result = {
        "upstream": UPSTREAM,
        "checkout": git("rev-parse", "HEAD"),
        "python": platform.python_version(),
        "z3": z3.get_full_version(),
        "pyyaml": yaml.__version__,
        "timeout_ms_per_query": smt._SOLVER_TIMEOUT_MS,
        "negative_pre_candidate": ["False"],
        "cases": benchmark_audit(),
        "probes": probe_audit(),
    }
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(result, output, indent=2, ensure_ascii=False)
        output.write("\n")


if __name__ == "__main__":
    main()
