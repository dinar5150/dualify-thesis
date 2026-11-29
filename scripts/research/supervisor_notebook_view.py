"""Display functions embedded in the standalone supervisor notebook."""

import json
import subprocess
import sys
from difflib import unified_diff
from html import escape

CASE_NOTES = {
    "swap": "Gold задаёт перестановку двух полей. Исходный SMT-тип допускал лишние поля.",
    "average": "Gold задаёт интервал между минимумом и максимумом непустого списка.",
    "csv_first_column": "Нужно взять префикс до первой запятой в каждой входной строке.",
    "zipped_pairs": "Авторский эталон проверяет число пар. Содержимое проверяется отдельно.",
    "next_departure": "Результат — первый подходящий рейс. Одной кратности интервалу недостаточно.",
    "extract_expression": "Проекция авторского домена в SMT допускает больше строк.",
    "parse_input": "В SMT терялся тип строки в кортеже. В старом gold терялась прямоугольность.",
    "determine_column": "Вход состоит из трёх L/R. Эталон задаёт диапазон столбцов.",
    "solve": "Исправленный эталон требует разных значений. Источники расходятся по домену.",
    "duration": "Границы дней берутся из конструктора Entry, а вырезанное тело считает оба конца.",
}


def pre(value):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
    return f"<pre style='white-space:pre-wrap;overflow-wrap:anywhere'>{escape(text)}</pre>"


def details(title, body, *, opened=False):
    state = " open" if opened else ""
    return f"<details{state}><summary><b>{escape(str(title))}</b></summary>{body}</details>"


def columns(original, improved, repeat):
    return (
        "<table style='width:100%;table-layout:fixed;text-align:left'>"
        "<thead><tr><th style='width:50%'>Исходный · E0 R0</th>"
        f"<th style='width:50%'>Исправленный · E6 R{repeat}</th></tr></thead>"
        f"<tbody><tr><td style='vertical-align:top;text-align:left'>{original}</td>"
        f"<td style='vertical-align:top;text-align:left'>{improved}</td></tr></tbody></table>"
    )


def table(headers, rows):
    heads = "".join(f"<th>{escape(str(v))}</th>" for v in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{escape(str(v))}</td>" for v in row) + "</tr>" for row in rows
    )
    return f"<table><thead><tr>{heads}</tr></thead><tbody>{body}</tbody></table>"


def select_trace(evidence, task, channel, attempt, repeat):
    if task not in evidence["cases"] or channel not in {"code", "spec"}:
        raise ValueError("Выберите задачу из списка и канал code или spec.")
    if type(attempt) is not int or attempt not in {1, 2, 3, 4} or str(repeat) not in {"0", "1"}:
        raise ValueError("Попытка от 1 до 4, повтор E6 — 0 или 1.")
    selected = evidence["cases"][task]
    traces = selected["traces"][channel]
    return {
        **selected,
        "task": task,
        "channel": channel,
        "attempt": attempt,
        "repeat": str(repeat),
        "old": traces["original"][attempt - 1],
        "new": traces["improved"][str(repeat)][attempt - 1],
    }


def trace_title(selected):
    return (
        f"{selected['task']} · {selected['channel']} · попытка {selected['attempt']} "
        f"· E6 R{selected['repeat']}"
    )


def view_data(selected):
    case = selected["case"]
    channel = selected["channel"]
    old, new = case[f"original_{channel}"], case[f"corrected_{channel}"]
    difference = "\n".join(
        unified_diff(
            old.splitlines(),
            new.splitlines(),
            "E0",
            "E6",
            lineterm="",
        )
    )
    return (
        f"<p><b>{escape(trace_title(selected))}</b></p>"
        + f"<p>{escape(CASE_NOTES[selected['task']])}</p>"
        + pre(case["signature"])
        + columns(
            details("Вход канала", pre(old), opened=True),
            details("Вход канала", pre(new), opened=True),
            selected["repeat"],
        )
        + details("Разница во входных данных", pre(difference or "Текст канала совпадает."))
        + details(
            "Два эталона для оценки",
            columns(
                pre(selected["original_gold"]),
                pre(selected["corrected_gold"]),
                selected["repeat"],
            ),
        )
        + details("Источники и проверенные наблюдения", pre(selected.get("data_evidence", {})))
    )


def request_messages(call):
    request = call["request"]
    return "\n\n".join(f"[{row['role']}]\n{row['content']}" for row in request.get("messages", []))


