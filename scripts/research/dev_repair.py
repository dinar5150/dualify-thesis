"""Replay a common archived initial answer and fill only changed repair requests on DEV."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
from concurrent.futures import ProcessPoolExecutor
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from typing import Any

import requests

from dualify.rq1_attempt import run_extraction_attempt
from scripts.research.groq_runs import QWEN, Groq, _write, payload, request_body
from scripts.research.pipeline_audit import (
    Exchange,
    _load_cases,
    _load_dev_gold,
    _read_archive,
    _strict_check,
    _strict_summary,
    _transport,
    validation_variant,
)

ARMS = ("baseline", "validation", "validation_and_syntax")


def remove_surplus_closers(formula: str) -> str:
    """Recover just an unmatched suffix of ')' diagnosed by the Python parser."""
    expression = formula.strip()
    try:
        ast.parse(expression, mode="eval")
    except SyntaxError as error:
        last_line = expression.rsplit("\n", 1)[-1]
        if (
            error.msg != "unmatched ')'"
            or error.lineno != expression.count("\n") + 1
            or error.offset is None
        ):
            return formula
        suffix = last_line[error.offset - 1:]
        if not suffix or set(suffix) != {")"}:
            return formula
        recovered = expression[:-len(suffix)].rstrip()
        try:
            ast.parse(recovered, mode="eval")
        except SyntaxError:
            return formula
        return recovered
    return formula


def _recover_payload(raw: dict) -> dict:
    result = deepcopy(raw)
    post = result.get("postcondition")
    if isinstance(post, str):
        result["postcondition"] = remove_surplus_closers(post)
    pre = result.get("domain_constraints")
    if isinstance(pre, list):
        result["domain_constraints"] = [
            remove_surplus_closers(item) if isinstance(item, str) else item for item in pre
        ]
    return result


class MissingReplay(BaseException):
    """Do not let an unavailable counterfactual enter the model-output fallback."""


class ProviderBlocked(MissingReplay):
    """Retain observed comparisons when the provider stops serving repair."""


class DevRepair:
    def __init__(
        self, client: Groq | None, directory: Path, slot: str,
        exchanges: list[Exchange], syntax: bool,
    ) -> None:
        self.client = client
        self.directory = directory
        self.slot = slot
        self.exchanges = exchanges
        self.syntax = syntax
        self.steps: list[dict[str, Any]] = []

    def generate_json(self, prompt: str, temperature: float = 0.0) -> dict:
        index = len(self.steps)
        fingerprint = hashlib.sha256(prompt.encode()).hexdigest()
        archived = index < len(self.exchanges) and self.exchanges[index][0] == prompt
        if index == 0 and not archived:
            raise AssertionError(f"First prompt changed: {self.slot}")
        if archived:
            raw = self.exchanges[index][1]
            origin = "archive"
        else:
            digest = hashlib.sha256(f"{self.slot}\n{index}\n{prompt}".encode()).hexdigest()
            origin = f"repair-{digest[:24]}"
            saved_path = self.directory / f"{origin}.json"
            history = ({"role": "system", "content": "Return only a strict JSON object."},)
            if saved_path.exists():
                saved = json.loads(saved_path.read_text())
                if saved["request"] != request_body(QWEN, prompt, temperature, history, 1024):
                    raise ValueError(f"Stored request differs: {origin}")
                response = saved["response"]
            elif self.client is None:
                raise MissingReplay(f"new or changed repair prompt at call {index + 1}: {origin}")
            else:
                try:
                    response = self.client.call(
                        origin, QWEN, prompt, temperature, history, max_completion_tokens=1024,
                    )
                except Exception as exc:
                    raise ProviderBlocked(str(exc)) from exc
            raw = None if "error" in response else payload(response)
        step: dict = {
            "call": index + 1, "temperature": temperature, "prompt_sha256": fingerprint,
            "source": origin, "raw": raw,
        }
        self.steps.append(step)
        if raw is None:
            error = requests.Response()
            error.status_code = 400
            error._content = b'{"error":"failed_generation"}'
            raise requests.HTTPError(response=error)
        result = _recover_payload(raw) if self.syntax else deepcopy(raw)
        if result != raw:
            step["after_delimiter_repair"] = result
        return result

    def healthcheck(self) -> None:
        pass


def run(output: Path, env: Path | None, live: bool) -> None:
    root = Path.cwd()
    manifest, records, http, diagnostics = _read_archive(root)
    cases = _load_cases(root, manifest)
    _, exchanges = _transport(manifest, records, http)
    if manifest["model"] != QWEN:
        raise ValueError("Archive model does not match the live repair model")
    output.mkdir(parents=True, exist_ok=True)
    client = Groq(output / "http", env, interval=18) if live else None
    if client is not None:
        client.preflight({QWEN})

    rows: list[dict] = []
    provider_blocker = None
    for slot in manifest["planned_slots"]:
        historical = records[slot]
        case = cases[historical["extraction"]["benchmark_id"]]
        for arm in ARMS:
            adapter = DevRepair(
                client, output / "http", slot, exchanges[slot], arm == "validation_and_syntax",
            )
            variant = "baseline" if arm == "baseline" else "both_with_nonzero_domain"
            with validation_variant(variant):
                try:
                    result = run_extraction_attempt(
                        adapter, slot_id=slot, case=case, channel=historical["channel"],
                        model=QWEN, initial_temperature=historical["initial_temperature"],
                    )
                except MissingReplay as exc:
                    if isinstance(exc, ProviderBlocked):
                        provider_blocker = {"slot": slot, "arm": arm, "reason": str(exc)}
                        client = None
                    rows.append({
                        "slot": slot, "arm": arm, "missing": str(exc), "calls": adapter.steps,
                    })
                    continue
            if result.status != "completed":
                raise ValueError(f"Unexpected incomplete attempt: {slot} / {arm}")
            final = asdict(result.extraction)
            if arm == "baseline":
                assert final == historical["extraction"]
            rows.append({"slot": slot, "arm": arm, "final": final, "calls": adapter.steps})
    if provider_blocker is not None:
        _write(output / "provider-blocker.json", provider_blocker)
    _write(output / "trajectories.json", rows)
    _write(output / "summary.json", summarize(root, manifest, rows, diagnostics))


def summarize(root: Path, manifest: dict, rows: list[dict], diagnostics: dict) -> dict:
    baseline = {row["slot_id"]: (row["status"], row["reason"]) for row in diagnostics["scores"]}
    comparable = set(baseline) - {
        slot for slot, status in baseline.items() if status[0] == "unclassified"
    }
    case_ids = {slot.rsplit(":", 3)[0] for slot in comparable}
    gold = _load_dev_gold(root, manifest, case_ids)

    def key(row: dict) -> tuple[str, tuple[str, ...], str]:
        final = row["final"]
        return final["benchmark_id"], tuple(final["domain_constraints"]), final["postcondition"]

    original = {row["slot"]: key(row) for row in rows if row["arm"] == "baseline"}
    changed = {
        key(row) for row in rows if row["slot"] in comparable and "final" in row
        and key(row) != original[row["slot"]]
    }
    ordered = sorted(changed)
    inputs = [(gold[bid], pre, post) for bid, pre, post in ordered]
    with ProcessPoolExecutor(max_workers=6) as pool:
        scored = dict(zip(ordered, pool.map(_strict_check, inputs), strict=True))
    result = {}
    for arm in ARMS:
        group = [row for row in rows if row["arm"] == arm]
        outcomes = {}
        for row in group:
            slot = row["slot"]
            if slot not in comparable:
                continue
            outcomes[slot] = (
                ("censored", row["missing"]) if "missing" in row else
                baseline[slot] if key(row) == original[slot] else scored[key(row)]
            )
        result[arm] = {
            **_strict_summary(outcomes),
            "missing_slots": sum("missing" in row for row in group),
            "archive_calls": sum(
                step["source"] == "archive" for row in group for step in row["calls"]
            ),
            "live_calls": sorted({
                step["source"] for row in group for step in row["calls"]
                if step["source"] != "archive"
            }),
            "observed_tautologies": sum(
                row.get("final", {}).get("postcondition") == "ret == ret" for row in group
            ),
            "recovered_formulas": sum(
                "after_delimiter_repair" in step for row in group for step in row["calls"]
            ),
            "by_slot": outcomes,
        }
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--env", type=Path)
    parser.add_argument("--live", action="store_true")
    options = parser.parse_args()
    run(options.output, options.env, options.live)


if __name__ == "__main__":
    main()
