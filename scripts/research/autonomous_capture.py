"""Combine observed candidate records and expose the first-response archive control."""

import argparse
import json
from pathlib import Path

from scripts.research.autonomous_live import compiled_candidate, prepare
from scripts.research.groq_runs import _write
from scripts.research.pipeline_audit import _load_cases, _read_archive, _transport


def archived_initial() -> list[dict]:
    root = Path.cwd()
    manifest, records, http, _ = _read_archive(root)
    cases = _load_cases(root, manifest)
    _, exchanges = _transport(manifest, records, http)
    rows = []
    for slot in manifest["planned_slots"]:
        bid, channel, arm, idx = slot.rsplit(":", 3)
        if arm != "treatment":
            continue
        raw = exchanges[slot][0][1] or {}
        rows.append({
            "slot_id": f"initial:{slot}", "benchmark_id": bid, "channel": channel,
            "run": 0, "sample": int(idx) - 1, "input_variant": "original",
            "method": "archive-initial", "call_ids": [f"archive:{slot}:1"],
            "raw_candidate": raw,
            **prepare(raw, set(cases[bid].arg_types), fix_delimiters=False),
        })
    return rows


def paired_hybrid(rows: list[dict]) -> list[dict]:
    from scripts.research.autonomous_data import generation_cases

    cases = {row["benchmark_id"]: row for row in generation_cases()}
    result = []
    for row in rows:
        if row["method"] != "compact":
            continue
        source = cases[row["benchmark_id"]]
        compiled = (
            compiled_candidate(
                source[f"{row['input_variant']}_code"], source["arg_types"], source["return_type"],
            ) if row["channel"] == "code" else None
        )
        candidate = {**row, "method": "hybrid", "slot_id": f"hybrid-{row['slot_id']}"}
        if compiled is not None:
            candidate.update(compiled, call_ids=[], origin="source_compiler")
            for field in ("raw_candidate", "shared_original_request", "request_sha256"):
                candidate.pop(field, None)
        else:
            candidate["origin"] = "compact_paired"
        result.append(candidate)
    return result


def combine(paths: list[Path], include_archived_initial: bool) -> list[dict]:
    rows = archived_initial() if include_archived_initial else []
    for path in paths:
        if path.is_file():
            rows.extend(json.loads(path.read_text()))
    keys = {
        (r["method"], r["input_variant"], r["run"], r["channel"], r["benchmark_id"], r["sample"])
        for r in rows
    }
    if len(keys) != len(rows):
        raise ValueError("Duplicate candidate records")
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("captures", nargs="*", type=Path)
    parser.add_argument("--include-archived-initial", action="store_true")
    parser.add_argument("--include-paired-hybrid", action="store_true")
    parser.add_argument("--infix-from", action="append", default=[])
    args = parser.parse_args()
    rows = combine(args.captures, args.include_archived_initial)
    if args.include_paired_hybrid:
        rows.extend(paired_hybrid(rows))
    if args.infix_from:
        from scripts.research.autonomous_data import generation_cases
        from scripts.research.autonomous_infix import with_infix

        signatures = {row["benchmark_id"]: row for row in generation_cases()}
        for method in args.infix_from:
            rows.extend(with_infix(rows, method, signatures))
    _write(args.output, rows)


if __name__ == "__main__":
    main()
