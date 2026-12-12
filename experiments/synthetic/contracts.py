"""Узкий безопасный формат кандидатов и неизменённый SMT checker Dualify."""
from __future__ import annotations

import ast
import sys
from dataclasses import asdict

import z3

from dualify.phases.p03_smt_checking import CaseSpec, _safe_eval, check_equivalence
from dualify.types import ExtractionResult
from experiments.synthetic.v4 import validate_contract

CALLS = {"And", "Or", "Not", "Implies", "If", "Abs", "min", "max"}
NODES = (ast.Expression, ast.Call, ast.Name, ast.Load, ast.Constant, ast.BinOp,
         ast.UnaryOp, ast.Compare, ast.Add, ast.Sub, ast.Mult, ast.USub,
         ast.UAdd, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)


def check_formula(formula: str, names: set[str]) -> None:
    """Не передавать произвольный Python в upstream eval."""
    if not isinstance(formula, str) or not formula.strip() or len(formula) > 4000:
        raise ValueError("invalid formula text")
    tree = ast.parse(formula, mode="eval")
    for node in ast.walk(tree):
        if not isinstance(node, NODES):
            raise ValueError(f"unsupported AST: {type(node).__name__}")
        if isinstance(node, ast.Name) and node.id not in names | CALLS:
            raise ValueError(f"unknown symbol: {node.id}")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in CALLS:
                raise ValueError("unsupported call")
            if node.keywords:
                raise ValueError("keyword arguments not allowed")
            n = len(node.args)
            arities = {"Not": 1, "Implies": 2, "If": 3, "Abs": 1}
            if node.func.id in arities and n != arities[node.func.id]:
                raise ValueError("wrong arity")
            if node.func.id in {"And", "Or", "min", "max"} and n < 2:
                raise ValueError("expected at least two arguments")
        if isinstance(node, ast.Constant):
            if type(node.value) not in {int, bool} or abs(int(node.value)) > 1000000:
                raise ValueError("unsupported literal")
        if isinstance(node, ast.Compare) and len(node.ops) != 1:
            raise ValueError("use And instead of chained comparisons")
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
            def integer_literal(value: ast.AST) -> bool:
                return (
                    isinstance(value, ast.Constant) and type(value.value) is int
                ) or (
                    isinstance(value, ast.UnaryOp)
                    and isinstance(value.op, (ast.USub, ast.UAdd))
                    and isinstance(value.operand, ast.Constant)
                    and type(value.operand.value) is int
                )
            if not (integer_literal(node.left) or integer_literal(node.right)):
                raise ValueError("nonlinear multiplication")


def extraction(case: dict, payload: dict) -> ExtractionResult:
    if not isinstance(payload, dict):
        raise ValueError("missing candidate")
    pre = payload.get("domain_constraints")
    post = payload.get("postcondition")
    names = set(case["arg_types"])
    if not isinstance(pre, list) or not all(isinstance(s, str) for s in pre):
        raise ValueError("domain_constraints must be list[str]")
    if not isinstance(post, str):
        raise ValueError("postcondition must be str")
    for formula in pre:
        check_formula(formula, names)
    check_formula(post, names | {"ret"})
    # Используем тот же перевод формул, что и исходный checker.
    # Числовой терм вместо предиката — invalid, а не solver_unknown.
    scope = {name: z3.Int(name) for name in names}
    scope["ret"] = z3.Int("ret") if case["return_type"] == "int" else z3.Bool("ret")
    for formula in [*pre, post]:
        value = _safe_eval(formula, scope, case["id"])
        if not isinstance(value, bool) and not z3.is_bool(value):
            raise ValueError("formula is not Boolean")
    if not any(isinstance(n, ast.Name) and n.id == "ret"
               for n in ast.walk(ast.parse(post, mode="eval"))):
        raise ValueError("postcondition must mention ret")
    return _result(case, payload)


def _result(case: dict, payload: dict) -> ExtractionResult:
    return ExtractionResult(
        benchmark_id=case["id"], args=list(case["arg_types"]),
        return_type=case["return_type"], domain_constraints=payload["domain_constraints"],
        postcondition=payload["postcondition"], confidence=str(payload.get("confidence", "")),
        notes="",
    )


def compare(case: dict, first: dict | None, second: dict | None) -> dict:
    """Сравнение двух контрактов: gold не нужен для выбора пары."""
    if first is None or second is None:
        return {"status": "missing", "reason": "missing candidate"}
    validation = {}
    if case.get("dataset_version") == 4:
        for side, payload in (("first", first), ("second", second)):
            result = validate_contract(case, payload)
            validation[side] = result
            if result["status"] != "valid":
                return {"status": result["status"], "reason": result["reason"],
                        "validation": validation}
        expected, actual = _result(case, first), _result(case, second)
        return {**_compare_extractions(case, expected, actual), "validation": validation}
    try:
        expected = extraction(case, first)
        actual = extraction(case, second)
    except (ValueError, SyntaxError, RecursionError, TypeError, AttributeError,
            NameError, OverflowError, z3.Z3Exception) as error:
        return {"status": "invalid", "reason": str(error)}
    return _compare_extractions(case, expected, actual)


def _compare_extractions(case: dict, expected: ExtractionResult, actual: ExtractionResult) -> dict:
    signature = CaseSpec(case["id"], case["arg_types"], case["return_type"])
    try:
        if case.get("dataset_version") == 4:
            verdict, unknown_reasons = _check_v4_equivalence(signature, expected, actual)
        else:
            verdict = check_equivalence(signature, expected, actual)
            unknown_reasons = []
    except Exception as error:
        return {"status": "inconclusive", "reason": f"checker exception: {error}"}
    if verdict.equivalent and verdict.reason == "equivalent_no_mismatch":
        status = "equivalent"
    elif verdict.reason.startswith("formula_parse_error"):
        status = "invalid"
    elif verdict.reason.startswith(("case_pre_", "case_post_")):
        status = "non_equivalent"
    else:
        status = "inconclusive"
    details = {"solver_unknown_reasons": unknown_reasons} if unknown_reasons else {}
    return {"status": status, **asdict(verdict), **details}


def _check_v4_equivalence(signature: CaseSpec, expected: ExtractionResult, actual: ExtractionResult):
    # Как в runtime-аудите, наблюдаем запросы без замены штатного solver.
    from dualify.phases.p03_smt_checking import _check_with_status

    queries = []

    def observe(frame, event, result):
        if event == "return" and frame.f_code is _check_with_status.__code__:
            reason = frame.f_locals["solver"].reason_unknown() if result == z3.unknown else None
            queries.append(reason)

    previous = sys.getprofile()
    try:
        sys.setprofile(observe)
        result = check_equivalence(signature, expected, actual)
    finally:
        sys.setprofile(previous)
    names = (result.diagnostics or {}).get("solver_status", {})
    return result, [
        {"query": name, "reason_unknown": reason}
        for name, reason in zip(names, queries, strict=False) if reason is not None
    ]


def score(case: dict, candidate: dict | None) -> dict:
    return compare(case, case["gold"], candidate)
