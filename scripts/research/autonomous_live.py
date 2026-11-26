"""Run matched inference-time DEV experiments and record every request for offline scoring."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import random
import re
import time
from pathlib import Path
from typing import Any

import requests

from dualify.formula_parser import extract_quantifier_binders, normalize_formula, validate_formula
from dualify.phases.p01_spec_to_logic import _ALLOWED_CALLS, extract_spec_logic
from dualify.phases.p02_code_to_logic import extract_code_logic
from scripts.research.dev_repair import remove_surplus_closers
from scripts.research.groq_runs import QWEN, Groq, _write, payload, request_body
from scripts.research.pipeline_audit import _load_cases, _read_archive, _transport

TEMPERATURE = 0.7
COMPACT_TOKENS = 640
NATIVE_TOKENS = 1024
SYSTEM = ({"role": "system", "content": "Return only a strict JSON object."},)
RULES = """Write a contract in the Dualify SMT formula language for the given source.
Return {"domain_constraints": ["predicate", ...], "postcondition": "predicate"}.
Conjoin the domain constraints. The domain contains only requirements for valid inputs;
do not restrict it to simplify the result. Prefer a precise postcondition; if exact output
requires an unavailable operation, give a guaranteed property of the result. Do not guess
missing rules. Do not return a tautology.

Use signature names; ret is the result. Use predicate calls And/Or/Not/Implies, If for
values, Length, Contains, PrefixOf, SuffixOf, Concat, Extract, abs via Abs, min and max.
Use >=, <=, ==, !=, +, -, *, /, %. Use d != 0 or d > 0 for any variable denominator.
Use each precondition as a separate string. Character tests can use s[i] == 'c'.
Index only in range. Quantify as ForAll([i], Implies(And(0 <= i, i < Length(xs)), P))
or Exists([i], And(0 <= i, i < Length(xs), P)); replace P with the actual predicate.
Do not use a universal conjunction of index bounds. Express tuple fields as ret[0],
ret[1], etc. Express an optional tuple's absent return as Length(ret) == 0. For
substring extraction use Extract(s, start, length), not Python slicing. Avoid
sum, len, .index, comprehensions, recursion, and helper functions in formulas.
Check balanced parentheses and return complete JSON. Do not include explanations."""


TYPE_GUIDANCE = """
Apply operator types before answering:
- % has integer dividend and divisor; Contains searches strings or sequences, not integers.
- Concat joins separate strings or separate sequences of the same type. It does not
  flatten a list of strings or implement Python join.
- Length has a string or sequence argument, never an integer.
- A condition in And/Or/Not/Implies is Boolean. Use If only with a Boolean condition
  and two branches of the same type.
- To describe a returned tuple, bind each projection. For sequences, explicitly
  distinguish an empty input, an empty result and an index outside the sequence.
- The consequent of a universally quantified implication states the property at one
  valid index. An existential requires bounds and the property simultaneously.
