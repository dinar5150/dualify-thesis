"""Детерминированный синтетический benchmark без LLM-generated gold."""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def build_dataset(variants: int = 4) -> list[dict]:
    if variants < 1:
        raise ValueError("variants must be positive")
    rows = []
    for i in range(variants):
        n = i + 2
        # Каждое семейство целиком принадлежит одному split.
        cases = [
            ("affine", "dev", {"x": "int"}, "int",
             f"Return {n} times x plus 3. All integers are allowed.",
             f"return {n} * x + 3", [], f"ret == {n} * x + 3"),
            ("absolute_shift", "dev", {"x": "int"}, "int",
             f"Return the absolute difference between x and {n}. All integers are allowed.",
             f"return abs(x - {n})", [], f"ret == If(x >= {n}, x - {n}, {n} - x)"),
            ("cap", "dev", {"x": "int"}, "int",
             f"Reject negative x. Return x capped at {n}.",
             f"if x < 0:\n    raise ValueError()\nreturn min(x, {n})",
             ["x >= 0"], f"ret == If(x <= {n}, x, {n})"),
            ("range", "eval", {"x": "int"}, "bool",
             f"Return whether x belongs to the closed interval from {-n} to {n}. All integers are allowed.",
             f"return {-n} <= x <= {n}", [], f"ret == And(x >= {-n}, x <= {n})"),
            ("ordered_distance", "eval", {"lo": "int", "hi": "int"}, "int",
             f"Reject lo greater than hi. Return {n} times the difference hi minus lo.",
             f"if lo > hi:\n    raise ValueError()\nreturn {n} * (hi - lo)",
             ["lo <= hi"], f"ret == {n} * (hi - lo)"),
            ("fee", "eval", {"x": "int"}, "int",
             f"Reject negative x. Charge zero up to and including {n}; otherwise charge twice the excess.",
             f"if x < 0:\n    raise ValueError()\nreturn 0 if x <= {n} else 2 * (x - {n})",
             ["x >= 0"], f"ret == If(x <= {n}, 0, 2 * (x - {n}))"),
            ("clamp", "eval", {"x": "int"}, "int",
             f"Clamp x to the closed interval from {-n} to {n}. All integers are allowed.",
             f"return max({-n}, min(x, {n}))", [],
             f"ret == If(x < {-n}, {-n}, If(x > {n}, {n}, x))"),
            ("two_thresholds", "eval", {"x": "int", "y": "int"}, "bool",
             f"Return true exactly when x is at least {n} and y is strictly greater than x. All integers are allowed.",
             f"return x >= {n} and y > x", [], f"ret == And(x >= {n}, y > x)"),
        ]
        for family, split, args, typ, prose, body, pre, post in cases:
            name = f"{family}_{i:03d}"
            signature = f"def {name}(" + ", ".join(f"{a}: {t}" for a, t in args.items()) + f") -> {typ}"
            code = signature + ":\n" + "\n".join("    " + line for line in body.splitlines())
            rows.append(dict(id=name, family=family, split=split, arg_types=args,
                             return_type=typ, signature=signature, spec=prose, code=code,
                             gold=dict(domain_constraints=pre, postcondition=post)))
    return sorted(rows, key=lambda row: row["id"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--variants", type=int, default=4)
    args = parser.parse_args()
    if args.output.exists():
        raise SystemExit("Dataset already exists; choose a new path.")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(build_dataset(args.variants), indent=2) + "\n")


if __name__ == "__main__":
    main()
