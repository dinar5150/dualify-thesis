"""Check live trace provenance and summarize model costs without accessing the API."""

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

from dualify.phases.p01_spec_to_logic import extract_spec_logic
from dualify.phases.p02_code_to_logic import extract_code_logic
from scripts.research.autonomous_data import generation_cases
from scripts.research.autonomous_live import (
    COMPACT_TOKENS,
    NATIVE_TOKENS,
    SYSTEM,
    TEMPERATURE,
    compact_prompt,
    compiled_candidate,
    paths,
)
from scripts.research.groq_runs import QWEN, _write, payload, request_body
from scripts.research.pipeline_audit import _read_archive


def archive_usage() -> dict[str, dict]:
    _, _, http, _ = _read_archive(Path.cwd())
    costs = {}
    for slot, attempts in http.items():
        posts = []
        index = 0
        for _, row in attempts:
            posts.append({"status": row["status"]})
            if row["status"] not in {200, 400}:
                continue
            index += 1
            costs[f"archive:{slot}:{index}"] = {
                "response": json.loads(row["body"]), "posts": posts,
            }
            posts = []
        if posts:
            raise ValueError(f"Archive slot ends without a completion: {slot}")
    return costs


def usage(records: list[dict]) -> dict:
    statuses = Counter(post["status"] for row in records for post in row["posts"])
    return {
        "records": len(records), "physical_posts": sum(statuses.values()),
        "http_statuses": dict(statuses),
        "usage_unreported": sum("usage" not in row["response"] for row in records),
        "cached_prompt_tokens": sum(
            row["response"].get("usage", {}).get("prompt_tokens_details", {})
            .get("cached_tokens", 0) for row in records
        ),
        "http_seconds": round(sum(
            post.get("seconds", 0) for row in records for post in row["posts"]
        ), 3),
        **{field: sum(row["response"].get("usage", {}).get(field, 0) for row in records)
           for field in ("prompt_tokens", "completion_tokens", "total_tokens")},
    }


def archived_id(call_id: str, row: dict, index: int) -> str:
    if not call_id.startswith("archive:native-"):
        return call_id
    slot = f"{row['benchmark_id']}:{row['channel']}:treatment:{row['sample'] + 1}"
    return f"archive:{slot}:{index}"


def verify_native(
    row: dict, case, source: str, calls: dict, archived: list,
) -> None:
    hashes = []

    class RecordedClient:
        def generate_json(self, prompt: str, temperature: float = 0.0) -> dict:
            index = len(hashes)
            hashes.append(hashlib.sha256(prompt.encode()).hexdigest())
            call_id = row["call_ids"][index]
            if call_id.startswith("archive:"):
                expected_prompt, response = archived[index]
                assert prompt == expected_prompt, call_id
                return response or {}
            body = request_body(
                QWEN, prompt, TEMPERATURE if index == 0 else 0, SYSTEM, NATIVE_TOKENS,
            )
            assert calls[call_id]["request"] == body, call_id
            return payload(calls[call_id]["response"])

    extract = extract_spec_logic if row["channel"] == "spec" else extract_code_logic
    candidate = extract(
        RecordedClient(), case.benchmark_id, case.signature, source, case.return_type,
        extra_context=case.extra_context, arg_types=case.arg_types,
    )
    assert hashes == row["prompt_sha256"] and len(hashes) == len(row["call_ids"])
    for field in ("domain_constraints", "postcondition"):
        assert getattr(candidate, field) == row[field], row["slot_id"]
    assert candidate.extraction_trace == row["extractor_trace"]


def unsettled_attempts(captures: Path) -> dict:
    run_id = hashlib.sha256(str(captures.resolve()).encode()).hexdigest()[:16]
    state = Path("results/research-transport") / run_id
    attempts = {}
    for path in sorted(state.glob("*.json")):
        record = json.loads(path.read_text())
        if isinstance(record, list):
            attempts[path.stem] = record
    return attempts


