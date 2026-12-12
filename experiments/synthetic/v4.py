"""Формальная валидация Dataset v4 без запуска модели."""

import ast
import re

import z3

from dualify.phases import p03_smt_checking as smt
from experiments.synthetic.v4_dsl import (
    ARITY,
    NormalizationChanged,
    compile_formula,
    identifier,
    require,
    tuple_size,
)


def audit_dataset_v4(cases: list[dict]) -> dict:
    """Проверяет метаданные и gold, не исполняя Python из записей датасета."""
    require(bool(cases), "empty Dataset v4")
    seen = set()
    splits = {}
    records = []
    for case in cases:
        require(
            isinstance(case, dict) and case.get("dataset_version") == 4, "mixed dataset versions"
        )
        for key in ("id", "family", "split", "signature", "spec", "code"):
            require(isinstance(case.get(key), str) and case[key].strip(), f"missing {key}")
        name, family, split = case["id"], case["family"], case["split"]
        require(name not in seen, f"duplicate case ID: {name}")
        require(split in {"train", "dev", "eval"}, f"unsupported split: {split}")
        require(
            splits.setdefault(family, split) == split, f"family spans multiple splits: {family}"
        )
        seen.add(name)
        validation = validate_contract(case, case.get("gold"))
        records.append({"id": name, **validation})
    return {
        "cases": len(records),
        "passed": all(r["status"] == "valid" for r in records),
        "validation": records,
    }


def validate_contract(case: dict, payload: dict) -> dict:
    """Принимает JSON-совместимый контракт и возвращает статусы и модели Z3."""
    checks: list[dict] = []

    def verdict(status, reason, **details):
        return {"status": status, "reason": reason, "checks": checks, **details}

    def query(name, terms, expected, failure, variables, **details):
        solver = z3.Solver()
        solver.add(*terms)
        result = smt._check_with_status(solver)
        entry = {"query": name, "status": str(result), **details}
        checks.append(entry)
        if result == z3.unknown:
            entry["reason_unknown"] = solver.reason_unknown()
            return verdict("inconclusive", "solver_unknown")
        if result == z3.sat:
            model = solver.model()
            entry["model"] = {
                name: model.eval(value, model_completion=True).sexpr()
                for name, value in variables.items()
            }
        if result != expected:
            return verdict("invalid", failure)
        return None

    try:
        name = case["id"]
        args = case["arg_types"]
        kind = case["contract_kind"]
        return_type = case["return_type"]
        require(
            isinstance(name, str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", name) is not None,
            "expected nonempty case ID",
        )
        require(kind in ("exact", "property"), "contract_kind must be exact or property")
        require(
            isinstance(args, dict) and all(identifier(arg) for arg in args), "invalid argument name"
        )
        require(all(isinstance(t, str) for t in [*args.values(), return_type]), "invalid type")
        input_sizes = {arg: tuple_size(typ) for arg, typ in args.items()}
        return_size = tuple_size(return_type)
    except (KeyError, TypeError, ValueError) as error:
        return verdict("invalid", "invalid_case", details=str(error))

    if not isinstance(payload, dict):
        return verdict("invalid", "invalid_formula", details="expected a contract object")
    pre, post = payload.get("domain_constraints"), payload.get("postcondition")
    if (
        not isinstance(pre, list)
        or not all(isinstance(s, str) for s in pre)
        or not isinstance(post, str)
    ):
        return verdict("invalid", "invalid_formula", details="expected list[str] pre and str post")

    inputs = {arg: smt._make_var(arg, typ) for arg, typ in args.items()}
    ret = smt._make_var("ret", return_type)
    scope = {**inputs, "ret": ret}
    try:
        pre_formulas = [compile_formula(text, inputs, name) for text in pre]
        predicate, canonical_post, post_guards = compile_formula(post, scope, name)
        require(
            any(
                isinstance(node, ast.Name) and node.id == "ret"
                for node in ast.walk(ast.parse(post, mode="eval"))
            ),
            "post must mention ret",
        )
        canonical_pre = [canonical for _, canonical, _ in pre_formulas]
        if smt._strip_exhaustive_zero_split_constraints(canonical_pre) != canonical_pre:
            raise NormalizationChanged("p03 would remove complementary preconditions")
        augmented = scope.copy()
        smt._augment_scope_from_formulas(augmented, set(scope), [*canonical_pre, canonical_post])
        if (augmented.keys() - scope.keys()) & ARITY.keys():
            raise NormalizationChanged("p03 would infer a symbol shadowing a DSL call")
    except NormalizationChanged as error:
        return verdict("invalid", "normalization_changed", details=str(error))
    except (
        ValueError,
        SyntaxError,
        TypeError,
        AttributeError,
        NameError,
        RecursionError,
        OverflowError,
        z3.Z3Exception,
    ) as error:
        return verdict("invalid", "invalid_formula", details=str(error))

    domain = [term for term, _, _ in pre_formulas]
    rejection = query("pre_sat", domain, z3.sat, "unsatisfiable_pre", inputs)
    if rejection:
        return rejection

    for index, (_, _, guards) in enumerate(pre_formulas):
        for text, unsafe, variables in guards:
            rejection = query(
                "definedness",
                [*domain[:index], unsafe],
                z3.unsat,
                "unsafe_operation",
                variables,
                expression=text,
            )
            if rejection:
                return rejection
    for arg, size in input_sizes.items():
        if size is not None:
            rejection = query(
                "tuple_input_shape",
                [*domain, z3.Length(inputs[arg]) != size],
                z3.unsat,
                "invalid_tuple_shape",
                inputs,
                argument=arg,
            )
            if rejection:
                return rejection
    for text, unsafe, variables in post_guards:
        rejection = query(
            "definedness",
            [*domain, unsafe],
            z3.unsat,
            "unsafe_operation",
            variables,
            expression=text,
        )
        if rejection:
            return rejection

    rejection = query("post_sat", [*domain, predicate], z3.sat, "unsatisfiable_post", scope)
    if rejection:
        return rejection
    return_shape = z3.BoolVal(True)
    if return_size is not None:
        return_shape = z3.Length(ret) == return_size
        rejection = query(
            "tuple_return_shape",
            [*domain, predicate, z3.Not(return_shape)],
            z3.unsat,
            "invalid_tuple_shape",
            scope,
        )
        if rejection:
            return rejection

    rejection = query(
        "post_nontrivial",
        [*domain, return_shape, z3.Not(predicate)],
        z3.sat,
        "tautological_post",
        scope,
    )
    if rejection:
        return rejection

    # Если равенство уже задаёт значение, используем его как свидетельство существования.
    # Для общих отношений проверяем существование результата отдельно для каждого входа.
    exists = z3.Exists([ret], predicate)
    for term in predicate.children() if z3.is_and(predicate) else [predicate]:
        if z3.is_eq(term):
            left, right = term.children()
            if z3.eq(right, ret):
                left, right = right, left
            if z3.eq(left, ret) and not any(z3.eq(v, ret) for v in z3.z3util.get_vars(right)):
                exists = z3.substitute(predicate, (ret, right))
                break
    rejection = query("post_total", [*domain, z3.Not(exists)], z3.unsat, "partial_post", inputs)
    if rejection:
        return rejection
    if kind == "exact":
        other = z3.FreshConst(ret.sort())
        rejection = query(
            "post_unique",
            [*domain, predicate, z3.substitute(predicate, (ret, other)), ret != other],
            z3.unsat,
            "non_unique_post",
            {**scope, "ret#2": other},
        )
        if rejection:
            return rejection
    return verdict("valid", "validated")
