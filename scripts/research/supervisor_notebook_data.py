"""Assemble the supervisor notebook's DEV evidence from archived runs, offline."""

from __future__ import annotations

import hashlib
import json
import re
import tarfile
from collections import defaultdict
from pathlib import Path

from scripts.research.autonomous_compile import extract_from_body
from scripts.research.autonomous_data import COMPANION, ROOT, frozen_records, generation_cases
from scripts.research.autonomous_live import prepare
from scripts.research.autonomous_metrics import _load_references
from scripts.research.groq_runs import payload
from scripts.research.pipeline_audit import ARCHIVE, STAGES, _read_archive

ARTIFACTS = ROOT / "docs/rq1/research/artifacts"
LIVE = "autonomous-dev-live"
SPEC_ARCHIVES = {
    "joint-spec-sampling": ("independent", "joint_r0", "joint_r1"),
    "spec-via-python": ("python_r0",),
    "spec-counterexample-check": ("counterexample_r0",),
    "spec-blind-repair": (),
}
FORMULA_FIELDS = ("domain_constraints", "postcondition")


def _json(path: Path) -> dict:
    return json.loads(path.read_bytes())


def _archive_json(name: str) -> dict:
    with tarfile.open(ARTIFACTS / f"{name}.tar.gz") as archive:
        return {
            member.name.removeprefix(f"{name}/"): json.load(archive.extractfile(member))
            for member in archive
            if member.isfile() and member.name.endswith(".json")
        }


def _formula(record: dict) -> list:
    return [record[field] for field in FORMULA_FIELDS]


def _response(body: str) -> dict | str:
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return body


def _archive_calls(record: dict, posts: list) -> list[dict]:
    calls = []
    retries = []
    last_attempt = posts[-1][1].get("attempt")
    for filename, post in posts:
        http = {
            "id": filename,
            "request": post["payload"],
            "response": _response(post["body"]),
            "status": post["status"],
        }
        if post.get("attempt") != last_attempt or post["status"] == 429:
            if post["status"] != 429:
                raise ValueError(f"Unexpected superseded HTTP response in {filename}")
            retries.append(http)
            continue
        i = len(calls)
        logical = record["calls"][i]
        calls.append(
            {
                **http,
                "id": f"archive:{record['slot_id']}:{i + 1}",
                "stage": STAGES[i],
                "capture": "historical_http_body",
                "http_artifact": filename,
                "retries": retries,
                "recorded_stage": logical["stage"],
                "parsed_response": logical["response"],
            }
        )
        retries = []
    if retries or len(calls) != len(record["calls"]):
        raise ValueError(f"Historical HTTP/extractor call mismatch for {record['slot_id']}")
    return calls


def _captured_call(call_id: str, capture: dict, stage: str) -> dict:
    posts = capture["posts"]
    return {
        "id": call_id,
        "stage": stage,
        "request": capture["request"],
        "response": capture["response"],
        "status": posts[-1]["status"],
        "capture": ("provider_error_code_only" if posts[-1]["status"] == 400 else "provider_json"),
        "posts": posts,
        "parsed_response": payload(capture["response"]),
    }


def _native_trace(record: dict, calls: list[dict]) -> dict:
    result = record["extraction"]
    return {
        "calls": calls,
        "raw_candidate": calls[0]["parsed_response"],
        "normalized_candidate": _formula(result),
        "diagnostics": {
            "origin": "historical_native",
            "validation_origin": "historical_extraction_trace",
            "validation": result["extraction_trace"],
            "degraded": result["degraded"],
            "degraded_reason": result["degraded_reason"],
            "errors": record["errors"],
            "notes": result["notes"],
            "elapsed_seconds": record["elapsed_seconds"],
        },
    }


def _historical_verdict(archive_score: dict, slot_score: dict) -> dict:
    diagnostics = archive_score.get("diagnostics", {})
    debug = diagnostics.get("debug", {})
    statuses = diagnostics.get("solver_status", {})
    models = debug.get("witness_model", {})
    checks = {
        name: {
            "status": statuses.get(name, "unrecorded"),
            "expression": expression,
            "witness": models.get(name),
        }
        for name, expression in debug.get("checks", {}).items()
    }
    return {**archive_score, **slot_score, "checks": checks}


