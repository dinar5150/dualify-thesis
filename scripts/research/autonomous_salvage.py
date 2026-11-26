"""Preserve independent, typed postcondition clauses with no new model input."""

import argparse
import ast
import json
from contextlib import suppress
from pathlib import Path

import z3

from dualify.phases.p03_smt_checking import CaseSpec
from scripts.research.autonomous_live import prepare
from scripts.research.groq_runs import _write
from scripts.research.oracle_audit import translate
from scripts.research.oracle_comparison import TRANSLATION_ERRORS
from scripts.research.pipeline_audit import _load_cases, _read_archive


def preserve_boolean_clauses(
    case: CaseSpec, pre: list[str], post: str,
) -> tuple[str, list[str]] | None:
    """Return a weaker post only when it has at least one typed result clause."""
    root = ast.parse(post, mode="eval").body
    if not isinstance(root, ast.Call) or not isinstance(root.func, ast.Name):
        return None
    if root.func.id != "And" or root.keywords:
        return None
    if any(
        isinstance(node, ast.Name) and node.id == "ret"
        for clause in pre for node in ast.walk(ast.parse(clause, mode="eval"))
    ):
        return None
    if not prepare({"domain_constraints": pre, "postcondition": "True"},
                   set(case.arg_types))["syntax_ok"]:
        return None
    mixed = "".join(case.return_type.lower().split()) == "tuple[int,int,str]"
    try:
        translate(case, (pre, "True"), (pre, "True"), typed_tuple=mixed)
    except TRANSLATION_ERRORS:
        return None

    kept, removed = [], []
    for arg in root.args:
        formula = ast.unparse(arg)
        checked = prepare(
            {"domain_constraints": [], "postcondition": formula}, set(case.arg_types),
        )
        if not checked["syntax_ok"]:
            removed.append(formula)
            continue
        try:
            typed = translate(case, ([], "True"), ([], formula), typed_tuple=mixed).candidate_post
        except TRANSLATION_ERRORS:
            removed.append(formula)
            continue
        if z3.is_true(z3.simplify(typed)):
            removed.append(formula)
        else:
            kept.append(formula)
    if not removed or not kept:
        return None
    new_post = kept[0] if len(kept) == 1 else f"And({', '.join(kept)})"
    if not any(n.id == "ret" for n in ast.walk(ast.parse(new_post)) if isinstance(n, ast.Name)):
        return None
    return new_post, removed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--method", default="compact")
    args = parser.parse_args()
    root = Path.cwd()
    manifest, _, _, _ = _read_archive(root)
    cases = _load_cases(root, manifest)
    rows = json.loads(args.input.read_text())
    result = []
    for row in rows:
        if row["method"] != args.method:
            continue
        source = cases[row["benchmark_id"]]
        case = CaseSpec(source.benchmark_id, source.arg_types, source.return_type)
        pre, post = row.get("domain_constraints"), row.get("postcondition")
        change = None
        if isinstance(pre, list) and isinstance(post, str):
            with suppress(SyntaxError):
                change = preserve_boolean_clauses(case, pre, post)
        candidate = dict(row)
        if change:
            candidate.update(
                postcondition=change[0], removed_post_clauses=change[1], syntax_ok=True,
            )
        result.append({
            **candidate, "method": f"{args.method}-salvage",
            "slot_id": f"salvage-{row['slot_id']}", "source_slot_id": row["slot_id"],
        })
    _write(args.output, result)


if __name__ == "__main__":
    main()
