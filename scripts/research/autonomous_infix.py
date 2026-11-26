"""Normalize unambiguous infix Boolean tokens without changing model prompts."""

import ast
import io
import tokenize

from dualify.formula_parser import normalize_formula
from dualify.phases.p03_smt_checking import _canonicalize_expression
from scripts.research.autonomous_live import prepare, string_literals
from scripts.research.dev_repair import remove_surplus_closers


def normalize_infix(formula: str) -> str:
    operators = {"&&": "and", "||": "or", "And": "and", "Or": "or"}
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(formula.strip()).readline))
    except (IndentationError, tokenize.TokenError):
        return formula
    lowered: list[tuple[int, str]] = []
    changed = False
    position = 0
    while position < len(tokens):
        token = tokens[position]
        kind, word = token.type, token.string
        if word in {"&", "|"} and position + 1 < len(tokens):
            following = tokens[position + 1]
            if following.string == word and following.start == token.end:
                word += following.string
                position += 1
        previous_kind, previous_word = lowered[-1] if lowered else (None, "")
        after_operand = (
            previous_word in {")", "]"} or previous_kind in {tokenize.NUMBER, tokenize.STRING}
            or previous_kind == tokenize.NAME and previous_word not in {"and", "or", "not"}
        )
        if word in operators and kind in {tokenize.OP, tokenize.NAME} and after_operand:
            kind, word = tokenize.NAME, operators[word]
            changed = True
        lowered.append((kind, word))
        position += 1
    if not changed:
        return formula
    expression = tokenize.untokenize(lowered).strip()
    try:
        parsed = ast.parse(expression, mode="eval")
    except SyntaxError:
        return formula
    if any(isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp))
           for node in ast.walk(parsed)):
        return formula
    return normalize_formula(expression)


def with_infix(rows: list[dict], method: str, signatures: dict[str, dict]) -> list[dict]:
    result = []
    for row in rows:
        if row["method"] != method:
            continue
        candidate = {**row, "method": f"{method}-infix", "slot_id": f"infix-{row['slot_id']}",
                     "source_slot_id": row["slot_id"]}
        raw = row.get("raw_candidate")
        if isinstance(raw, dict) and isinstance(raw.get("postcondition"), str):
            pre, post = raw.get("domain_constraints"), raw["postcondition"]
            if isinstance(pre, list) and all(isinstance(item, str) for item in pre):
                original = [remove_surplus_closers(item) for item in [*pre, post]]
                lowered = [normalize_infix(item) for item in original]
                if original != lowered:
                    names = set(signatures[row["benchmark_id"]]["arg_types"])
                    normalized = prepare({
                        "domain_constraints": lowered[:-1], "postcondition": lowered[-1],
                    }, names)
                    if normalized["syntax_ok"]:
                        expressions = [*normalized["domain_constraints"],
                                       normalized["postcondition"]]
                        try:
                            unchanged = all(
                                string_literals(text) == string_literals(
                                    _canonicalize_expression(text, row["benchmark_id"]),
                                )
                                for text in expressions
                            )
                        except SyntaxError:
                            unchanged = False
                        if unchanged:
                            candidate.update(normalized, infix_normalized=True)
        result.append(candidate)
    return result