def _route(trace):
    if not trace["calls"]:
        return "Детерминированный перевод из Python в формулу. Запросов к LLM 0."
    return f"Записано LLM-вызовов: {len(trace['calls'])}."


def call_stage(call):
    stage = call["stage"]
    recorded = call.get("recorded_stage", stage)
    return stage if recorded == stage else f"{stage} (в журнале {recorded})"


def view_prompts(selected):
    def side(trace):
        blocks = f"<p>{escape(_route(trace))}</p>"
        for i, call in enumerate(trace["calls"], 1):
            parameters = {k: v for k, v in call["request"].items() if k != "messages"}
            label = f"{i}. {call_stage(call)} · {call['id']}"
            blocks += details(label, pre(parameters) + pre(request_messages(call)))
        return blocks

    old, new = selected["old"], selected["new"]
    result = columns(side(old), side(new), selected["repeat"])
    if old["calls"] and new["calls"]:
        first, second = request_messages(old["calls"][0]), request_messages(new["calls"][0])
        difference = "\n".join(
            unified_diff(
                first.splitlines(), second.splitlines(), "исходный", "исправленный", lineterm=""
            )
        )
        result += details("Разница текстов первых запросов", pre(difference or "Тексты совпадают."))
    return result


def response_text(response):
    if not isinstance(response, dict):
        return response
    choices = response.get("choices")
    if choices:
        return choices[0].get("message", {}).get("content")
    return response


def view_responses(selected):
    def side(trace):
        blocks = f"<p>{escape(_route(trace))}</p>"
        for i, call in enumerate(trace["calls"], 1):
            response = call["response"]
            label = f"{i}. {call_stage(call)} · HTTP {call['status']}"
            packet = "Сохранённый JSON ответа"
            if call.get("capture") == "provider_error_code_only":
                packet = "Архивный код ошибки провайдера"
            provenance = {
                k: call[k]
                for k in ("id", "http_artifact", "capture", "posts", "retries")
                if k in call
            }
            blocks += details(
                label,
                pre(response_text(response))
                + details(packet, pre(response))
                + details("Источник и транспортные повторы", pre(provenance)),
                opened=(i == 1),
            )
        if not trace["calls"]:
            blocks += details("Результат компиляции", pre(trace["raw_candidate"]), opened=True)
        return blocks

    return columns(side(selected["old"]), side(selected["new"]), selected["repeat"])


def view_validation(selected):
    def side(trace):
        diagnostic = trace["diagnostics"]
        steps = ""
        for name, state in diagnostic.get("validation", {}).items():
            count = len(state.get("errors", []))
            steps += details(f"{name} · ошибок: {count}", pre(state))
        if "pre_infix" in diagnostic:
            steps += details("Проверка до инфиксной нормализации", pre(diagnostic["pre_infix"]))
        return (
            details("Кандидат до нормализации", pre(trace["raw_candidate"]), opened=True)
            + steps
            + details(
                "Сводка разбора и repair",
                pre(
                    {
                        key: value
                        for key, value in diagnostic.items()
                        if key not in {"validation", "pre_infix"}
                    }
                ),
            )
            + details("Кандидат после обработки", pre(trace["normalized_candidate"]), opened=True)
        )

    return columns(side(selected["old"]), side(selected["new"]), selected["repeat"])


def smt_checks(trace):
    verdict = trace["verdict"]
    checks = verdict.get("checks") or verdict.get("comparison", {}).get("checks") or {}
    singleton = (verdict.get("singleton_csv_witness") or {}).get("checks", {})
    return {**checks, **{f"csv_singleton_{name}": query for name, query in singleton.items()}}


def view_solver(selected):
    def side(trace):
        verdict = trace["verdict"]
        title = f"{verdict['status']} · {verdict['reason'].split(': {', 1)[0]}"
        result = "<p><b>" + escape(title) + "</b></p>"
        if trace["scorer_variant"] == "original":
            result += "<p>Исходный архив хранит выражения и статусы без полного SMT-LIB.</p>"
        for name, query in smt_checks(trace).items():
            if isinstance(query, dict):
                result += details(
                    f"{name} · {query.get('status', '?')}",
                    pre({key: value for key, value in query.items() if key != "smt2"})
                    + (pre(query["smt2"]) if query.get("smt2") else ""),
                )
        if "nonvacuity_ground_witness" in verdict:
            result += details(
                "Конкретный пример информативности",
                pre(verdict["nonvacuity_ground_witness"]),
            )
        result += details(
            "Полный текст причины и сводка оценщика",
            pre(
                {
                    key: value
                    for key, value in verdict.items()
                    if not isinstance(value, (dict, list))
                }
            ),
        )
        return result

    return columns(side(selected["old"]), side(selected["new"]), selected["repeat"])


