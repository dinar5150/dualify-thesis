"""Offline-оценка RQ1 (покрытие) и RQ2 (ранжирование) без LLM-вызовов."""

import argparse
import json
import math
from collections import Counter
from pathlib import Path
from statistics import mean

from experiments.synthetic.audit import audit_dataset
from experiments.synthetic.contracts import compare, score
from experiments.synthetic.generate import (
    K,
    dataset_hash,
    load_json,
    plan,
    request_body,
    save_json,
)


def parse_response(record: dict, count: int) -> tuple[list, dict]:
    """Не заменяем пропущенные позиции новыми генерациями."""
    details = {}
    try:
        body = json.loads(record["response_text"])
        choice = body["choices"][0]
        if not isinstance(choice, dict):
            raise ValueError("choice is not an object")
        usage = body.get("usage")
        details = {
            "response_id": body.get("id"), "model": body.get("model"),
            "system_fingerprint": body.get("system_fingerprint"),
            "finish_reason": choice.get("finish_reason"),
            "usage": usage if isinstance(usage, dict) else {},
        }
        payload = json.loads(choice["message"]["content"])
        entries = payload["candidates"]
        if not isinstance(entries, list):
            raise ValueError("candidates is not an array")
        details["returned_count"] = len(entries)
    except (ValueError, KeyError, TypeError, IndexError) as error:
        entries = []
        details["parse_error"] = f"{type(error).__name__}: {error}"
    # Сверх запланированного k не считаем, недостающие слоты остаются пустыми.
    return (entries[:count] + [None] * count)[:count], details


def confidence(candidate: object) -> float:
    if isinstance(candidate, dict):
        value = candidate.get("confidence")
        if type(value) in (float, int) and 0 <= value <= 1:
            return float(value)
    # Отсутствующая или неправильная самооценка идёт последней.
    return -1.0


def pass_at_k(n: int, c: int, k: int) -> float:
    """Ожидаемое покрытие равномерной подвыборки размера k."""
    if not (0 <= c <= n and 1 <= k <= n):
        raise ValueError("invalid n, c, k")
    return 1.0 - math.comb(n - c, k) / math.comb(n, k)


def ordered_metrics(statuses: list[str], order: list[int]) -> dict:
    n = len(order)
    ordered = [statuses[i] for i in order]
    first = next((i for i, status in enumerate(ordered, 1)
                  if status == "equivalent"), None)
    return {
        "coverage": {str(k): int("equivalent" in ordered[:k])
                     for k in (1, 2, 4, 8) if k <= n},
        "optimistic_coverage": {
            str(k): int(any(s in {"equivalent", "inconclusive"} for s in ordered[:k]))
            for k in (1, 2, 4, 8) if k <= n
        },
        "top1": int(first == 1),
        "first_correct_rank": first,
        "reciprocal_rank": 1 / first if first else 0.0,
        "checks_until_success_or_exhaustion": first or n,
    }


def random_metrics(statuses: list[str]) -> dict:
    n = len(statuses)
    c = statuses.count("equivalent")
    u = statuses.count("inconclusive")
    # Математическое ожидание по всем равновероятным перестановкам.
    # При отсутствии успеха reciprocal rank = 0, а бюджет проверок = n.
    distribution = [
        (r, math.comb(n - r, c - 1) / math.comb(n, c))
        for r in range(1, n - c + 2)
    ] if c else []
    return {
        "coverage": {str(k): pass_at_k(n, c, k) for k in (1, 2, 4, 8) if k <= n},
        "optimistic_coverage": {
            str(k): pass_at_k(n, c + u, k) for k in (1, 2, 4, 8) if k <= n
        },
        "top1": c / n,
        "reciprocal_rank": sum(p / r for r, p in distribution),
        "checks_until_success_or_exhaustion": (
            sum(r * p for r, p in distribution) if c else n
        ),
    }


def summarize_order(metrics: list[dict]) -> dict:
    return {
        "coverage": {k: mean(m["coverage"][k] for m in metrics)
                     for k in metrics[0]["coverage"]},
        "optimistic_coverage": {
            k: mean(m["optimistic_coverage"][k] for m in metrics)
            for k in metrics[0]["optimistic_coverage"]
        },
        "top1": mean(m["top1"] for m in metrics),
        "mrr": mean(m["reciprocal_rank"] for m in metrics),
        "mean_checks": mean(m["checks_until_success_or_exhaustion"] for m in metrics),
    }


