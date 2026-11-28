"""Prepare a gold-free annotation packet and replay notation repairs on joint DEV pools."""

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from dualify.phases.p03_smt_checking import CaseSpec
from scripts.research.autonomous_infix import with_infix
from scripts.research.autonomous_joint import ordered_cases
from scripts.research.autonomous_joint_eval import (
    DIRECT_ARCHIVE,
    _isolated_score,
    _key,
    _read_direct,
)
from scripts.research.autonomous_live import prepare
from scripts.research.autonomous_metrics import (
    _check_formula,
    _load_references,
    _typed_tuple,
    load_dev,
)
from scripts.research.groq_runs import _write
from scripts.research.oracle_audit import translate
from scripts.research.oracle_comparison import TRANSLATION_ERRORS


def _source() -> tuple[dict, dict, dict, list[dict]]:
    cases = {row["benchmark_id"]: row for row in ordered_cases()}
    _, original = _read_direct(cases)
    packets: dict[str, dict] = {"a": {}, "b": {}}
    occurrences = []
    for arm in ("joint_r0", "joint_r1"):
        for task_index, (bid, task) in enumerate(original[arm]["tasks"].items()):
            case = cases[bid]
            for position, entry in enumerate(task["slots"][:task["candidate_count"]], 1):
                verdict, candidate = entry["verdict"], entry["candidate"]
                if verdict["status"] != "invalid":
                    continue
                raw = candidate["raw_candidate"]
                digest = hashlib.sha256(json.dumps([bid, raw], sort_keys=True).encode())
                annotation_id = digest.hexdigest()[:12]
                group = "a" if case["return_type"] in {"int", "float", "Tuple[int, int]"} else "b"
                packets[group][annotation_id] = {
                    "id": annotation_id,
                    "signature": "f(" + case["signature"].split("(", 1)[1],
                    "arg_types": case["arg_types"],
                    "return_type": case["return_type"],
                    "raw": raw,
                    "normalized": {key: candidate[key] for key in
                                   ("domain_constraints", "postcondition")},
                    "pipeline_error": candidate.get("formula_errors", []) or [verdict["reason"]],
                }
                occurrences.append({"id": annotation_id, "arm": arm, "benchmark_id": bid,
                                    "position": position, "task_index": task_index})
    return cases, original, packets, occurrences


def _normalize(raw: dict, bid: str, cases: dict) -> dict:
    prepared = prepare(raw, set(cases[bid]["arg_types"]))
    row = {**prepared, "benchmark_id": bid, "raw_candidate": raw,
           "method": "blind", "slot_id": "blind"}
    return with_infix([row], "blind", cases)[0]


def _summarize(tasks: dict, repaired: dict) -> dict:
    statuses: Counter = Counter()
    first: dict[str, int] = {}
    valid_syntax = 0
    for bid, task in tasks.items():
        assert len(task["slots"]) == 8
        for position, original in enumerate(task["slots"], 1):
            slot = repaired.get((bid, position), original)
            status = slot["verdict"]["status"]
            statuses[status] += 1
            valid_syntax += bool(slot["candidate"]["syntax_ok"])
            if status == "equivalent":
                first.setdefault(bid, position)
    return {
        "tasks": len(tasks), "status_counts": statuses, "syntax_ok": valid_syntax,
        "oracle_prefix_counts": [sum(i <= k for i in first.values()) for k in range(1, 9)],
        "first_success_by_task": first,
    }