def _research_trace(
    row: dict,
    case: dict,
    live: dict,
    archived: dict,
    candidates: dict,
) -> dict:
    slot_id = row["slot_id"]
    diagnostics = {
        field: row[field]
        for field in (
            "origin",
            "source_slot_id",
            "syntax_ok",
            "formula_errors",
            "compiler_scope",
            "infix_normalized",
            "request_sha256",
            "shared_original_request",
            "prompt_sha256",
        )
        if field in row
    }
    calls = []
    historical_slot = f"{row['benchmark_id']}:{row['channel']}:treatment:{row['sample'] + 1}"
    for i, call_id in enumerate(row["call_ids"]):
        call = (
            archived[historical_slot][i]
            if call_id.startswith("archive:")
            else _captured_call(call_id, live[f"http/{call_id}.json"], STAGES[i])
        )
        if "prompt_sha256" in row:
            prompt = call["request"]["messages"][-1]["content"]
            if hashlib.sha256(prompt.encode()).hexdigest() != row["prompt_sha256"][i]:
                raise ValueError(f"Native replay prompt mismatch for {slot_id}")
        calls.append(call)

    raw = row.get("raw_candidate")
    if row.get("compiler_scope"):
        if calls:
            raise ValueError(f"Compiler slot has model calls: {slot_id}")
        source = case[f"{row['input_variant']}_code"]
        raw = extract_from_body(source, case["arg_types"], case["return_type"])
        if raw is None or raw["scope"] != row["compiler_scope"]:
            raise ValueError(f"Cannot reconstruct compiler input for {slot_id}")
        if _formula(prepare(raw, set(case["arg_types"]))) != _formula(row):
            raise ValueError(f"Compiler reconstruction differs from archive for {slot_id}")
        diagnostics["raw_candidate_origin"] = "offline_reconstruction_from_source_and_types"
    elif raw is None:
        raw = calls[0]["parsed_response"]
    elif raw != calls[0]["parsed_response"]:
        raise ValueError(f"Archived candidate does not match its capture for {slot_id}")
    if "request_sha256" in row:
        request = json.dumps(calls[0]["request"], sort_keys=True).encode()
        if hashlib.sha256(request).hexdigest() != row["request_sha256"]:
            raise ValueError(f"Research request digest mismatch for {slot_id}")

    if row["method"] == "native":
        diagnostics.update(
            origin="corrected_native",
            validation_origin="recorded_extractor_trace",
            validation=row["extractor_trace"],
        )
    else:
        before = candidates[row["source_slot_id"]]
        diagnostics.setdefault("origin", "compact_llm")
        diagnostics.update(
            validation_origin="recorded_candidate_metadata",
            pre_infix={
                "formula": _formula(before),
                "syntax_ok": before["syntax_ok"],
                "formula_errors": before.get("formula_errors"),
            },
        )
    return {
        "calls": calls,
        "raw_candidate": raw,
        "normalized_candidate": _formula(row),
        "diagnostics": diagnostics,
    }