def evaluate_pool(case: dict, candidates: list, method: str) -> dict:
    verdicts = [score(case, candidate) for candidate in candidates]
    statuses = [v["status"] for v in verdicts]
    order = list(range(len(candidates)))
    ranking = sorted(order, key=lambda i: confidence(candidates[i]), reverse=True)
    result = {
        "case_id": case["id"], "family": case["family"],
        "candidates": candidates, "verdicts": verdicts,
        "generation_order": ordered_metrics(statuses, order),
        "status_counts": dict(Counter(statuses)),
    }
    if method == "independent":
        # Только независимые вызовы интерпретируем как стандартный pass@k.
        result["independent_pass_at_k"] = {
            str(k): pass_at_k(K, statuses.count("equivalent"), k) for k in (1, 2, 4, 8)
        }
        result["independent_optimistic_pass_at_k"] = {
            str(k): pass_at_k(K, statuses.count("equivalent") + statuses.count("inconclusive"), k)
            for k in (1, 2, 4, 8)
        }
    if method == "joint":
        result["confidence_order"] = [i + 1 for i in ranking]
        result["confidence_ranking"] = ordered_metrics(statuses, ranking)
        result["random_order"] = random_metrics(statuses)
        result["missing_confidence"] = sum(confidence(c) < 0 for c in candidates)
    return result


def summarize_condition(pools: list[dict], requests: list[dict], method: str) -> dict:
    counts = Counter()
    for pool in pools:
        counts.update(pool["status_counts"])
    result = {
        "tasks": len(pools),
        "status_counts": dict(counts),
        "generation_order": summarize_order([p["generation_order"] for p in pools]),
        "requests": len(requests),
        "request_seconds": sum(r["seconds"] for r in requests),
        "prompt_tokens": sum(r["details"].get("usage", {}).get("prompt_tokens", 0) or 0
                             for r in requests),
        "completion_tokens": sum(
            r["details"].get("usage", {}).get("completion_tokens", 0) or 0 for r in requests
        ),
        "requests_with_usage": sum(bool(r["details"].get("usage")) for r in requests),
        "finish_reasons": dict(Counter(
            r["details"].get("finish_reason") or "unknown" for r in requests
        )),
    }
    if method == "independent":
        result["independent_pass_at_k"] = {
            str(k): mean(p["independent_pass_at_k"][str(k)] for p in pools)
            for k in (1, 2, 4, 8)
        }
    if method == "independent":
        result["independent_optimistic_pass_at_k"] = {
            str(k): mean(p["independent_optimistic_pass_at_k"][str(k)] for p in pools)
            for k in (1, 2, 4, 8)
        }
    if method == "joint":
        result["confidence_ranking"] = summarize_order([p["confidence_ranking"] for p in pools])
        result["random_order"] = summarize_order([p["random_order"] for p in pools])
        result["missing_confidence"] = sum(p["missing_confidence"] for p in pools)
        result["top1_gain_vs_generation_order"] = (
            result["confidence_ranking"]["top1"] - result["generation_order"]["top1"]
        )
    return result


def search_pairs(case: dict, spec: list, code: list, ranked: bool = True) -> dict:
    """Первое доказанное совпадение spec/code без доступа к gold.

    Сначала проверяются пары с минимальной суммой рангов (1+1, 1+2, 2+1...).
    Даже совпавшие неправильные контракты могут дать успех сравнения.
    """
    s_order, c_order = list(range(len(spec))), list(range(len(code)))
    if ranked:
        s_order.sort(key=lambda i: confidence(spec[i]), reverse=True)
        c_order.sort(key=lambda i: confidence(code[i]), reverse=True)
    order = sorted(
        ((i, j) for i in range(len(s_order)) for j in range(len(c_order))),
        key=lambda pair: (sum(pair), pair[0]),
    )
    examined = 0
    counts: Counter = Counter()
    for i, j in order:
        a, b = s_order[i], c_order[j]
        verdict = compare(case, spec[a], code[b])
        examined += 1
        counts[verdict["status"]] += 1
        if verdict["status"] == "equivalent":
            return {
                "matched": True, "positions": [a + 1, b + 1],
                "ranks": [i + 1, j + 1], "pairs_examined": examined,
                "status_counts": dict(counts),
            }
    return {"matched": False, "pairs_examined": examined, "status_counts": dict(counts)}


