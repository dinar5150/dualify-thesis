"""Допуск выражений Dataset v4 перед переводом штатным Dualify."""

from __future__ import annotations

import ast
import keyword
import re

import z3

from dualify.phases import p03_smt_checking as smt

ARITY = {
    "And": (2, None),
    "Or": (2, None),
    "Not": (1, 1),
    "Implies": (2, 2),
    "If": (3, 3),
    "Abs": (1, 1),
    "min": (2, 2),
    "max": (2, 2),
    "Length": (1, 1),
    "Concat": (2, None),
    "Extract": (3, 3),
    "Contains": (2, 2),
    "Unit": (1, 1),
    "String": (1, 1),
    "Char": (1, 1),
    "RealVal": (1, 1),
    "IntVal": (1, 1),
    "BoolVal": (1, 1),
    "ForAll": (2, 2),
    "Exists": (2, 2),
}
BOOL, INT, REAL, STRING = z3.BoolSort(), z3.IntSort(), z3.RealSort(), z3.StringSort()
SCALARS = {"int", "bool", "float", "str"}


class NormalizationChanged(ValueError):
    """Штатный перевод меняет структуру предиката."""


def identifier(name: object) -> bool:
    return (
        isinstance(name, str)
        and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) is not None
        and not keyword.iskeyword(name)
        and name not in {*ARITY, "ret", "True", "False"}
    )


def tuple_size(kind: str) -> int | None:
    if kind in SCALARS or re.fullmatch(r"List\[(int|bool|float|str)\]", kind):
        return None
    if re.fullmatch(r"Tuple\[(int|bool|float|str)(,\s*\1)*\]", kind):
        return kind.count(",") + 1
    raise ValueError(f"unsupported type: {kind}")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def call(node: ast.AST, name: str) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name