def view_contrast(selected):
    channel, index = selected["channel"], selected["attempt"] - 1
    channel_traces = selected["traces"][channel]
    controls = {
        "E0": channel_traces["original"],
        **channel_traces.get("alternatives", {}),
        "E6": channel_traces["improved"]["0"],
    }
    traces = [(f"{name} R0", slots[index]) for name, slots in controls.items()]
    if selected["repeat"] == "1":
        traces.append(("E6 R1 · выбранный повтор", selected["new"]))
    rows = []
    formulas = ""
    for label, trace in traces:
        verdict = trace["verdict"]
        rows.append((label, verdict["status"], verdict["reason"].split(": {", 1)[0]))
        formulas += details(
            label,
            pre(
                {
                    "slot_id": trace["slot_id"],
                    "formula": trace["normalized_candidate"],
                    "reason": verdict["reason"],
                }
            ),
        )
    return table(("Условие и повтор", "Статус", "Причина"), rows) + details(
        "Формулы и идентификаторы попыток",
        formulas,
    )


PANELS = (
    ("Вход и эталоны", view_data),
    ("Фактические промпты", view_prompts),
    ("Ответы модели", view_responses),
    ("Разбор и repair", view_validation),
    ("Запросы Z3 и вердикты", view_solver),
    ("Контроль: что меняли по отдельности", view_contrast),
)


def spec_example(experiment):
    def formula(candidate):
        return {key: candidate[key] for key in ("domain_constraints", "postcondition")}

    blocks = ""
    for name, example in experiment["examples"].items():
        if isinstance(example, list):
            edits = ""
            for record in example:
                occurrence, edit = record["occurrence"], record["edit"]
                verdict = edit["verdict"]
                edits += details(
                    f"{occurrence['arm']} · позиция {occurrence['position']} · {verdict['status']}",
                    pre(
                        {
                            "до": formula(record["original"]["normalized"]),
                            "после": formula(edit["candidate"]),
                            "причина вердикта": verdict["reason"],
                        }
                    ),
                )
            blocks += details(f"{name} · зафиксированные правки", edits)
            continue
        trajectory = ""
        for index, call in enumerate(example["calls"], 1):
            trajectory += details(
                f"Вызов {index} · {call['id']}",
                pre(request_messages(call)) + pre(response_text(call["response"])),
            )
        rows = [
            (index, slot["verdict"]["status"], slot["verdict"]["reason"])
            for index, slot in enumerate(example["slots"], 1)
        ]
        blocks += details(
            name,
            trajectory
            + table(("Позиция", "Статус", "Причина"), rows)
            + details(
                "Итоговые формулы",
                pre([formula(slot["candidate"]) for slot in example["slots"]]),
            ),
        )
    return blocks


def replay_query(smt2, timeout_ms=5000):
    """Evaluate a saved obligation in an isolated solver process."""
    code = """import json, sys
try:
    import z3
except ModuleNotFoundError:
    print(json.dumps({'status': 'missing_z3'}))
    sys.exit(0)
request = json.load(sys.stdin)
result = {'z3': z3.get_full_version()}
try:
    solver = z3.Solver()
    solver.set(timeout=request['timeout_ms'])
    solver.from_string(request['smt2'])
    answer = solver.check()
except z3.Z3Exception as error:
    result.update(status='process_error', error=str(error))
    print(json.dumps(result))
    sys.exit(1)
result['status'] = str(answer)
if answer == z3.sat:
    result['model'] = solver.model().sexpr()
elif answer == z3.unknown:
    result['reason'] = solver.reason_unknown()
print(json.dumps(result))
"""
    settings = {"timeout_ms": timeout_ms}
    process_timeout = timeout_ms / 1000 + 5
    try:
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=False,
            input=json.dumps({"smt2": smt2, **settings}),
            timeout=process_timeout,
        )
    except subprocess.TimeoutExpired:
        return {**settings, "status": "process_timeout", "process_limit_s": process_timeout}
    except OSError as error:
        return {**settings, "status": "process_error", "error": str(error)}
    try:
        observed = json.loads(result.stdout)
    except json.JSONDecodeError:
        observed = {"status": "process_error", "error": result.stderr or result.stdout}
    return {**settings, "exit_code": result.returncode, **observed}