def analyze_pair_search(cases: dict, pools: list[dict]) -> dict:
    joint = {(p["case_id"], p["channel"]): p for p in pools if p["method"] == "joint"}
    results = []
    for case_id in sorted(cases):
        if (case_id, "spec") not in joint or (case_id, "code") not in joint:
            continue
        spec, code = joint[case_id, "spec"], joint[case_id, "code"]
        for ranked in (False, True):
            match = search_pairs(
                cases[case_id], spec["candidates"], code["candidates"], ranked
            )
            # Gold подключается только ПОСЛЕ выбора пары.
            if match["matched"]:
                i, j = match["positions"]
                match["gold_statuses"] = [
                    spec["verdicts"][i - 1]["status"], code["verdicts"][j - 1]["status"]
                ]
            results.append({"case_id": case_id, "ranked": ranked, **match})
    summary = {}
    for ranked in (False, True):
        group = [r for r in results if r["ranked"] == ranked]
        if group:
            summary["confidence" if ranked else "generation_order"] = {
                "tasks": len(group),
                "match_rate": mean(r["matched"] for r in group),
                "both_gold_equivalent_rate": mean(
                    r.get("gold_statuses") == ["equivalent", "equivalent"] for r in group
                ),
                "mean_pairs_examined": mean(r["pairs_examined"] for r in group),
            }
    return {"summary": summary, "tasks": results}


def evaluate(dataset: Path, run: Path, pair_search: bool = False) -> dict:
    config = load_json(run / "manifest.json")
    if dataset_hash(dataset) != config["dataset_sha256"]:
        raise ValueError("Dataset differs from the frozen run")
    cases = load_json(dataset)
    audit = audit_dataset(cases)
    if not audit["passed"]:
        raise ValueError(f"Dataset v4 failed validation: {audit['validation']}")
    jobs = plan(cases, config)
    case_lookup = {case["id"]: case for case in cases}
    raw = {}
    response_ids = set()
    for job in jobs:
        path = run / "requests" / f"{job['id']}.json"
        if not path.exists():
            continue
        record = load_json(path)
        if (record["job_id"] != job["id"] or record["http_status"] != 200
                or record["request"] != request_body(job, config)):
            raise ValueError(f"Unexpected request record: {path}")
        candidates, details = parse_response(record, job["count"])
        response_id = details.get("response_id")
        if response_id:
            if response_id in response_ids:
                raise ValueError(f"Reused provider response ID: {response_id}")
            response_ids.add(response_id)
        raw[job["id"]] = {
            **job, "candidates": candidates, "details": details, "seconds": record["seconds"]
        }

    # Не смешиваем отсутствующий HTTP-запрос с плохим ответом модели.
    # Незавершённое условие не получает итоговой метрики.
    conditions = {}
    pools = []
    for channel in config["channels"]:
        for method in config["methods"]:
            group = [j for j in jobs if j["channel"] == channel and j["method"] == method]
            available = [raw[j["id"]] for j in group if j["id"] in raw]
            condition = f"{channel}/{method}"
            if len(available) != len(group):
                conditions[condition] = {
                    "complete": False, "completed_requests": len(available),
                    "planned_requests": len(group),
                }
                continue
            grouped = {}
            for row in available:
                grouped.setdefault(row["case_id"], []).append(row)
            condition_pools = []
            for case_id, rows in sorted(grouped.items()):
                candidates = [candidate for row in sorted(rows, key=lambda x: x["slot"])
                              for candidate in row["candidates"]]
                pool = evaluate_pool(case_lookup[case_id], candidates, method)
                condition_pools.append(pool)
                pools.append({**pool, "channel": channel, "method": method})
            conditions[condition] = {
                "complete": True, **summarize_condition(condition_pools, available, method)
            }
    failed_log = run / "failed_requests.jsonl"
    failed_requests = len(failed_log.read_text().splitlines()) if failed_log.exists() else 0
    report = {
        "config": config, "complete": len(raw) == len(jobs),
        "completed_requests": len(raw), "planned_requests": len(jobs),
        "failed_http_or_network_attempts": failed_requests,
        "conditions": conditions, "pools": pools,
        "request_details": [
            {"id": row["id"], "details": row["details"], "seconds": row["seconds"]}
            for row in raw.values()
        ],
    }
    if pair_search:
        report["pair_search"] = analyze_pair_search(case_lookup, pools)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("run", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--pair-search", action="store_true")
    args = parser.parse_args()
    output = args.output or args.run / "evaluation.json"
    if output.exists():
        raise SystemExit("Evaluation exists; choose --output to preserve the previous result")
    report = evaluate(args.dataset, args.run, args.pair_search)
    output.parent.mkdir(parents=True, exist_ok=True)
    save_json(output, report)
    print(json.dumps({key: value for key, value in report.items()
                      if key not in {"pools", "request_details"}}, indent=2))
    if not report["complete"]:
        print("INCOMPLETE: only completed conditions have metrics.")


if __name__ == "__main__":
    main()
