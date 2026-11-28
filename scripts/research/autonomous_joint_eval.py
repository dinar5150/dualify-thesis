"""Evaluate joint sampling and self-selection on frozen DEV pools without the API."""

import argparse
import ast
import json
import subprocess
import sys
import tarfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from itertools import combinations
from multiprocessing import get_context
from multiprocessing.pool import Pool
from pathlib import Path
from textwrap import dedent, indent

import z3

from scripts.research.autonomous_infix import with_infix
from scripts.research.autonomous_joint import (
    CANDIDATES,
    MAX_OUTPUT_TOKENS,
    RUNS,
    add_prompt_mode,
    batch_id,
    joint_prompt,
    ordered_cases,
    parse_batch,
)
from scripts.research.autonomous_live import (
    COMPACT_TOKENS,
    SYSTEM,
    TEMPERATURE,
    compact_prompt,
    prepare,
)
from scripts.research.autonomous_metrics import (
    Reference,
    _assess_job,
    _load_references,
    _shape,
    _typed_tuple,
    load_dev,
)
from scripts.research.groq_runs import QWEN, _write, payload, request_body
from scripts.research.oracle_audit import query, translate
from scripts.research.oracle_comparison import TRANSLATION_ERRORS

ARCHIVE = Path("docs/rq1/research/artifacts/autonomous-dev-live.tar.gz")
DIRECT_ARCHIVE = Path("docs/rq1/research/artifacts/joint-spec-sampling.tar.gz")
DIVERSITY_QUERY_MS = 300
SOLVER_MEMORY_MB = 512


def _limit_solver_memory() -> None:
    z3.set_param("memory_high_watermark_mb", SOLVER_MEMORY_MB)


def _formula_worker() -> None:
    _limit_solver_memory()
    request = json.load(sys.stdin)
    from dualify.phases.p03_smt_checking import CaseSpec

    case = CaseSpec(*request["signature"])
    reference = Reference(case, request["gold"], request["gold"], {}, {}, request["controls"])
    verdict = _assess_job((reference, "improved", request["gold"], request["candidate"]))
    print(json.dumps(verdict))


def _isolated_score(job: tuple[Reference, str, tuple, tuple]) -> dict:
    reference, _, gold, candidate = job
    case = reference.case
    request = {
        "signature": [case.benchmark_id, case.arg_types, case.return_type],
        "gold": gold, "candidate": candidate, "controls": reference.controls,
    }
    worker = "from scripts.research.autonomous_joint_eval import _formula_worker; _formula_worker()"
    try:
        result = subprocess.run(
            [sys.executable, "-c", worker], input=json.dumps(request), text=True,
            capture_output=True, timeout=90, check=False,
        )
    except subprocess.TimeoutExpired:
        return {"status": "inconclusive", "reason": "scorer_process_timeout"}
    if result.returncode:
        return {"status": "inconclusive", "reason": "scorer_process_error",
                "exit_code": result.returncode, "error": result.stderr[-2048:]}
    return json.loads(result.stdout)