def evidence(candidates: list[dict], captures: Path) -> dict:
    cases = {row["benchmark_id"]: row for row in generation_cases()}
    calls = {path.stem: json.loads(path.read_text()) for path in sorted(captures.glob("*.json"))}
    original = archive_usage()
    _, native_cases, archive_exchanges = paths(Path.cwd())
    native_verified = 0
    seen_ids = [row["response"]["id"] for row in calls.values() if "id" in row["response"]]
    if len(set(seen_ids)) != len(seen_ids):
        raise ValueError("Duplicate provider completion ID")
    groups: dict[tuple, list[dict]] = defaultdict(list)
    used: set[str] = set()
    for row in candidates:
        case = cases[row["benchmark_id"]]
        method, variant, channel = row["method"], row["input_variant"], row["channel"]
        groups[method, variant, row["run"], channel].append(row)
        source = case[f"{variant}_{channel}"]
        if method == "native":
            archive_slot = f"{row['benchmark_id']}:{channel}:treatment:{row['sample'] + 1}"
            verify_native(row, native_cases[row["benchmark_id"]], source, calls,
                          archive_exchanges[archive_slot] if row["run"] == 0 else [])
            native_verified += 1
        if row.get("compiler_scope"):
            assert channel == "code" and not row["call_ids"]
            compiled = compiled_candidate(source, case["arg_types"], case["return_type"])
            assert compiled and all(compiled[field] == row[field] for field in compiled)
        for i, call_id in enumerate(row["call_ids"], 1):
            if call_id.startswith("archive:"):
                assert archived_id(call_id, row, i) in original, call_id
                continue
            recorded = calls[call_id]
            assert "Authorization" not in json.dumps(recorded)
            used.add(call_id)
            base_method = method.removesuffix("-salvage").removesuffix("-infix")
            if base_method in {"compact", "typed", "hybrid"}:
                expected = compact_prompt(
                    case["signature"], channel, source, typed=base_method == "typed",
                )
                body = request_body(QWEN, expected, TEMPERATURE, SYSTEM, COMPACT_TOKENS)
                assert recorded["request"] == body, call_id
            assert recorded["request"]["model"] == QWEN
    output = []
    for (method, variant, run, channel), rows in sorted(groups.items()):
        count = Counter()
        selected_ids = set()
        final_forms: dict[str, set[tuple]] = defaultdict(set)
        for row in rows:
            count["candidates"] += 1
            pre = row.get("domain_constraints")
            final_forms[row["benchmark_id"]].add(
                (tuple(pre) if pre is not None else None, row.get("postcondition")),
            )
            count["logical_calls"] += len(row["call_ids"])
            count["syntactic_valid"] += row["syntax_ok"]
            count["direct_tautologies"] += (
                row.get("postcondition") in {"ret == ret", "True"}
            )
            count["source_compiler"] += bool(row.get("compiler_scope"))
            count["clauses_salvaged"] += bool(row.get("removed_post_clauses"))
            count["infix_normalized"] += bool(row.get("infix_normalized"))
            for i, call_id in enumerate(row["call_ids"], 1):
                selected_ids.add(archived_id(call_id, row, i))
        output.append({
            "method": method, "variant": variant, "run": run, "channel": channel,
            **dict(count),
            "distinct_formulas_by_task": {bid: len(forms) for bid, forms in final_forms.items()},
            "unique_live_usage": usage([calls[key] for key in sorted(selected_ids & calls.keys())]),
            "unique_archived_usage": usage([
                original[key] for key in sorted(selected_ids & original.keys())
            ]),
        })
    return {
        "all_live_usage": usage(list(calls.values())),
        "distinct_completion_ids": len(seen_ids),
        "native_slots_replayed": native_verified,
        "unsettled_http_attempts": unsettled_attempts(captures),
        "archived_treatment_native": {
            channel: usage([record for key, record in original.items()
                            if f":{channel}:treatment:" in key])
            for channel in ("spec", "code")
        },
        "unreferenced_http_records": sorted(calls.keys() - used),
        "per_method_and_channel": output,
    }


