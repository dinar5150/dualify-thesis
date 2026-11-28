"""Generate and select eight dependent contracts from one DEV specification."""

import argparse
import random
from pathlib import Path

from scripts.research.autonomous_data import generation_cases
from scripts.research.autonomous_live import (
    RULES,
    TEMPERATURE,
    NetworkBlocked,
    request,
)
from scripts.research.groq_runs import QWEN, Groq

CANDIDATES = 8
RUNS = 2
MAX_OUTPUT_TOKENS = 1000
SINGLE_FORMAT = (
    'Write a contract in the Dualify SMT formula language for the given source.\n'
    'Return {"domain_constraints": ["predicate", ...], "postcondition": "predicate"}.'
)
JOINT_FORMAT = """Generate eight possible contracts in the Dualify SMT formula language.
Return a single JSON object with exactly eight contracts in "candidates" followed by
"selected", the 1-based position of the one contract you would return for this source.
Each contract is an object with "domain_constraints" (an array of predicate strings)
and "postcondition" (one predicate string).

Start with your best first attempt. Explore genuinely different approaches in later slots.
For an unambiguous property, alternative formulations may be logically equivalent.
Avoid superficial renaming or duplicating a candidate when a different approach is possible.
Do not invent facts or remove explicit requirements for diversity. If the source supports
different readings, try them in different slots. Keep each candidate concise.
Before writing "selected", compare all eight against the source and type signature.
Check domains, boundary cases, function arity, and whether the result is constrained.
Choose the candidate you believe is the most accurate contract for the stated task."""


PYTHON_BRIDGE = """For each position, write a Python implementation of the specification,
then derive this position's contract from that implementation. A later system will use one
position and you do not know which; make each pair stand on its own. Try different
implementations or plausible source-supported interpretations. As the first field in
each candidate object, include "python_body", a string containing only the Python
function body for the given signature. Then write its domain_constraints and
postcondition. Omit repeated signatures and docstrings. Use compact JSON with no
formatting whitespace and concise bodies so that all eight pairs and the selection fit."""

COUNTEREXAMPLE_CHECK = (
    "Before emitting each contract, use only the specification and signature to look for an "
    "allowed input and an output that the contract allows but the specification forbids. "
    "If you find one, strengthen the formula to rule it out. Try a different formulation of a key "
    "requirement in later positions. Perform the checks silently and return only the JSON."
)


def add_prompt_mode(parser: argparse.ArgumentParser) -> None:
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--via-python", dest="prompt_mode", action="store_const", const="python",
                      default="direct")
    mode.add_argument("--counterexample-check", dest="prompt_mode", action="store_const",
                      const="counterexample")


def joint_prompt(signature: str, spec: str, *, prompt_mode: str = "direct") -> str:
    if not RULES.startswith(SINGLE_FORMAT):
        raise ValueError("The compact prompt header changed")
    rules = JOINT_FORMAT + RULES[len(SINGLE_FORMAT):]
    addendum = {"direct": "", "python": PYTHON_BRIDGE, "counterexample": COUNTEREXAMPLE_CHECK}[
        prompt_mode
    ]
    if addendum:
        rules += "\n\n" + addendum
    return f"{rules}\n\nSignature:\n{signature}\n\nNatural-language specification:\n{spec}"


def parse_batch(reply: dict) -> tuple[list[dict], int | None]:
    entries = reply.get("candidates")
    entries = entries[:CANDIDATES] if isinstance(entries, list) else []
    selected = reply.get("selected")
    fields = list(reply)
    index = (selected - 1 if type(selected) is int and 1 <= selected <= len(entries)
             and isinstance(entries[selected - 1], dict)
             and fields.index("candidates") < fields.index("selected") else None)
    contracts = [entry if isinstance(entry, dict) else {} for entry in entries]
    return contracts + [{} for _ in range(CANDIDATES - len(entries))], index


def batch_id(run: int, index: int) -> str:
    return f"joint8-r{run}-{index:02d}"


def ordered_cases() -> list[dict]:
    return sorted(generation_cases(), key=lambda row: row["benchmark_id"])


def capture(
    output: Path, env: Path | None, interval: float, tokens: int, runs: int, *,
    prompt_mode: str = "direct",
) -> None:
    cases = ordered_cases()
    client = Groq(output, env, interval)
    client.preflight({QWEN})
    for run in range(runs):
        order = list(enumerate(cases))
        random.Random(20261127 + run).shuffle(order)
        for index, case in order:
            prompt = joint_prompt(
                case["signature"], case["corrected_spec"], prompt_mode=prompt_mode,
            )
            request(client, batch_id(run, index), prompt, TEMPERATURE, tokens)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--env", type=Path)
    parser.add_argument("--interval", type=float, default=12)
    parser.add_argument("--max-output-tokens", type=int, default=MAX_OUTPUT_TOKENS)
    parser.add_argument("--runs", type=int, choices=(1, 2), default=RUNS)
    add_prompt_mode(parser)
    args = parser.parse_args()
    try:
        capture(args.output, args.env, args.interval, args.max_output_tokens, args.runs,
                prompt_mode=args.prompt_mode)
    except NetworkBlocked as error:
        parser.exit(1, f"Groq blocked; completed batches remain resumable. {error}\n")


if __name__ == "__main__":
    main()