def _spec_experiments(cases: dict, live: dict) -> dict:
    experiments = {}
    case_id = cases["next_departure"]["case"]["benchmark_id"]
    task_index = sorted(row["case"]["benchmark_id"] for row in cases.values()).index(case_id)
    example_id = f"joint8-r0-{task_index:02}"
    for name, runs in SPEC_ARCHIVES.items():
        archive = _archive_json(name)
        evaluation = archive["evaluation.json"]
        if name == "spec-blind-repair":
            witnesses = archive["witnesses.json"]
            examples = defaultdict(list)
            for occurrence in evaluation["occurrences"]:
                task = occurrence["benchmark_id"].rsplit("::", 1)[-1]
                key = occurrence["id"]
                lowering = evaluation["edits"]["lowering"].get(key)
                if task not in {"average", "parse_input"} or lowering is None:
                    continue
                examples[task].append(
                    {
                        "occurrence": occurrence,
                        "original": evaluation["sources"][key],
                        "annotation": evaluation["annotations"][key],
                        "edit": lowering,
                        "ground_witness": witnesses.get(key),
                    }
                )
            experiments[name] = {
                "manifest": archive["manifest.json"],
                "summary": evaluation["runs"],
                "examples": dict(examples),
                "extremum_checks": archive["extremum-checks.json"],
                "process_retries": archive["process-retries.json"],
            }
            continue

        summary = {}
        examples = {}
        for run in runs:
            arm = evaluation[run]
            summary[run] = {key: value for key, value in arm.items() if key != "tasks"}
            summary[run]["oracle_prefix_counts"] = [
                sum(
                    any(slot["verdict"]["status"] == "equivalent" for slot in task["slots"][:k])
                    for task in arm["tasks"].values()
                )
                for k in range(1, 9)
            ]
            example = arm["tasks"][case_id]
            if run == "independent":
                calls = [
                    _captured_call(call_id, live[f"http/{call_id}.json"], "initial")
                    for slot in example["slots"]
                    for call_id in slot["candidate"]["call_ids"]
                ]
            else:
                call_id = f"joint8-r1-{task_index:02}" if run == "joint_r1" else example_id
                calls = [_captured_call(call_id, archive[f"http/{call_id}.json"], "joint")]
            examples[run] = {"task": "next_departure", "calls": calls, **example}
        experiments[name] = {
            "manifest": archive.get("manifest.json", archive.get("verification.json")),
            "summary": summary,
            "examples": examples,
        }
    return experiments


