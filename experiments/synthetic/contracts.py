"""Узкий безопасный формат кандидатов и неизменённый SMT checker Dualify."""
from __future__ import annotations

import ast
from dataclasses import asdict

from dualify.phases.p03_smt_checking import CaseSpec, check_equivalence
from dualify.types import ExtractionResult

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
    if not any(isinstance(n, ast.Name) and n.id == "ret"
               for n in ast.walk(ast.parse(post, mode="eval"))):
        raise ValueError("postcondition must mention ret")
    return ExtractionResult(
        benchmark_id=case["id"], args=list(case["arg_types"]),
        return_type=case["return_type"], domain_constraints=pre,
        postcondition=post, confidence=str(payload.get("confidence", "")), notes="",
    )


def score(case: dict, candidate: dict | None) -> dict:
    if candidate is None:
        return {"status": "missing", "reason": "missing candidate"}
    try:
        actual = extraction(case, candidate)
    except (ValueError, SyntaxError, RecursionError, TypeError) as error:
        return {"status": "invalid", "reason": str(error)}
    expected = extraction(case, case["gold"])
    signature = CaseSpec(case["id"], case["arg_types"], case["return_type"])
    try:
        verdict = check_equivalence(signature, expected, actual)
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
    return {"status": status, **asdict(verdict)}
