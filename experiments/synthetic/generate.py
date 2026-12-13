"""Генерация кандидатов через Groq. Каждый успешный HTTP-ответ сохраняется."""

import argparse
import hashlib
import json
import os
import random
import time
from pathlib import Path

import requests
from dotenv import load_dotenv

from experiments.synthetic.audit import audit_dataset

CHANNELS = ("spec", "code")
METHODS = ("single", "independent", "joint")
K = 8
URL = "https://api.groq.com/openai/v1/chat/completions"
RULES = """Translate the given source into precise formal contracts.
Use only the declared arguments and ret (the return value).
domain_constraints is a list of input-validity predicates, empty if unrestricted.
postcondition is one Boolean formula specifying the exact return value.
Use integer literals, True, False, +, -, multiplication by an integer constant,
==, !=, <, <=, >, >=, And(...), Or(...), Not(...), Implies(a,b),
If(condition,then,else), Abs(x), min(a,b), max(a,b).
Use And for chained comparisons; do not use Python and/or/not, division,
quantifiers, strings, helper variables, or calls to the original function.
Each candidate must have domain_constraints, postcondition, and confidence
(a self-estimated number between 0 and 1). Do not invent input constraints.
Return JSON only."""
V4_RULES = """Translate the given source into a Dataset v4 contract.
Use declared inputs in domain_constraints and declared inputs and ret in postcondition.
Use explicit Boolean connectives And, Or, Not, Implies, If, numeric comparisons,
linear arithmetic, Abs, min and max. Use one comparison at a time.
Use // and % with proven positive Int divisors, or / for Real with nonzero divisor.
Write exact decimals as RealVal('0.5'), and typed string literals as String('text').
Use Length, bounded nonnegative indexing, Concat, Extract(sequence, offset, length),
and Contains: for a string needle use a string variable or a quoted literal,
for a sequence element use Unit(typed_element) such as Unit(IntVal(3)).
For a string character use Char('A'). Use ret on the left in return equalities.
Preserve declared tuple lengths with explicit constraints if needed.
Only bounded quantifiers: ForAll([i], Implies(And(0 <= i, i < Length(xs)), body))
or Exists([i], And(0 <= i, i < Length(xs), body)). Use fresh binders."""
V4_MULTI = """Each candidate must have domain_constraints (array), postcondition (one Boolean
formula), and confidence (self-estimated number from 0 to 1). Do not invent
input constraints. Return JSON only."""


def prompt(case: dict, channel: str, count: int) -> str:
    if channel not in CHANNELS or count not in (1, K):
        raise ValueError("unsupported experiment condition")
    instruction = (
        f"Return exactly {count} candidates in a JSON object with a candidates array. "
        'Example shape: {"candidates": [{"domain_constraints": [], '
        '"postcondition": "ret == x", "confidence": 0.8}]}.'
    )
    if count > 1:
        instruction += (
            " Generate your best attempt first, then explore distinct semantically "
            "plausible formulations. Do not remove requirements just for diversity. "
            "Keep the original generation order; do not sort by confidence."
        )
    source = case[channel]
    # Gold и второй канал намеренно не входят в запрос.
    rules = RULES
    if case.get("dataset_version") == 4:
        kind = case["contract_kind"]
        target = {
            "exact": "Specify exactly one return value for each allowed input.",
            "property": "Specify the stated property, which may allow multiple return values.",
        }[kind]
        if count == 1:
            label = "Specification" if channel == "spec" else "Python implementation"
            return (
                f"{V4_RULES}\n{target}\n"
                "Return JSON only with one object in the candidates array. The sole candidate "
                "must contain domain_constraints (an array), postcondition (one Boolean "
                "expression), and reasoning (one or two sentences explaining the contract from "
                "this input). Do not invent input constraints."
                f"\n\nSignature:\n{case['signature']}\n\n{label}:\n{source}"
            )
        rules = f"{V4_RULES}\n{V4_MULTI}\n{target}"
    return f"{rules}\n{instruction}\n\nSignature:\n{case['signature']}\n\nSource:\n{source}"


def plan(cases: list[dict], config: dict) -> list[dict]:
    jobs = []
    for case in cases:
        if case["split"] != config["split"]:
            continue
        for channel in config["channels"]:
            for method in config["methods"]:
                for slot in range(K if method == "independent" else 1):
                    count = K if method == "joint" else 1
                    jobs.append({
                        "id": f"{case['id']}__{channel}__{method}__{slot}",
                        "case_id": case["id"], "channel": channel, "method": method,
                        "slot": slot, "count": count, "prompt": prompt(case, channel, count),
                    })
    random.Random(config["seed"]).shuffle(jobs)
    return jobs