def _evaluate(
    work: Path, cases: dict, original: dict, packets: dict, occurrences: list[dict],
) -> dict:
    source = {}
    reviews: dict[str, dict] = {}
    for group, rows in packets.items():
        saved = json.loads((work / f"input-{group}.json").read_bytes())
        if saved != list(rows.values()):
            raise ValueError(f"The blinded packet for {group} differs from the archive")
        reviewed = json.loads((work / f"review-{group}.json").read_bytes())
        if len(reviewed) != len(rows) or {r["id"] for r in reviewed} != set(rows):
            raise ValueError(f"Annotation identifiers for {group} are incomplete or repeated")
        if any(r["assessment"] not in {"repair", "abstain"} or not r["reason"]
               for r in reviewed):
            raise ValueError(f"Invalid assessment for group {group}")
        reviews.update((r["id"], r) for r in reviewed)
        source.update(rows)

    bids = {row["id"]: row["benchmark_id"] for row in occurrences}
    native_cases = {bid: CaseSpec(bid, case["arg_types"], case["return_type"])
                    for bid, case in cases.items()}
    edits: dict[str, dict] = {"notation": {}, "lowering": {}}
    for annotation_id, review in reviews.items():
        bid = bids[annotation_id]
        case = native_cases[bid]
        proposals = {}
        if review["assessment"] == "repair":
            proposals["notation"] = review["candidate"]
        if lowering := review.get("definitional_lowering"):
            proposals["lowering"] = lowering["candidate"]
        for mode, raw in proposals.items():
            candidate = _normalize(raw, bid, cases)
            diagnostics = candidate.get("formula_errors", [])
            edit = {"candidate": candidate, "typecheck_errors": diagnostics}
            edits[mode][annotation_id] = edit
            if candidate["syntax_ok"]:
                formula = candidate["domain_constraints"], candidate["postcondition"]
                try:
                    _check_formula(case, formula)
                    translate(case, formula, formula, typed_tuple=_typed_tuple(case))
                except (*TRANSLATION_ERRORS, AttributeError, IndexError) as exc:
                    edit["typecheck_errors"] = [str(exc)]
            elif not diagnostics:
                edit["typecheck_errors"] = ["Invalid candidate shape"]

    hashes = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
              for path in sorted(work.glob("review-*.json"))}
    _write(work / "frozen-reviews.json", {"review_sha256": hashes, "edits": edits})

    references = _load_references(load_dev()[0])
    archived = {}
    for arm in ("joint_r0", "joint_r1"):
        for bid, task in original[arm]["tasks"].items():
            gold = list(references[bid].corrected)
            for slot in task["slots"]:
                candidate, verdict = slot["candidate"], slot["verdict"]
                if candidate["syntax_ok"] and verdict.get("scorer") == "improved" and (
                    verdict.get("gold") == gold
                ):
                    archived[_key(candidate)] = verdict
    jobs = {}
    instances: defaultdict[tuple, list[dict]] = defaultdict(list)
    for group in edits.values():
        for annotation_id, edit in group.items():
            if edit["typecheck_errors"]:
                edit["verdict"] = {"status": "invalid", "reason": "blind_typecheck_error"}
                continue
            reference = references[bids[annotation_id]]
            row = edit["candidate"]
            key = _key(row)
            if key in archived:
                edit["verdict"] = archived[key]
                continue
            instances[key].append(edit)
            jobs[key] = (reference, "improved", reference.corrected,
                         (row["domain_constraints"], row["postcondition"]))
    with ThreadPoolExecutor(max_workers=4) as pool:
        for key, verdict in zip(jobs, pool.map(_isolated_score, jobs.values()), strict=True):
            for edit in instances[key]:
                edit["verdict"] = verdict

    summaries = {}
    for arm in ("joint_r0", "joint_r1"):
        tasks = original[arm]["tasks"]
        summaries[arm] = {"original": _summarize(tasks, {})}
        for mode, allowed in (("notation", edits["notation"]),
                              ("with_lowering", edits["lowering"] | edits["notation"])):
            applied = {(row["benchmark_id"], row["position"]): allowed[row["id"]]
                       for row in occurrences if row["arm"] == arm and row["id"] in allowed}
            summaries[arm][mode] = _summarize(tasks, applied)
    return {"control_sha256": hashlib.sha256(DIRECT_ARCHIVE.read_bytes()).hexdigest(),
            "sources": source, "occurrences": occurrences, "review_sha256": hashes,
            "annotations": reviews, "edits": edits, "runs": summaries}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "score"))
    parser.add_argument("work", type=Path)
    args = parser.parse_args()
    cases, original, packets, occurrences = _source()
    if args.action == "prepare":
        for group, rows in packets.items():
            _write(args.work / f"input-{group}.json", list(rows.values()))
        return
    result = _evaluate(args.work, cases, original, packets, occurrences)
    _write(args.work / "evaluation.json", result)
    for arm, summary in result["runs"].items():
        print(arm, {name: (value["oracle_prefix_counts"], value["status_counts"])
                    for name, value in summary.items()})


if __name__ == "__main__":
    main()