def integer(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and type(node.value) is int


def scalar_literal(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) or (
        isinstance(node, ast.UnaryOp) and scalar_literal(node.operand)
    )


def numeric(sort: z3.SortRef) -> bool:
    return sort in (INT, REAL)


def seq(sort: z3.SortRef) -> bool:
    return isinstance(sort, z3.SeqSortRef)


def compile_formula(formula: str, scope: dict, case_id: str) -> tuple:
    """Возвращает предикат, канонический текст и обязательства определённости."""
    require(isinstance(formula, str) and 0 < len(formula.strip()) <= 4000, "invalid formula text")
    tree = ast.parse(formula, mode="eval")
    obligations = []

    def lower(node, variables):
        return smt._safe_eval(ast.unparse(node), variables, case_id)

    def guard(test, node, variables, conditions):
        context = [lower(condition, variables) for condition in conditions]
        obligations.append((ast.unparse(node), z3.And(*context, z3.Not(test)), variables))

    def visit(node, variables, conditions=(), quantified=False):
        def read(child, with_conditions=conditions):
            return visit(child, variables, with_conditions, quantified)

        if isinstance(node, ast.Name):
            require(node.id in variables, f"undeclared or out-of-scope name: {node.id}")
            return variables[node.id].sort()
        if isinstance(node, ast.Constant):
            if type(node.value) is bool:
                return BOOL
            if integer(node) and abs(node.value) <= 1_000_000:
                return INT
            if isinstance(node.value, str) and all(32 <= ord(ch) <= 126 for ch in node.value):
                return STRING
            raise ValueError("use bounded integer literals and explicit RealVal('decimal')")
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            kind = read(node.operand)
            require(numeric(kind), "unary arithmetic expects a number")
            return kind
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            left, right = read(node.left), read(node.comparators[0])
            if isinstance(node.ops[0], (ast.Eq, ast.NotEq)):
                require(
                    left == right or (numeric(left) and numeric(right)), "incompatible equality"
                )
            else:
                require(
                    isinstance(node.ops[0], (ast.Lt, ast.LtE, ast.Gt, ast.GtE))
                    and numeric(left)
                    and numeric(right),
                    "comparison expects numbers",
                )
            return BOOL
        if isinstance(node, ast.BinOp):
            left, right = read(node.left), read(node.right)
            op = node.op
            require(numeric(left) and numeric(right), "arithmetic expects numbers")
            if isinstance(op, ast.Mult):
                require(
                    scalar_literal(node.left)
                    or scalar_literal(node.right)
                    or call(node.left, "RealVal")
                    or call(node.right, "RealVal"),
                    "multiplication needs a numeric constant",
                )
            if isinstance(op, (ast.Div, ast.FloorDiv, ast.Mod)):
                if isinstance(op, ast.Div):
                    require(REAL in (left, right), "use // for integer division")
                else:
                    require(left == right == INT, "// and % expect integer operands")
                denominator = lower(node.right, variables)
                if isinstance(op, ast.FloorDiv) and not z3.is_int(denominator):
                    require(
                        z3.is_int(lower(node.left, variables)),
                        "constant integer division needs an explicit IntVal operand",
                    )
                test = denominator > 0
                if isinstance(op, ast.Div):
                    test = denominator != 0
                guard(
                    z3.BoolVal(test) if isinstance(test, bool) else test,
                    node,
                    variables,
                    conditions,
                )
            else:
                require(isinstance(op, (ast.Add, ast.Sub, ast.Mult)), "unsupported arithmetic")
            return REAL if REAL in (left, right) else INT
        if isinstance(node, ast.Subscript):
            kind = read(node.value)
            require(seq(kind) and read(node.slice) == INT, "indexing expects a sequence and an Int")
            sequence, index = lower(node.value, variables), lower(node.slice, variables)
            guard(z3.And(index >= 0, index < z3.Length(sequence)), node, variables, conditions)
            return kind.basis()

        require(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name), "unsupported DSL AST"
        )
        name, args = node.func.id, node.args
        require(name in ARITY and not node.keywords, f"unsupported call: {name}")
        low, high = ARITY[name]
        require(len(args) >= low and (high is None or len(args) <= high), f"wrong arity: {name}")
        if name in {"ForAll", "Exists"}:
            binder, body = args
            require(
                not quantified
                and isinstance(binder, ast.List)
                and len(binder.elts) == 1
                and isinstance(binder.elts[0], ast.Name),
                "expected one binder without nesting",
            )
            variable = binder.elts[0].id
            require(
                identifier(variable) and variable not in variables and variable != "ret",
                "binder shadows a declared or reserved name",
            )
            if name == "ForAll":
                require(
                    call(body, "Implies") and len(body.args) == 2, "ForAll needs guarded Implies"
                )
                bounds = body.args[0]
                require(call(bounds, "And") and len(bounds.args) == 2, "ForAll needs two bounds")
                lower_bound, upper_bound = bounds.args
            else:
                require(
                    call(body, "And") and len(body.args) == 3,
                    "Exists needs two bounds and a predicate",
                )
                lower_bound, upper_bound = body.args[:2]
            require(
                ast.unparse(lower_bound) == f"0 <= {variable}", "expected lower bound 0 <= binder"
            )
            require(
                isinstance(upper_bound, ast.Compare)
                and isinstance(upper_bound.left, ast.Name)
                and upper_bound.left.id == variable
                and len(upper_bound.ops) == 1
                and isinstance(upper_bound.ops[0], ast.Lt),
                "expected upper bound binder < limit",
            )
            limit = upper_bound.comparators[0]
            require(
                (integer(limit) and limit.value >= 0)
                or (
                    call(limit, "Length")
                    and len(limit.args) == 1
                    and isinstance(limit.args[0], ast.Name)
                    and limit.args[0].id in variables
                ),
                "limit must be a nonnegative literal or Length of a declared sequence",
            )
            inner = {**variables, variable: z3.Int(variable)}
            require(visit(body, inner, conditions, True) == BOOL, "quantifier needs a Boolean body")
            return BOOL
        if name == "And":
            for index, arg in enumerate(args):
                require(
                    read(arg, (*conditions, *args[:index])) == BOOL, "And expects Boolean operands"
                )
            return BOOL
        if name in {"Implies", "If"}:
            require(read(args[0]) == BOOL, f"{name} expects a Boolean condition")
            then = read(args[1], (*conditions, args[0]))
            if name == "Implies":
                require(then == BOOL, "Implies expects a Boolean conclusion")
                return BOOL
            otherwise = ast.Call(func=ast.Name(id="Not"), args=[args[0]], keywords=[])
            require(
                then == read(args[2], (*conditions, otherwise)), "If branches need the same sort"
            )
            return then

        kinds = [read(arg) for arg in args]
        if name in {"Or", "Not"}:
            require(all(kind == BOOL for kind in kinds), f"{name} expects Boolean operands")
            return BOOL
        if name in {"Abs", "min", "max"}:
            require(
                all(numeric(kind) and kind == kinds[0] for kind in kinds),
                "expected one numeric sort",
            )
            return kinds[0]
        if name in {"String", "Char", "RealVal", "IntVal", "BoolVal"}:
            value = args[0]
            if name == "IntVal":
                require(
                    scalar_literal(value) and kinds[0] == INT, "IntVal expects an integer literal"
                )
                return INT
            if name == "BoolVal":
                require(
                    isinstance(value, ast.Constant) and kinds[0] == BOOL,
                    "BoolVal expects a literal",
                )
                return BOOL
            require(
                isinstance(value, ast.Constant) and kinds[0] == STRING,
                f"{name} expects quoted text",
            )
            if name == "Char":
                require(len(value.value) == 1, "Char expects one character")
                return z3.CharSort()
            if name == "RealVal":
                require(
                    re.fullmatch(r"-?\d{1,12}(?:\.\d{1,12})?", value.value) is not None,
                    "RealVal expects exact decimal text",
                )
                return REAL
            return STRING
        if name == "Unit":
            require(
                kinds[0] in (BOOL, INT, REAL, STRING) and not scalar_literal(args[0]),
                "Use a typed scalar inside Unit",
            )
            return z3.SeqSort(kinds[0])
        kind = kinds[0]
        require(seq(kind), f"{name} expects a sequence")
        if name == "Length":
            return INT
        if name == "Extract":
            require(kinds[1:] == [INT, INT], "Extract expects Int offset and length")
            sequence, offset, count = [lower(arg, variables) for arg in args]
            guard(
                z3.And(offset >= 0, count >= 0, offset + count <= z3.Length(sequence)),
                node,
                variables,
                conditions,
            )
            return kind
        require(all(other == kind for other in kinds), f"{name} expects the same sequence sorts")
        return BOOL if name == "Contains" else kind

    require(visit(tree.body, scope) == BOOL, "formula must be Boolean")
    expected = ast.parse(formula, mode="eval")
    for node in ast.walk(expected):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.FloorDiv):
            node.op = ast.Div()
    canonical = smt._canonicalize_expression(formula, case_id)
    if ast.dump(expected) != ast.dump(ast.parse(canonical, mode="eval")):
        raise NormalizationChanged(f"{formula} -> {canonical}")
    value = smt._safe_eval(formula, scope, case_id)
    if isinstance(value, bool):
        value = z3.BoolVal(value)
    require(z3.is_bool(value), "Z3 formula must be Boolean")
    return value, canonical, obligations