def _read_baseline(archive: Path, cases: dict[str, dict]) -> tuple[dict, list[dict]]:
    with tarfile.open(archive) as tar:
        def read(path: str) -> dict | list:
            handle = tar.extractfile(f"autonomous-dev-live/{path}")
            if handle is None:
                raise ValueError(f"Missing archive member {path}")
            return json.load(handle)

        rows = [r for r in read("candidates.json")
                if (r["input_variant"], r["channel"], r["method"]) ==
                ("corrected", "spec", "hybrid-infix")]
        report = read("scores/hybrid-infix.json")
        status = {
            row["source_slot_id"]: (row["status"], row["reason"])
            for run in report["runs"].values() for row in run["E6"]["slots"]
            if row["channel"] == "spec"
        }
        pools = {}
        http = []
        for bid, case in cases.items():
            pool = sorted((row for row in rows if row["benchmark_id"] == bid),
                          key=lambda row: (row["run"], row["sample"]))
            required = [(i, j) for i in range(RUNS) for j in range(CANDIDATES // RUNS)]
            if [(row["run"], row["sample"]) for row in pool] != required:
                raise ValueError(f"The independent baseline is incomplete for {bid}")
            expected = request_body(
                QWEN, compact_prompt(case["signature"], "spec", case["corrected_spec"]),
                TEMPERATURE, SYSTEM, COMPACT_TOKENS,
            )
            for row in pool:
                call_id, = row["call_ids"]
                entry = read(f"http/{call_id}.json")
                if entry["request"] != expected:
                    raise ValueError(f"Independent request differs for {call_id}")
                http.append(entry)
                row["frozen_status"], row["frozen_reason"] = status[row["slot_id"]]
            pools[bid] = {"rows": pool, "selected": 0}
    _assert_fresh(http)
    return pools, http


def _assert_fresh(calls: list[dict]) -> None:
    ids = [row["response"].get("id") for row in calls if row["posts"][-1]["status"] == 200]
    if None in ids or len(set(ids)) != len(ids):
        raise ValueError("Repeated or missing provider response ID")


def _python_shape(body: object, args: dict[str, str]) -> str | None:
    if not isinstance(body, str) or not body.strip():
        return None
    source = f"def candidate({', '.join(args)}):\n" + indent(dedent(body), "    ")
    try:
        parsed = ast.parse(source)
        compile(parsed, "<candidate>", "exec")
    except (SyntaxError, ValueError, RecursionError):
        return None
    return ast.dump(parsed, include_attributes=False)


def _implementation_first(contract: dict) -> bool:
    fields = list(contract)
    required = ("python_body", "domain_constraints", "postcondition")
    return all(field in contract for field in required) and (
        fields.index("python_body") < min(fields.index(field) for field in required[1:])
    )


def _decode_batch(
    entry: dict, slot_id: str, case: dict, cases: dict[str, dict], tokens: int, *,
    prompt_mode: str = "direct",
) -> dict:
    prompt = joint_prompt(case["signature"], case["corrected_spec"], prompt_mode=prompt_mode)
    expected = request_body(QWEN, prompt, TEMPERATURE, SYSTEM, tokens)
    if entry["request"] != expected:
        raise ValueError(f"Joint request differs for {slot_id}")
    reply = payload(entry["response"])
    raw, selected = parse_batch(reply)
    rows = [
        {"benchmark_id": case["benchmark_id"], "method": "joint8",
         "slot_id": f"{slot_id}-s{slot + 1}", "raw_candidate": contract,
         **prepare(contract, set(case["arg_types"]))}
        for slot, contract in enumerate(raw)
    ]
    supplied = reply.get("candidates")
    batch: dict = {
        "rows": with_infix(rows, "joint8", cases), "selected": selected,
        "candidate_count": len(supplied) if isinstance(supplied, list) else 0,
    }
    if prompt_mode == "python":
        batch["python_shapes"] = [
            _python_shape(contract.get("python_body"), case["arg_types"]) for contract in raw
        ]
        batch["implementation_first"] = [_implementation_first(contract) for contract in raw]
    return batch


def _read_batch(
    path: Path, case: dict, cases: dict[str, dict], tokens: int, *,
    prompt_mode: str = "direct",
) -> tuple[dict, dict]:
    entry = json.loads(path.read_text())
    return _decode_batch(entry, path.stem, case, cases, tokens, prompt_mode=prompt_mode), entry


def _read_joint(
    directory: Path, run: int, cases: dict[str, dict], max_output_tokens: int, *,
    prompt_mode: str = "direct",
) -> tuple[dict, list[dict]]:
    pools = {}
    http = []
    for index, (bid, case) in enumerate(cases.items()):
        path = directory / f"{batch_id(run, index)}.json"
        pools[bid], entry = _read_batch(
            path, case, cases, max_output_tokens, prompt_mode=prompt_mode,
        )
        http.append(entry)
    return pools, http


def _read_direct(cases: dict[str, dict]) -> tuple[dict, dict]:
    arms = {}
    with tarfile.open(DIRECT_ARCHIVE) as archive:
        def read(path: str) -> dict:
            handle = archive.extractfile(f"joint-spec-sampling/{path}")
            if handle is None:
                raise ValueError(f"Missing archive member {path}")
            return json.load(handle)

        for run in range(RUNS):
            pools, http = {}, []
            for index, (bid, case) in enumerate(cases.items()):
                slot_id = batch_id(run, index)
                entry = read(f"http/{slot_id}.json")
                pools[bid] = _decode_batch(entry, slot_id, case, cases, MAX_OUTPUT_TOKENS)
                http.append(entry)
            arms[f"joint_r{run}"] = pools, http
        return arms, read("evaluation.json")


def _formula(row: dict) -> tuple[tuple[str, ...], str]:
    return tuple(sorted(set(row["domain_constraints"]))), row["postcondition"]


def _pair(reference: Reference, f1: tuple, f2: tuple) -> str:
    if f1 == f2:
        return "equivalent"
    case = reference.case
    terms = translate(case, (list(f1[0]), f1[1]), (list(f2[0]), f2[1]),
                      typed_tuple=_typed_tuple(case))
    shape = z3.And(*(_shape(terms.scope[name], sort) for name, sort in case.arg_types.items()))
    output = _shape(terms.scope["ret"], case.return_type)
    counterexample = z3.And(shape, z3.Or(
        z3.Xor(terms.gold_pre, terms.candidate_pre),
        z3.And(terms.gold_pre, terms.candidate_pre, output,
               z3.Xor(terms.gold_post, terms.candidate_post)),
    ))
    result = query(z3.simplify(counterexample), DIVERSITY_QUERY_MS)["status"]
    return {"sat": "different", "unsat": "equivalent", "unknown": "unknown"}[result]


def _evaluate(job: tuple[str, Reference, dict, list[dict]]) -> tuple[str, str, dict]:
    arm, reference, pool, verdicts = job
    rows = pool["rows"]
    syntax_texts = {_formula(row) for row in rows if row["syntax_ok"]}
    translated = [
        _formula(row) for row, verdict in zip(rows, verdicts, strict=True)
        if verdict["status"] != "invalid" and verdict["reason"] != "gold_translation_error"
        and not verdict["reason"].startswith("scorer_process_")
    ]
    pairs: Counter = Counter()
    pair_cache = {}
    for left, right in combinations(translated, 2):
        key = tuple(sorted((left, right)))
        if key not in pair_cache:
            try:
                pair_cache[key] = _pair(reference, left, right)
            except (*TRANSLATION_ERRORS, AttributeError, IndexError):
                pair_cache[key] = "translation_error"
        pairs[pair_cache[key]] += 1
    hit = [v["status"] == "equivalent" for v in verdicts]
    selected = pool["selected"]
    task_score = {
        "selected": selected, "selected_ok": selected is not None and hit[selected],
        "first_ok": hit[0], "oracle4": any(hit[:4]), "oracle8": any(hit),
        "different_syntax": len(syntax_texts), "pairs": dict(pairs),
        "status_counts": dict(Counter(v["status"] for v in verdicts)),
        "candidate_count": pool.get("candidate_count", CANDIDATES),
        "slots": [{"candidate": row, "verdict": verdict}
                  for row, verdict in zip(rows, verdicts, strict=True)],
    }
    if "python_shapes" in pool:
        shapes = pool["python_shapes"]
        first = pool["implementation_first"]
        valid_bodies = [shape is not None and ordered for shape, ordered in
                        zip(shapes, first, strict=True)]
        task_score.update(
            python_syntax=sum(shape is not None for shape in shapes),
            unique_python=len({shape for shape in shapes if shape is not None}),
            implementation_first=sum(first),
            paired_oracle8=any(ok and valid for ok, valid in zip(hit, valid_bodies, strict=True)),
            paired_syntax=sum(row["syntax_ok"] and valid
                              for row, valid in zip(rows, valid_bodies, strict=True)),
        )
        for slot, shape, ordered in zip(task_score["slots"], shapes, first, strict=True):
            slot["python_syntax_ok"] = shape is not None
            slot["implementation_first"] = ordered
    return arm, reference.case.benchmark_id, task_score


def _summarize(tasks: dict, http: list[dict]) -> dict:
    statuses: Counter = Counter()
    pairs: Counter = Counter()
    for task in tasks.values():
        statuses.update(task["status_counts"])
        pairs.update(task["pairs"])
    usage = [call["response"].get("usage", {}) for call in http]
    n = len(tasks)
    summary = {
        "n_tasks": n, "n_provider_calls": len(http),
        "http_statuses": dict(Counter(p["status"] for call in http for p in call["posts"])),
        "tokens": {key: sum(row.get(key, 0) for row in usage)
                   for key in ("prompt_tokens", "completion_tokens", "total_tokens")},
        "missed_by_selection": sum(r["oracle8"] and not r["selected_ok"]
                                   for r in tasks.values()),
        "complete_batches": sum(r["candidate_count"] == CANDIDATES for r in tasks.values()),
        "status_counts": dict(statuses), "pairs": dict(pairs),
        "unique_syntax_mean": sum(r["different_syntax"] for r in tasks.values()) / n,
        "uniform_pick_rate": statuses["equivalent"] / (n * CANDIDATES),
        "confirmed_tasks": {key: sum(row[key] for row in tasks.values()) for key in
                            ("oracle4", "oracle8", "first_ok", "selected_ok")},
        "tasks": tasks,
    }

    if all("python_syntax" in task for task in tasks.values()):
        summary["python"] = {
            key: sum(task[key] for task in tasks.values())
            for key in ("python_syntax", "unique_python", "implementation_first",
                        "paired_oracle8", "paired_syntax")
        }
    return summary


def _key(row: dict) -> tuple[str, tuple[str, ...], str]:
    return row["benchmark_id"], tuple(row["domain_constraints"]), row["postcondition"]


def _score_pools(arms: dict, references: dict, verdicts: dict, pool: Pool) -> dict:
    results: dict[str, dict] = {arm: {} for arm in arms}
    invalid = {"status": "invalid", "reason": "candidate_syntax_error"}
    jobs = [
        (arm, references[bid], batch,
         [verdicts[_key(row)] if row["syntax_ok"] else invalid for row in batch["rows"]])
        for arm, (pools, _) in arms.items() for bid, batch in pools.items()
    ]
    for arm, bid, score in pool.map(_evaluate, jobs, chunksize=1):
        results[arm][bid] = score
    report = {arm: _summarize(results[arm], http) for arm, (_, http) in arms.items()}
    if "independent" in arms:
        independent, _ = arms["independent"]
        historical = [[r["frozen_status"] == "equivalent" for r in p["rows"]]
                      for p in independent.values()]
        report["independent"]["frozen_confirmed_tasks"] = {
            "first_ok": sum(h[0] for h in historical),
            "oracle4": sum(any(h[:4]) for h in historical),
            "oracle8": sum(any(h) for h in historical),
        }
    return report


def evaluate(
    directory: Path, archive: Path, workers: int, tokens: int, runs: int,
    prior: Path | None = None, *, prompt_mode: str = "direct",
) -> dict:
    cases = {row["benchmark_id"]: row for row in ordered_cases()}
    references = _load_references(load_dev()[0])
    known: dict[str, dict] = {}
    if prompt_mode == "direct":
        arms = {"independent": _read_baseline(archive, cases)}
    else:
        arms, known = _read_direct(cases)
    prefix = "joint" if prompt_mode == "direct" else prompt_mode
    for run in range(runs):
        arms[f"{prefix}_r{run}"] = _read_joint(
            directory, run, cases, tokens, prompt_mode=prompt_mode,
        )
    _assert_fresh([call for _, traffic in arms.values() for call in traffic])
    # Exact formulas share one adjudication on the same task, regardless of origin.
    unique = {}
    for pools, _ in arms.values():
        for bid, batch in pools.items():
            ref = references[bid]
            for row in batch["rows"]:
                if row["syntax_ok"]:
                    unique[_key(row)] = (
                        ref, "improved", ref.corrected,
                        (row["domain_constraints"], row["postcondition"]),
                    )
    verdicts = {}
    if prior is not None:
        known = json.loads(prior.read_text())
    if known:
        for section in known.values():
            for data in section["tasks"].values():
                for slot in data["slots"]:
                    candidate, verdict = slot["candidate"], slot["verdict"]
                    if candidate["syntax_ok"] and _key(candidate) in unique:
                        job = unique[_key(candidate)]
                        if (verdict.get("scorer") == "improved"
                                and verdict.get("gold") == list(job[2])
                                and verdict.get("candidate") == list(job[3])):
                            verdicts[_key(candidate)] = verdict
    new = {key: job for key, job in unique.items() if key not in verdicts}
    with ThreadPoolExecutor(max_workers=workers) as workers_pool:
        verdicts.update(zip(new, workers_pool.map(_isolated_score, new.values()), strict=True))
    with get_context("spawn").Pool(workers, initializer=_limit_solver_memory) as pool:
        return _score_pools(arms, references, verdicts, pool)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("http", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--archive", type=Path, default=ARCHIVE)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--max-output-tokens", type=int, default=MAX_OUTPUT_TOKENS)
    parser.add_argument("--runs", type=int, choices=(1, 2), default=RUNS)
    parser.add_argument("--reuse-verdicts", type=Path)
    add_prompt_mode(parser)
    args = parser.parse_args()
    result = evaluate(
        args.http, args.archive, args.workers, args.max_output_tokens, args.runs,
        args.reuse_verdicts, prompt_mode=args.prompt_mode,
    )
    _write(args.output, result)
    for arm, summary in result.items():
        print(arm, summary["confirmed_tasks"], summary["status_counts"],
              summary["pairs"], summary["tokens"], flush=True)


if __name__ == "__main__":
    main()