def request_body(job: dict, config: dict) -> dict:
    body = {
        "model": config["model"],
        "messages": [{"role": "user", "content": job["prompt"]}],
        "temperature": config["temperature"],
        "top_p": 1,
        "max_completion_tokens": (
            config["joint_tokens"] if job["count"] == K else config["single_tokens"]
        ),
        "response_format": {"type": "json_object"},
        "stream": False,
    }
    if config["reasoning_effort"] is not None:
        body["reasoning_effort"] = config["reasoning_effort"]
    return body


def save_json(path: Path, data: object) -> None:
    # Не оставляем наполовину записанный JSON при прерывании.
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


def load_json(path: Path):
    return json.loads(path.read_text())


def dataset_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def generate(dataset: Path, output: Path, config: dict, interval: float) -> None:
    cases = load_json(dataset)
    audit = audit_dataset(cases)
    if not audit["passed"]:
        raise ValueError(f"Dataset v4 failed validation: {audit['validation']}")
    config = {**config, "dataset_sha256": dataset_hash(dataset),
              "generator_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    jobs = plan(cases, config)
    if not jobs:
        raise ValueError("No matching tasks")
    output.mkdir(parents=True, exist_ok=True)
    records = output / "requests"
    records.mkdir(exist_ok=True)
    manifest = output / "manifest.json"
    if manifest.exists():
        if load_json(manifest) != config:
            raise ValueError("Run configuration changed; choose another output directory")
    else:
        if any(records.iterdir()):
            raise ValueError("Existing records without manifest")
        save_json(manifest, config)
        save_json(output / "audit.json", audit)

    load_dotenv()
    key = os.environ.get("GROQ_API_KEY")
    if not key:
        raise SystemExit("Set GROQ_API_KEY in environment or .env")
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    for index, job in enumerate(jobs, 1):
        path = records / f"{job['id']}.json"
        body = request_body(job, config)
        if path.exists():
            if load_json(path)["request"] != body:
                raise ValueError(f"Stored request differs: {job['id']}")
            continue

        started = time.monotonic()
        try:
            response = requests.post(URL, json=body, headers=headers, timeout=90, allow_redirects=False)
        except requests.RequestException as error:
            record = {"job_id": job["id"], "error": type(error).__name__,
                      "seconds": time.monotonic() - started}
            with (output / "failed_requests.jsonl").open("a") as log:
                log.write(json.dumps(record) + "\n")
            raise SystemExit("Network error; resume with the same command.") from None
        record = {"job_id": job["id"], "request": body, "http_status": response.status_code,
                  "seconds": time.monotonic() - started,
                  "response_text": response.text.replace(key, "<REDACTED>")}
        if response.status_code != 200:
            record["retry_after"] = response.headers.get("Retry-After")
            with (output / "failed_requests.jsonl").open("a") as log:
                log.write(json.dumps(record, ensure_ascii=False) + "\n")
            raise SystemExit(
                f"Groq HTTP {response.status_code}. Retry-After: {record['retry_after']}. "
                "Saved completed requests; resume manually."
            )
        # Даже невалидный JSON от модели является наблюдаемой попыткой.
        save_json(path, record)
        print(f"[{index}/{len(jobs)}] {job['id']}", flush=True)
        if interval:
            time.sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--model", required=True)
    parser.add_argument("--split", choices=("dev", "eval"), required=True)
    parser.add_argument("--channels", nargs="+", choices=CHANNELS, default=list(CHANNELS))
    parser.add_argument("--methods", nargs="+", choices=METHODS, default=list(METHODS))
    parser.add_argument("--temperature", type=float, default=0.7)
    parser.add_argument("--single-tokens", type=int, default=256)
    parser.add_argument("--joint-tokens", type=int, default=1000)
    parser.add_argument("--reasoning-effort", default=None)
    parser.add_argument("--interval", type=float, default=15)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    if not 0 <= args.temperature <= 2 or min(args.single_tokens, args.joint_tokens) < 1:
        parser.error("invalid temperature or token limit")
    if args.interval < 0:
        parser.error("interval must be nonnegative")
    config = {key: value for key, value in vars(args).items()
              if key not in {"dataset", "output", "interval"}}
    config["channels"] = list(dict.fromkeys(config["channels"]))
    config["methods"] = list(dict.fromkeys(config["methods"]))
    generate(args.dataset, args.output, config, args.interval)


if __name__ == "__main__":
    main()
