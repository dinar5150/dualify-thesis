"""Translate three small Python expression shapes supported by the existing SMT vocabulary."""

import ast
from typing import Any


def _element(source: ast.expr, variable: str) -> int | None:
    match source:
        case ast.Subscript(value=ast.Name(id=name), slice=ast.Constant(value=n)):
            if name == variable and type(n) is int and 0 <= n < 2:
                return n
    return None


def _body_value(source: str, variable: str) -> ast.expr | None:
    try:
        module = ast.parse(source)
    except SyntaxError:
        return None
    match module.body:
        case [ast.FunctionDef(decorator_list=[], body=body, args=args)] if (
            [arg.arg for arg in args.args] == [variable]
            and not (
                args.defaults or args.posonlyargs or args.vararg or args.kwonlyargs or args.kwarg
            )
        ):
            if ast.get_docstring(module.body[0]) is not None:
                body = body[1:]
            match body:
                case [ast.Return(value=expr)]:
                    return expr
    return None


def extract_from_body(
    source: str, arg_types: dict[str, str], return_type: str,
) -> dict[str, Any] | None:
    """Use only the provided code and declared types. Abstain for every other shape."""
    if len(arg_types) != 1:
        return None
    variable, kind = next(iter(arg_types.items()))
    kind = kind.replace(" ", "").lower()
    result_type = return_type.replace(" ", "").lower()
    if variable == "ret":
        return None
    expr = _body_value(source, variable)
    match expr:
        case ast.Tuple(elts=[a, b]) if kind == result_type == "tuple[int,int]":
            x, y = _element(a, variable), _element(b, variable)
            if x is not None and y is not None:
                return {
                    "domain_constraints": [],
                    "postcondition": f"And(ret[0] == {variable}[{x}], ret[1] == {variable}[{y}])",
                    "scope": "exact_for_declared_tuple_type",
                }
        case ast.BinOp(
            left=ast.Call(func=ast.Name(id="sum"), args=[ast.Name(id=x)], keywords=[]),
            op=ast.Div(),
            right=ast.Call(func=ast.Name(id="len"), args=[ast.Name(id=y)], keywords=[]),
        ) if kind == "list[float]" and result_type == "float" and x == y == variable:
            if variable in {"sum", "len", "ret"}:
                return None
            bound = "k" if variable != "k" else "i"
            guard = f"0 <= {bound}, {bound} < Length({variable})"
            symbol = f"{variable}[{bound}]"
            lower = f"Exists([{bound}], And({guard}, {symbol} <= ret))"
            upper = f"Exists([{bound}], And({guard}, ret <= {symbol}))"
            return {
                "domain_constraints": [f"Length({variable}) > 0"],
                "postcondition": f"And({lower}, {upper})",
                "scope": "real_mean_range",
            }
        case ast.ListComp(
            elt=ast.Subscript(
                value=ast.Name(id=row),
                slice=ast.Slice(
                    lower=None,
                    upper=ast.Call(
                        func=ast.Attribute(value=ast.Name(id=index_of), attr="index"),
                        args=[ast.Constant(value=separator)], keywords=[],
                    ),
                    step=None,
                ),
            ),
            generators=[ast.comprehension(
                target=ast.Name(id=target), iter=ast.Name(id=sequence), ifs=[], is_async=0,
            )],
        ) if kind == result_type == "list[str]" and row == index_of == target and (
            sequence == variable and isinstance(separator, str) and len(separator) == 1
            and separator.isascii() and separator.isprintable() and separator != ";"
        ):
            bound = "k" if variable != "k" else "i"
            before, after = f"{variable}[{bound}]", f"ret[{bound}]"
            literal = repr(separator)
            cond = f"And(0 <= {bound}, {bound} < Length({variable}))"
            pre = f"ForAll([{bound}], Implies({cond}, Contains({before}, {literal})))"
            property_ = (
                f"And(PrefixOf({after}, {before}), Not(Contains({after}, {literal})), "
                f"PrefixOf(Concat({after}, {literal}), {before}))"
            )
            return {
                "domain_constraints": [pre],
                "postcondition": (
                    f"And(Length(ret) == Length({variable}), "
                    f"ForAll([{bound}], Implies({cond}, {property_})))"
                ),
                "scope": "exact",
            }
    return None
