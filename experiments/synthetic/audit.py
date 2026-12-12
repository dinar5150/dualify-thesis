"""Проверка синтетических задач до первого LLM-запроса."""

import argparse
import json
from itertools import product
from pathlib import Path

import z3

from dualify.phases.p03_smt_checking import _safe_eval
from experiments.synthetic.contracts import extraction, score
from experiments.synthetic.dataset import build_dataset
from experiments.synthetic.v4 import audit_dataset_v4


def audit_dataset(cases: list[dict]) -> dict:
    if isinstance(cases, list) and any(
        isinstance(case, dict) and case.get("dataset_version") == 4 for case in cases
    ):
        return audit_dataset_v4(cases)
    # Исполняем только Python, созданный нашим генератором, не произвольный JSON.
    if not cases or len(cases) % 8 or cases != build_dataset(len(cases) // 8):
        raise ValueError("Dataset must match build_dataset; edit the generator, not the JSON")
    checks = 0
    for case in cases:
        name = case["id"]
        gold = case["gold"]
        if score(case, gold)["status"] != "equivalent":
            raise ValueError(f"{name}: gold self-check failed")
        wrong = {**gold, "postcondition": f"Not({gold['postcondition']})"}
        if score(case, wrong)["status"] != "non_equivalent":
            raise ValueError(f"{name}: negative control failed")

        # Проверяем выполнимость домена и уникальность результата символически.
        contract = extraction(case, gold)
        variables = {arg: z3.Int(arg) for arg in case["arg_types"]}
        ret = z3.Int("ret") if case["return_type"] == "int" else z3.Bool("ret")
        scope = {**variables, "ret": ret}
        pre = z3.And(*[_safe_eval(f, scope, name) for f in contract.domain_constraints])
        post = _safe_eval(contract.postcondition, scope, name)
        other = z3.FreshConst(ret.sort())
        solver = z3.Solver()
        solver.set(timeout=5000)
        solver.add(pre)
        if solver.check() != z3.sat:
            raise ValueError(f"{name}: domain not proven satisfiable")
        solver.add(post, z3.substitute(post, (ret, other)), ret != other)
        if solver.check() != z3.unsat:
            raise ValueError(f"{name}: result not proven unique")

        # На конечной сетке проверяем домен, исключения и фактический возврат.
        namespace: dict = {}
        exec(compile(case["code"], name, "exec"), namespace)
        fn = namespace[name]
        # Включаем окрестность порогов, даже если variants большой.
        n = int(name.rsplit("_", 1)[1]) + 2
        values = sorted(set(range(-6, 7)) | {n - 1, n, n + 1, -n - 1, -n, -n + 1})
        for inputs in product(values, repeat=len(variables)):
            bindings = tuple((var, z3.IntVal(v)) for var, v in zip(variables.values(), inputs))
            allowed = z3.simplify(z3.substitute(pre, *bindings))
            if not (z3.is_true(allowed) or z3.is_false(allowed)):
                raise ValueError(f"{name}: undecided ground precondition")
            try:
                value = fn(*inputs)
            except ValueError:
                if not z3.is_false(allowed):
                    raise ValueError(f"{name}: valid input rejected: {inputs}")
            else:
                if not z3.is_true(allowed):
                    raise ValueError(f"{name}: invalid input accepted: {inputs}")
                if type(value) is not (int if case["return_type"] == "int" else bool):
                    raise ValueError(f"{name}: return type mismatch")
                result = z3.IntVal(value) if type(value) is int else z3.BoolVal(value)
                if not z3.is_true(z3.simplify(z3.substitute(post, *bindings, (ret, result)))):
                    raise ValueError(f"{name}: incorrect gold on {inputs}")
            checks += 1
    return {"cases": len(cases), "python_inputs_checked": checks, "passed": True}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    args = parser.parse_args()
    result = audit_dataset(json.loads(args.dataset.read_text()))
    print(json.dumps(result, indent=2))
    if not result["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