When a property cannot be expressed in this vocabulary, keep the independent,
source-supported clauses that can be expressed. Check each clause independently.
"""


def compact_prompt(signature: str, channel: str, source: str, *, typed: bool = False) -> str:
    heading = "Natural-language specification" if channel == "spec" else "Python implementation"
    guidance = TYPE_GUIDANCE if typed else ""
    return f"{RULES}{guidance}\n\nSignature:\n{signature}\n\n{heading}:\n{source}"


def string_literals(expression: str) -> tuple[str, ...]:
    parsed = ast.parse(expression.strip(), mode="eval")
    literals = sorted(
        (node.lineno, node.col_offset, node.value)
        for node in ast.walk(parsed)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    )
    return tuple(value for _, _, value in literals)


def prepare(raw: dict, names: set[str], *, fix_delimiters: bool = True) -> dict:
    pre = raw.get("domain_constraints")
    post = raw.get("postcondition")
    if not isinstance(pre, list) or not all(isinstance(item, str) for item in pre):
        return {"domain_constraints": None, "postcondition": None, "syntax_ok": False}
    if not isinstance(post, str):
        return {"domain_constraints": None, "postcondition": None, "syntax_ok": False}
    if fix_delimiters:
        pre = [remove_surplus_closers(item) for item in pre]
        post = remove_surplus_closers(post)
    pre = [normalize_formula(item) for item in pre]
    post = normalize_formula(post)
    allowed_calls = _ALLOWED_CALLS | {"Char", "String", "IndexOf"}
    errors = []
    for value in [*pre, post]:
        symbols = names | {"ret"} | extract_quantifier_binders(value)
        issues = validate_formula(value, symbols)
        errors.extend(issues)
        if not issues:
            errors.extend(
                f"unsupported call: {node.func.id}"
                for node in ast.walk(ast.parse(value.strip(), mode="eval"))
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id not in allowed_calls
            )
    return {
        "domain_constraints": pre, "postcondition": post, "syntax_ok": not errors,
        "formula_errors": errors,
    }


class NetworkBlocked(BaseException):
    """Keep infrastructure failures outside native repair and model-quality counts."""


def request(
    client: Groq, key: str, prompt: str, temperature: float, max_tokens: int,
) -> dict:
    for retry in range(3):
        try:
            return client.call(
                key, QWEN, prompt, temperature, SYSTEM, max_completion_tokens=max_tokens,
            )
        except (requests.RequestException, RuntimeError) as exc:
            status = str(exc)
            rate = re.search(r"HTTP 429 \((TPM|RPM|ITPM|OTPM)\)", status)
            if retry < 2 and rate:
                print(f"Minute quota for {key}; waiting for its reset", flush=True)
                time.sleep(61)
                continue
            message = status if isinstance(exc, RuntimeError) else type(exc).__name__
            raise NetworkBlocked(message) from exc
    raise AssertionError("retry loop exhausted")


class Native:
    def __init__(
        self, client: Groq, temperature: float, key: str, archived: list,
    ) -> None:
        self.client = client
        self.temperature = temperature
        self.key = key
        self.archived = archived
        self.calls: list[str] = []
        self.prompts: list[str] = []

    def generate_json(self, prompt: str, temperature: float = 0.0) -> dict:
        index = len(self.calls)
        self.prompts.append(hashlib.sha256(prompt.encode()).hexdigest())
        if index < len(self.archived) and self.archived[index][0] == prompt:
            self.calls.append(f"archive:{self.key}:{index + 1}")
            return self.archived[index][1] or {}
        self.calls.append(f"{self.key}-step{index + 1}")
        return payload(request(
            self.client, self.calls[-1], prompt, self.temperature if index == 0 else 0,
            NATIVE_TOKENS,
        ))


def paths(root: Path) -> tuple[dict, dict, dict]:
    manifest, records, raw_http, _ = _read_archive(root)
    cases = _load_cases(root, manifest)
    _, exchanges = _transport(manifest, records, raw_http)
    return manifest, cases, exchanges


def task_order(cases: dict, run: int, sample: int) -> list:
    pairs = [(case, channel) for case in cases.values() for channel in ("spec", "code")]
    random.Random(20261126 + 100 * run + sample).shuffle(pairs)
    return pairs


def compiled_candidate(source: str, arg_types: dict[str, str], return_type: str) -> dict | None:
    from scripts.research.autonomous_compile import extract_from_body

    generated = extract_from_body(source, arg_types, return_type)
    if generated is None:
        return None
    return {**prepare(generated, set(arg_types)), "compiler_scope": generated["scope"]}


def run_capture(
    output: Path, env: Path | None, run: int, variant: str, method: str, interval: float,
    samples: int, http_dir: Path | None = None,
) -> None:
    _, cases, exchanges = paths(Path.cwd())
    client = Groq(http_dir or output / "http", env, interval)
    client.preflight({QWEN})
    output.mkdir(parents=True, exist_ok=True)
    dest = output / "candidates.json"
    rows = json.loads(dest.read_text()) if dest.exists() else []
    completed = {
        (r["run"], r["input_variant"], r["method"], r["benchmark_id"], r["channel"], r["sample"]):
        r for r in rows
    }
    available: dict[str, Any] = {}
    if variant == "corrected":
        from scripts.research.autonomous_data import generation_cases

        corrected = generation_cases()
        available = {row["benchmark_id"]: row for row in corrected}
        assert available.keys() == cases.keys()
    for sample in range(samples):
        for case, channel in task_order(cases, run, sample):
            key = run, variant, method, case.benchmark_id, channel, sample
            if key in completed:
                continue
            original = case.informal_spec if channel == "spec" else case.function_source
            source = available[case.benchmark_id][f"corrected_{channel}"] if available else original
            assert isinstance(source, str)
            index = sorted(cases).index(case.benchmark_id)
            prefix = f"{method}-r{run}-{variant}-{index:02d}-{channel}-{sample}"
            trace: dict[str, Any] = {}
            compiled = (
                compiled_candidate(source, case.arg_types, case.return_type)
                if method == "hybrid" and channel == "code" else None
            )
            if compiled is not None:
                contract = compiled
                calls = []
                trace["origin"] = "source_compiler"
            elif method in {"compact", "typed", "hybrid"}:
                prompt = compact_prompt(case.signature, channel, source, typed=method == "typed")
                prior_method = "compact" if method == "hybrid" and run == 0 else method
                prior_key = run, "original", prior_method, case.benchmark_id, channel, sample
                prior = completed.get(prior_key)
                shared = source == original and prior is not None and variant == "corrected"
                call_id = prior["call_ids"][0] if shared else prefix
                response = request(client, call_id, prompt, TEMPERATURE, COMPACT_TOKENS)
                raw = payload(response)
                contract = prepare(raw, set(case.arg_types))
                calls = [call_id]
                trace["raw_candidate"] = raw
                trace["shared_original_request"] = shared
                trace["request_sha256"] = hashlib.sha256(
                    json.dumps(request_body(QWEN, prompt, TEMPERATURE, SYSTEM, COMPACT_TOKENS),
                               sort_keys=True).encode()
                ).hexdigest()
            else:
                source_slot = f"{case.benchmark_id}:{channel}:treatment:{sample + 1}"
                archive = exchanges[source_slot] if run == 0 else []
                adapter = Native(client, 0.7, prefix, archive)
                extract = extract_spec_logic if channel == "spec" else extract_code_logic
                result = extract(
                    adapter, case.benchmark_id, case.signature, source, case.return_type,
                    extra_context=case.extra_context, arg_types=case.arg_types,
                )
                contract = {
                    "domain_constraints": result.domain_constraints,
                    "postcondition": result.postcondition,
                    "syntax_ok": prepare({
                        "domain_constraints": result.domain_constraints,
                        "postcondition": result.postcondition,
                    }, set(case.arg_types))["syntax_ok"],
                }
                calls = adapter.calls
                trace["extractor_trace"] = result.extraction_trace
                trace["prompt_sha256"] = adapter.prompts
            row = {
                "slot_id": prefix, "benchmark_id": case.benchmark_id, "channel": channel,
                "run": run, "sample": sample, "input_variant": variant, "method": method,
                "call_ids": calls, **contract, **trace,
            }
            rows.append(row)
            completed[key] = row
            _write(dest, rows)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    p.add_argument("--env", type=Path)
    p.add_argument("--run", type=int, default=0)
    p.add_argument("--samples", type=int, choices=(1, 2, 3, 4), default=4)
    p.add_argument("--input", choices=("original", "corrected"), default="original")
    p.add_argument("--method", choices=("compact", "typed", "native", "hybrid"), default="compact")
    p.add_argument("--http-dir", type=Path)
    p.add_argument("--interval", type=float, default=8)
    args = p.parse_args()
    try:
        run_capture(args.output, args.env, args.run, args.input, args.method,
                    args.interval, args.samples, args.http_dir)
    except NetworkBlocked as error:
        p.exit(1, f"Groq blocked; completed slots remain resumable. {error}\n")


if __name__ == "__main__":
    main()