def plot(report: dict, image: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import PercentFormatter

    arms = report["runs"]["0"]
    ordered = [f"E{i}" for i in range(7)]
    partial = {
        arm for arm, block in arms.items()
        if any(row["status"] == "missing" for row in block["slots"])
    }
    labels = [f"{arm}*" if arm in partial else arm for arm in ordered]
    fig, axes = plt.subplots(ncols=2, figsize=(10.4, 4.4), layout="constrained")
    titles = ("По описанию", "По коду")
    for axis, channel, title in zip(axes, ("spec", "code"), titles, strict=True):
        for k, color, mark in (("1", "#20576e", "o"), ("2", "#9e5118", "s"), ("4", "#25272b", "D")):
            y = [arms[arm]["by_channel"][channel]["passes"][k] for arm in ordered]
            axis.plot(labels, y, color=color, marker=mark, label=f"pass@{k}")
        axis.set_title(title, loc="left", fontsize=12)
        axis.set_ylim(0, 1)
        axis.yaxis.set_major_formatter(PercentFormatter(1, decimals=0))
        axis.grid(axis="y", alpha=0.25)
        axis.spines[["right", "top"]].set_visible(False)
        axis.legend(frameon=False)
    fig.suptitle("Dualify · подтверждённые результаты на десяти dev-задачах", fontsize=13)
    image.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(image, dpi=165)


def plot_tasks(report: dict, image: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    r0, r1 = (report["runs"][run] for run in ("0", "1"))
    arms = [r0["E0"], r0["E1"], r0["E6"], r1["E6"]]
    labels = ["E0", "E1", "E6 · R0", "E6 · R1"]
    fig, axes = plt.subplots(ncols=2, figsize=(8.6, 5.3), layout="constrained", sharey=True)
    for axis, channel, title in zip(axes, ("spec", "code"), ("По описанию", "По коду"),
                                    strict=True):
        per_arm = [arm["by_channel"][channel]["per_task"] for arm in arms]
        tasks = list(per_arm[0])
        counts = [
            [cases[bid]["status_counts"].get("equivalent", 0) for cases in per_arm]
            for bid in tasks
        ]
        color = axis.imshow(counts, vmin=0, vmax=4, cmap="Blues", aspect="auto")
        axis.set_xticks(range(len(labels)), labels, fontsize=10)
        axis.set_yticks(range(len(tasks)), [bid.rsplit("::", 1)[1] for bid in tasks], fontsize=10)
        axis.set_title(title, fontsize=12)
        for i, row in enumerate(counts):
            for j, count in enumerate(row):
                axis.text(j, i, str(count), ha="center", va="center",
                          color="white" if count >= 3 else "#1f3444")
    fig.colorbar(color, ax=axes, ticks=range(5), label="Подтверждено из четырёх")
    fig.suptitle("Строгие совпадения по задачам и повтору", fontsize=13)
    image.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(image, dpi=165)


def sampled_compiler_checks() -> dict:
    import random

    import z3

    from dualify.phases.p03_smt_checking import CaseSpec
    from scripts.research.autonomous_metrics import _ground_value, _truth, translate

    rng = random.Random(20261126)
    cases = {row["task"]: row for row in generation_cases()}
    checks = {}
    for name in ("swap", "csv_first_column", "average"):
        row = cases[name]
        arg, = row["arg_types"]
        signature = CaseSpec(row["benchmark_id"], row["arg_types"], row["return_type"])
        source = row["original_code"]
        compiled = compiled_candidate(source, row["arg_types"], row["return_type"])
        if compiled is None:
            raise ValueError(f"The compiler no longer handles {name}")
        formula = compiled["domain_constraints"], compiled["postcondition"]
        terms = translate(signature, formula, formula)
        namespace: dict = {}
        exec(compile("from __future__ import annotations\n" + source,
                     f"<frozen:{name}>", "exec"), namespace)
        fn = namespace[name]
        records = []
        for count in range(32):
            if name == "swap":
                values = tuple(rng.randint(-1000, 1000) for _ in range(2))
            elif name == "csv_first_column":
                values = [",".join(rng.choice(("", "ab", "123", "x"))
                                   for _ in range(rng.randint(2, 4)))
                          for _ in range(rng.randint(0, 5))]
                if count % 4 == 0:
                    values += ["no delimiter"]
            else:
                values = [rng.randint(-30, 30) / 8 for _ in range(count % 8)]
            x, ret = terms.scope[arg], terms.scope["ret"]
            concrete = (x, _ground_value(values, x.sort()))
            pre = _truth(z3.substitute(terms.candidate_pre, concrete), len(values))
            record = {"input": values, "pre": pre}
            try:
                actual = fn(values)
            except (ValueError, ZeroDivisionError) as error:
                record.update(exception=type(error).__name__, agrees=pre == "false")
            else:
                post = _truth(z3.substitute(terms.candidate_post, concrete,
                                           (ret, _ground_value(actual, ret.sort()))), len(values))
                record.update(actual=actual, post=post, agrees=pre == post == "true")
            records.append(record)
        checks[name] = records
    return checks


def theory_diagnostics() -> dict:
    import z3

    from scripts.research.oracle_comparison import TIMEOUT_MS, obligation

    line, out = z3.Strings("line out")
    delimiter = z3.StringVal(",")
    by_index = out == z3.SubString(line, 0, z3.IndexOf(line, delimiter, 0))
    by_prefix = z3.And(z3.PrefixOf(out, line), z3.Not(z3.Contains(out, delimiter)),
                       z3.PrefixOf(z3.Concat(out, delimiter), line))
    csv = {
        "index_admits_more": obligation(z3.And(z3.Contains(line, delimiter),
                                               by_index, z3.Not(by_prefix))),
        "prefix_admits_more": obligation(z3.And(z3.Contains(line, delimiter),
                                                by_prefix, z3.Not(by_index))),
    }

    # Symbolic execution of the join in the existing DEV parse_input source.
    source = next(row["original_code"] for row in generation_cases()
                  if row["task"] == "parse_input")
    if '"".join(lines)' not in source:
        raise ValueError("The technical join control no longer matches the frozen program")
    rows = z3.Const("rows", z3.SeqSort(z3.StringSort()))
    acc, item = z3.Strings("acc item")
    join = z3.SeqFoldLeft(z3.Lambda([acc, item], z3.Concat(acc, item)), z3.StringVal(""), rows)
    height, width = z3.Length(rows), z3.Length(rows[0])
    index = z3.Int("i")
    rectangle = z3.And(height > 0, z3.ForAll([index], z3.Implies(
        z3.And(index >= 0, index < height), z3.Length(rows[index]) == width,
    )))
    universal = obligation(z3.And(rectangle, z3.Length(join) != width * height))
    replay = z3.Solver()
    replay.set(timeout=TIMEOUT_MS)
    replay.from_string(universal["smt2"])
    replay_status = replay.check()
    reread = {"status": str(replay_status)}
    if replay_status == z3.unknown:
        reread["reason_unknown"] = replay.reason_unknown()
    concrete = []
    for values in (["..", "##"], [".", "#"] * 5 + ["."], ["..", "#"]):
        seq = z3.Concat(*(z3.Unit(z3.StringVal(text)) for text in values))
        check = obligation(z3.substitute(join, (rows, seq)) != z3.StringVal("".join(values)))
        concrete.append({"input": values, "mismatch": check})
    start, period, remainder, steps = z3.Ints("start period remainder steps")
    ceiling_multiple = start + period - 1 - remainder
    next_departure = {
        "outside_ceiling_range": obligation(z3.And(
            start >= 0, period > 0, remainder >= 0, remainder < period,
            z3.Or(ceiling_multiple < start, ceiling_multiple >= start + period),
        )),
        "two_multiples_within_one_period": obligation(z3.And(
            period > 0, steps != 0, -period < steps * period, steps * period < period,
        )),
    }
    return {
        "z3": z3.get_full_version(), "csv_string_only": csv,
        "next_departure_arithmetic": next_departure,
        "sampled_compiler_checks": sampled_compiler_checks(), "parse_input_join": {
            "program": source, "rectangle_length_mismatch": universal, "readback": reread,
            "ground_mismatch": concrete,
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidates", type=Path)
    parser.add_argument("http", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--plot-matrix", type=Path)
    parser.add_argument("--image", type=Path)
    parser.add_argument("--task-image", type=Path)
    parser.add_argument("--theory-output", type=Path)
    args = parser.parse_args()
    data = evidence(json.loads(args.candidates.read_text()), args.http)
    _write(args.output, data)
    if args.theory_output:
        _write(args.theory_output, theory_diagnostics())
    if args.plot_matrix:
        report = json.loads(args.plot_matrix.read_text())
        if args.image:
            plot(report, args.image)
        if args.task_image:
            plot_tasks(report, args.task_image)


if __name__ == "__main__":
    main()