def build_evidence() -> dict:
    """Read the ten frozen DEV cases and pair each saved score with its exact source slot."""
    manifest, records, http, original_diagnostics = _read_archive(ROOT)
    frozen = frozen_records()
    references = _load_references(frozen)
    if {case["benchmark_id"] for case in manifest["dev_cases"]} != frozen.keys():
        raise ValueError("Frozen data and historical archive identify different DEV cases")
    data_evidence = _json(COMPANION / "evidence.json")["cases"]
    live = _archive_json(LIVE)
    report = live["scores/hybrid-infix.json"]
    live_candidates = {row["slot_id"]: row for row in live["candidates.json"]}
    if len(live_candidates) != len(live["candidates.json"]):
        raise ValueError("Duplicate research candidate slot")
    archived = {
        slot_id: _archive_calls(record, http[slot_id]) for slot_id, record in records.items()
    }
    original_scores = {score["slot_id"]: score for score in original_diagnostics["scores"]}
    oracle_report = _json(ARTIFACTS / "oracle-comparison.json")
    oracle_slots = {row["slot_id"]: row for row in oracle_report["slots"]}
    witness_report = _json(ARTIFACTS / "oracle-audit.json")

    trace_groups = defaultdict(lambda: defaultdict(dict))
    summary_runs = {}
    for run, names in (("0", tuple(f"E{i}" for i in range(7))), ("1", ("E6",))):
        summary_runs[run] = {}
        for arm in names:
            group = report["runs"][run][arm]
            summary_runs[run][arm] = {key: value for key, value in group.items() if key != "slots"}
            for score in group["slots"]:
                key = score["benchmark_id"], score["channel"]
                sample = score["sample"]
                slot_id = score["source_slot_id"]
                if sample in trace_groups[key][run, arm]:
                    raise ValueError(f"Duplicate sample {sample} for {key}, run {run}, arm {arm}")
                trace_groups[key][run, arm][sample] = (group, score, slot_id)

    cases = {}
    for case in generation_cases():
        bid, task = case["benchmark_id"], case["task"]
        reference = references[bid]
        gold = {"original": list(reference.original), "corrected": list(reference.corrected)}
        per_channel = {}
        for channel in ("spec", "code"):
            arms = {}
            for (run, arm), samples in trace_groups[bid, channel].items():
                traces = []
                for sample in range(4):
                    group, score, slot_id = samples[sample]
                    if group["method"] == "archived":
                        if slot_id != f"{bid}:{channel}:treatment:{sample + 1}":
                            raise ValueError(f"Expected matching historical slot for {slot_id}")
                        trace = _native_trace(records[slot_id], archived[slot_id])
                    else:
                        row = live_candidates[slot_id]
                        identity = (
                            row["benchmark_id"],
                            row["channel"],
                            row["sample"],
                            row["run"],
                            row["method"],
                            row["input_variant"],
                        )
                        expected = (
                            bid,
                            channel,
                            sample,
                            int(run),
                            group["method"],
                            group["input_variant"],
                        )
                        if identity != expected or row["call_ids"] != score["call_ids"]:
                            raise ValueError(f"Research score refers to the wrong slot: {slot_id}")
                        trace = _research_trace(row, case, live, archived, live_candidates)
                    gold_variant = group["gold_variant"]
                    verdict = score
                    if score.get("score_origin") == "archived_verdict":
                        verdict = _historical_verdict(original_scores[slot_id], score)
                    elif "comparison_id" in score:
                        proof = report["comparisons"][str(score["comparison_id"])]
                        if (
                            proof["benchmark_id"] != bid
                            or proof["scorer"] != group["scorer"]
                            or proof["gold"] != gold[gold_variant]
                            or proof["candidate"] != trace["normalized_candidate"]
                            or proof["status"] != score["status"]
                            or proof["reason"] != score["reason"]
                        ):
                            raise ValueError(f"Score proof does not match the slot: {slot_id}")
                        verdict = {**proof, **score}
                    if arm == "E0":
                        alternate = oracle_slots[slot_id]
                        trace["oracle_comparison"] = {
                            **alternate,
                            **oracle_report["comparisons"][alternate["comparison_id"]],
                        }
                    traces.append(
                        {
                            "slot_id": slot_id,
                            "attempt": sample + 1,
                            "arm": arm,
                            "run": run,
                            "input_variant": group["input_variant"],
                            "gold_variant": gold_variant,
                            "scorer_variant": group["scorer"],
                            "verdict": verdict,
                            **trace,
                        }
                    )
                arms[run, arm] = traces
            per_channel[channel] = {
                "original": arms["0", "E0"],
                "improved": {run: arms[run, "E6"] for run in ("0", "1")},
                "alternatives": {arm: arms["0", arm] for arm in ("E1", "E2", "E3", "E4", "E5")},
            }
        cases[task] = {
            "case": case,
            "original_gold": gold["original"],
            "corrected_gold": gold["corrected"],
            "data_evidence": data_evidence[bid],
            "data_provenance": reference.provenance,
            "oracle_evidence": witness_report["dev_witnesses"].get(task),
            "traces": per_channel,
        }

    consumed_archives = [
        ROOT / ARCHIVE,
        *(ARTIFACTS / f"{name}.tar.gz" for name in (LIVE, *SPEC_ARCHIVES)),
    ]
    archive_hashes = {
        path.relative_to(ROOT).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in consumed_archives
    }
    if archive_hashes[ARCHIVE.as_posix()] != report["inputs"]["archive_sha256"]:
        raise ValueError("Score report and historical archive hashes differ")
    evidence = {
        "cases": cases,
        "summary": {
            "runs": summary_runs,
            "contrasts": report["contrasts"]["0"],
            "methodology": report["methodology"],
            "inputs": report["inputs"],
            "gold_self_checks": report["gold_self_checks"],
            "scorer_replay_variation": live["scorer-replay-variation.json"],
            "cost": live["cost.json"],
            "historical_oracle_comparison": oracle_report["summary"],
        },
        "spec_experiments": _spec_experiments(cases, live),
        "archive_hashes": archive_hashes,
    }
    if re.search(
        r"(?i)\bgsk_[a-z0-9]{20,}|\bsk-[a-z0-9_-]{20,}|"
        r'"authorization"\s*:\s*"',
        json.dumps(evidence),
    ):
        raise ValueError("Possible credential found in the notebook evidence")
    return evidence
