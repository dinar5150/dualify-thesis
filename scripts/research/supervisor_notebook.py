"""Create the standalone Dualify DEV walkthrough with embedded archived evidence."""

import argparse
import base64
import gzip
import hashlib
import json
import subprocess
from pathlib import Path
from textwrap import dedent, wrap

from scripts.research.supervisor_notebook_data import build_evidence
from scripts.research.supervisor_notebook_demos import demo_cells

ROOT = Path(__file__).resolve().parents[2]
UPSTREAM = "7ffd1ae37822096d5b7b573785ee46e877903185"
RESEARCH = "5881e2b0e173f1c0f5a8e6efbe8b7742fd9c4b09"
DATE = "2026-11-29"
DESTINATION = ROOT / "docs/rq1/research/Dualify_Dev_Walkthrough.ipynb"


def _cell(kind: str, source: str, **metadata) -> dict:
    text = dedent(source).strip("\n")
    result = {
        "cell_type": kind,
        "metadata": metadata,
        "source": text.splitlines(keepends=True),
        "id": hashlib.sha256(text.encode()).hexdigest()[:12],
    }
    if kind == "code":
        result.update(execution_count=None, outputs=[])
    return result


def _packed_source(evidence: dict) -> tuple[str, str]:
    packed = gzip.compress(
        json.dumps(evidence, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), mtime=0
    )
    digest = hashlib.sha256(packed).hexdigest()
    pieces = "\n".join(f'    "{line}"' for line in wrap(base64.b64encode(packed).decode(), 96))
    return (
        "# В этом блоке сжаты сохранённые данные эксперимента.\n"
        "import base64\nimport gzip\nimport hashlib\nimport json\n\n"
        "from IPython.display import HTML, display\n\n"
        f"_archive = base64.b64decode(\n{pieces}\n)\n"
        f'assert hashlib.sha256(_archive).hexdigest() == "{digest}"\n'
        "EVIDENCE = json.loads(gzip.decompress(_archive))\n"
        'assert len(EVIDENCE["cases"]) == 10\n'
        'print("Загружены трейсы всех десяти dev-задач.")',
        digest,
    )


def _history() -> str:
    lines = subprocess.check_output(
        [
            "git",
            "-C",
            str(ROOT),
            "log",
            "--reverse",
            "--topo-order",
            "--format=%H%x1f%cs%x1f%s",
            f"{UPSTREAM}..{RESEARCH}",
        ],
        text=True,
    ).splitlines()
    rows = ["| Дата | Коммит | Изменение |", "| --- | --- | --- |"]
    for line in lines:
        commit, date, subject = line.split("\x1f", 2)
        subject = subject.replace("|", "\\|")
        rows.append(f"| {date} | `{commit}` | {subject} |")
    return (
        f"<details>\n<summary>Все {len(lines)} коммитов форка до среза исследования</summary>"
        "\n\n" + "\n".join(rows) + "\n\n</details>"
    )


INTRO = """
# Dualify — от входной задачи до вердикта Z3

**RQ1. Как меняется вероятность получить правильный контракт, если взять
четыре попытки вместо одной?** Результаты на десяти dev-задачах на 29 ноября 2026 года.
Правильный контракт здесь означает подтверждённое совпадение с gold, эталоном задачи.

- **Увеличиваем число попыток внутри одного метода.** У исходного Dualify (E0)
  Pass@1 → Pass@4 составляет **15% → 20%** по коду (`code`) и **10% → 10%**
  по текстовому описанию (`spec`). У исправленного варианта (E6) по коду
  **50% → 60%** в R0 и **47,5% → 50%** в R1, а по тексту **10% → 10%**
  в R0 и **12,5% → 20%** в R1.
- **Меняем генератор при четырёх попытках.** На исходных данных и с исходным
  оценщиком Pass@4 по коду вырос с **20% до 30%** (E0 → E1). В E6 также
  изменились входные данные, эталоны и оценщик. Его итог отражает их совокупный эффект.

[Пример CSV](#csv-example) · [Просмотрщик](#trace-viewer) ·
[Метрики](#metrics) · [Приложение и запуск](#appendix)
"""


CHOOSE = """
## Выбор задачи

В таблице ниже — примеры для просмотра сохранённых запросов, формул и вердиктов.

| Что посмотреть | Задача | Канал | Попытка |
| --- | --- | --- | --- |
| Несколько вызовов repair и перевод из Python без LLM | `csv_first_column` | `code` | 1 |
| Упущенные границы дней и два фактических промпта | `duration` | `code` | 1 |
| Неоднородный кортеж и ошибка исходного оценщика | `parse_input` | `code` | 1 |
| Требование ближайшего рейса и неотрицательного времени | `next_departure` | `code` | 1 |
| Преднамеренно частичное свойство результата | `average` | `spec` | 1 |

Позиции 1–4 — четыре попытки из основного сравнения. Слева отображается
архивный E0 R0. Справа — выбранный повтор E6, R0 или R1. Каждая сторона
показывает свой сохранённый результат для этой позиции.
"""


TRACE_STEPS = [
    (
        "Входные данные",
        """
     Сверьте подпись, текст нужного канала и их разницу. Gold раскрывается
     отдельно. Генератор получает только вход своего канала. В исправленной
     копии сохранён состав dev. Дополнения к данным происходят из
     проверенных авторских материалов. В исходном кодовом входе `swap`
     две формальные подсказки уже находились в docstring. В исправленной
     копии они убраны. Это видно в разнице текстов.
     """,
        "view_data",
    ),
    (
        "Фактические промпты",
        """
     В каждом блоке указаны параметры и все сообщения отправленного запроса.
     Первый вызов создаёт кандидата. Последующие вызовы, если они записаны,
     показывают, что валидатор попросил исправить. При детерминированном
     переводе из кода эта стадия не требует вызова модели. Для сравнения
     двух первых запросов разверните текстовую разницу.
     """,
        "view_prompts",
    ),
    (
        "Ответы модели",
        """
     Первый блок каждой стороны показывает фактический ответ. Дополнительные
     блоки показывают repair. Статус HTTP описывает доставку ответа. Даже
     при HTTP 200 содержимое ещё должно пройти разбор и проверку формулы.
     """,
        "view_responses",
    ),
    (
        "Разбор, нормализация и repair",
        """
     Сравните кандидат до обработки с итоговой формулой. В диагностике
     видны промежуточные стадии и результат компиляции. При repair модели
     отправляют ошибку валидатора и просят поправить формулу.
     После repair для CSV модель потребовала `i < Length(lines)` для всех
     `i >= 0`, включая `i = Length(lines)`.
     Заглушка `ret == ret` типизируется, но не ограничивает результат.
     Исправленная нормализация использует проверенные преобразования
     связок. Наличие разбираемой формулы само по себе качества не гарантирует.
     """,
        "view_validation",
    ),
    (
        "Z3 и вердикт",
        """
     Оценщик (oracle) сравнивает формулу с gold через Z3. Запрос о различии
     получает `sat`, если найден контрпример, или `unsat`, если такого
     контрпримера нет. `unknown` означает, что Z3 не установил ответ.
     `invalid` означает, что формулу кандидата не удалось разобрать или
     типизировать. `inconclusive` — оценщик не смог вынести вердикт.

     **Свидетель для `csv_first_column / code / 1 / R0`.** В E0 осталось
     невыполнимое предусловие и постусловие только о длине списка. Исходный
     вердикт — `inconclusive`. В E2 улучшенный оценщик сравнил тот же
     кандидат с тем же gold. Вход `['a,b']` допустим по gold и запрещён
     кандидатом. Запрос `csv_singleton_pre_xor` дал `sat`. Вход уже
     подставлен, поэтому пустая модель Z3 ожидаема.

     Четыре запроса о различии кандидата E6 с gold дали `unsat`: по два
     направления для входа и выхода. Информативность подтверждена отдельно.
     На входе `['a,b,c', ',x', 'a,']` формула принимает `['a', '', 'a']`
     и отклоняет `['a,b', '', 'a']`.
     """,
        "view_solver",
    ),
    (
        "Что изменилось по отдельности",
        """
     Сравнение крайних вариантов E0 и E6 показывает совокупный эффект.
     Контроли E0–E6 записаны в R0. Для выбранного R1 просмотрщик добавляет
     его вердикт отдельной строкой. E0→E1 меняет генератор. E0→E2
     переоценивает те же кандидаты.
     E0→E3 меняет вход и gold для штатного генератора. E3→E4 меняет только
     оценщик. E5→E6 меняет вход и gold при гибридном генераторе и улучшенном
     оценщике. Изменившийся текст получает новый архивный ответ.
     """,
        "view_contrast",
    ),
]


PICKER = """
def current_trace():
    return select_trace(EVIDENCE, TASK, CHANNEL, ATTEMPT, REPEAT)


try:
    import ipywidgets as widgets
except ImportError:
    print("Задайте TASK, CHANNEL, ATTEMPT и REPEAT в ячейке выбора и запустите её.")
else:
    task_picker = widgets.Dropdown(
        options=sorted(EVIDENCE["cases"]), value=TASK, description="Задача",
    )
    channel_picker = widgets.Dropdown(options=["code", "spec"], value=CHANNEL, description="Канал")
    attempt_picker = widgets.Dropdown(options=[1, 2, 3, 4], value=ATTEMPT, description="Попытка")
    repeat_picker = widgets.Dropdown(options=[0, 1], value=REPEAT, description="E6 R")
    panels = widgets.Accordion(children=[widgets.HTML() for name, fn in PANELS], selected_index=0)
    for i, (title, _) in enumerate(PANELS):
        panels.set_title(i, title)

    def current_trace():
        return select_trace(EVIDENCE, task_picker.value, channel_picker.value,
                            attempt_picker.value, repeat_picker.value)

    def refresh(_change=None):
        selected = current_trace()
        for index, (_, show) in enumerate(PANELS):
            panels.children[index].value = show(selected)
    for control in (task_picker, channel_picker, attempt_picker, repeat_picker):
        control.observe(refresh, names="value")
    refresh()
    sampling_controls = widgets.HBox(
        [channel_picker, attempt_picker, repeat_picker],
        layout=widgets.Layout(flex_flow="row wrap"),
    )
    display(widgets.VBox([task_picker, sampling_controls, panels]))
"""


REPLAY = """
def show_replay(selected, condition, name=None):
    old, new = selected["old"], selected["new"]
    e2 = selected["traces"][selected["channel"]]["alternatives"]["E2"][selected["attempt"] - 1]
    trace = {"E0": old, "E2": e2, "E6": new}[condition]
    checks = smt_checks(trace)
    names = [key for key, query in checks.items() if isinstance(query, dict) and query.get("smt2")]
    name = name or next(iter(names), None)
    title = (f"{selected['task']} · {selected['channel']} · попытка {selected['attempt']} "
             f"· {condition} R{trace['run']}")
    display(HTML(f"<p><b>{escape(title)}</b></p>"))
    print("Доступные запросы Z3:", ", ".join(names) if names else "нет")
    if name not in names:
        if condition == "E0":
            print("E0 хранит выражения и статусы. Для повтора того же кандидата выберите E2.")
        elif name is not None:
            print(f"Запрос {name} отсутствует для этой позиции.")
        return {}, {}

    saved = checks[name]
    settings = EVIDENCE["summary"]["inputs"]
    timeout_ms = settings["timeout_per_query_ms"]
    replayed = replay_query(saved["smt2"], timeout_ms=timeout_ms)
    display(HTML(table(("Запрос", "В архиве", "При повторе", "Z3 в архиве", "Лимит Z3, мс"),
                       [(name, saved["status"], replayed["status"], settings["z3_version"],
                         timeout_ms)])))
    display(HTML(pre(replayed)))
    if replayed["status"] == "missing_z3":
        print("Для повтора установите z3-solver в окружение ядра.")
    return saved, replayed


SCORER_TRACE = "E6"  # E2 повторяет проверку кандидата E0 улучшенным оценщиком.
QUERY_NAME = None  # Первый доступный запрос. Чтобы выбрать другой, скопируйте его имя из вывода.
saved_query, observed = show_replay(current_trace(), SCORER_TRACE, QUERY_NAME)
"""


METRICS = """
<a id="metrics"></a>

## Сравнение на всех десяти задачах

**Строгий oracle pass@4** — доля задач, на которых среди четырёх
запланированных попыток найден хотя бы один контракт, эквивалентный gold.
Все десять задач входят в знаменатель. Ошибки, пропуски и `unknown`
не попадают в числитель. Pass@1 и pass@2 в таблице оцениваются
по подвыборкам из четырёх позиций. Оценка первого фактического
ответа показана отдельно. Качество автоматического выбора одной формулы
требует отдельной оценки.

E0 включает 80 попыток с семплированием из исторического прогона.
Ещё 20 отдельных базовых попыток при температуре 0 зафиксированы в
историческом freeze. Они не входят в сравнение E0–E6. Таблица показывает
архивные вердикты. При повторе отдельные запросы на границе таймаута могут
перейти между `unknown` и доказанным результатом, как в `next_departure`.
Детерминированная часть E6 записывает одну и ту же формулу в четыре
позиции. Для таких задач увеличение k не даёт новых кандидатов.

На исходных данных и оценщике изменение генерации дало **20% → 30%**
для `code` и **10% → 10%** для `spec`. После обоснованных исправлений
данных и оценщика E6 дал **60% и 50%** для `code`, **10% и 20%** для
`spec`. Средние по двум повторам равны **55% и 15%** соответственно.
Разница E0→E6 включает несколько изменений. Отдельный вклад генерации
показывает E0→E1. Девять разобранных задач из десяти не становятся
знаменателем при ошибке оценщика на `parse_input`.
"""


METRIC_TABLE = """
def percent(value):
    return f"{100 * value:.2f}".rstrip("0").rstrip(".").replace(".", ",") + "%"


def passes(channel):
    return " / ".join(percent(channel["passes"][k]) for k in ("1", "2", "4"))


labels = {
    "E0": "Штатная генерация · исходные вход, gold, оценщик",
    "E1": "Гибрид · исходные вход, gold, оценщик",
    "E2": "E0, улучшен оценщик",
    "E3": "Штатная генерация · исправлены вход и gold",
    "E4": "E3, улучшен оценщик",
    "E5": "Гибрид · исходные вход и gold, улучшен оценщик",
    "E6": "Гибрид · исправлены вход и gold, улучшен оценщик",
}
rows = []
for run, arms in EVIDENCE["summary"]["runs"].items():
    for arm, result in arms.items():
        channels = result["by_channel"]
        code, spec = channels["code"], channels["spec"]
        rows.append((f"{arm} R{run}", labels[arm], passes(code), passes(spec),
                     percent(code["observed_prefix_success"]["1"]) + " / "
                     + percent(spec["observed_prefix_success"]["1"])))
display(HTML(table(("Условие", "Что изменено", "Code @1 / @2 / @4", "Spec @1 / @2 / @4",
                    "Фактический первый · code / spec"), rows)))
task_rows = []
for task, record in sorted(EVIDENCE["cases"].items()):
    bid = record["case"]["benchmark_id"]
    row = [task]
    for channel in ("code", "spec"):
        for run, arm in (("0", "E0"), ("0", "E6"), ("1", "E6")):
            per_task = EVIDENCE["summary"]["runs"][run][arm]["by_channel"][channel]["per_task"]
            proved = per_task[bid]["observed_prefix_success"]["4"]
            row.append("да" if proved else "·")
    task_rows.append(row)
display(HTML(details("Какие задачи подтвердились хотя бы в одной из четырёх попыток", table(
    ("Задача", "Code E0", "Code E6 R0", "Code E6 R1", "Spec E0", "Spec E6 R0", "Spec E6 R1"),
    task_rows,
))))
"""


SPEC = """
## Что проверили отдельно для spec-to-contract

Здесь одна позиция означает контракт внутри сохранённого ответа.
**Oracle@k** показывает, встретился ли подтверждённый контракт среди
первых k позиций. При восьми вариантах в одном ответе эти позиции
зависят друг от друга. Это наблюдаемое покрытие. Совместная генерация
из текста сохранила 2/10 при восьми позициях и потребовала примерно
втрое меньше токенов, чем восемь отдельных запросов.

- **Python перед контрактом.** У `next_departure` модель попробовала
  разные реализации ближайшего рейса. Во всех формулах она потеряла
  минимальность результата. Пять ответов достигли лимита длины,
  вернулась 61 пара из 80.
- **Самопроверка в промпте.** У `next_departure` ранние варианты описали
  минимальность, а ограничение `min_time >= 0` появилось только на
  позиции 6. Покрытие при четырёх позициях снизилось, при восьми осталось
  прежним.
- **Слепой офлайн-ремонт.** Ревьюеры получили только формулы и подписи.
  Правки записи сделали 23 позиции пригодными для оценки без новых
  задач в pass@8. Точное раскрытие `min/max` восстановило `average`
  в одном повторе. Офлайн-ремонт и живую генерацию сравниваем отдельно.

В разворачиваемых блоках показаны фактические запросы и формулы для
`next_departure` и отдельные следы слепого исправления. Полные записи
доступны в приложении.
"""


SPEC_TABLE = """
experiment_labels = {
    "joint-spec-sampling": "Прямая генерация",
    "spec-via-python": "Через Python",
    "spec-counterexample-check": "Самопроверка в промпте",
    "spec-blind-repair": "Слепой офлайн-ремонт",
}
rows = []
for name, experiment in EVIDENCE["spec_experiments"].items():
    if name == "spec-blind-repair":
        for run, modes in experiment["summary"].items():
            for mode in ("notation", "with_lowering"):
                r = modes[mode]
                prefix, tasks = r["oracle_prefix_counts"], r["tasks"]
                label = "Правки записи" if mode == "notation" else "Запись и точное раскрытие"
                rows.append((label, run, percent(prefix[3] / tasks), percent(prefix[7] / tasks),
                             "офлайн"))
        continue
    for run, result in experiment["summary"].items():
        prefix, tasks = result["oracle_prefix_counts"], result["n_tasks"]
        label = "Восемь отдельных запросов" if run == "independent" else experiment_labels[name]
        rows.append((label, run, percent(prefix[3] / tasks), percent(prefix[7] / tasks),
                     result["tokens"]["total_tokens"]))
display(HTML(table(("Вариант", "Прогон", "Oracle@4", "Oracle@8", "Токены API"), rows)))
for name, experiment in EVIDENCE["spec_experiments"].items():
    display(HTML(details(experiment_labels[name] + " · архивный пример", spec_example(experiment))))
"""


HISTORY = """
### Что было сделано с начала форка

Исходная точка — Dualify `7ffd1ae37822096d5b7b573785ee46e877903185`.
История ниже охватывает все изменения до исследовательского среза.

| Этап | Зачем нужен | Якорь |
| --- | --- | --- |
| Протокол и split | Зафиксировать 10 dev и 30 held-out задач и метрику | `d0de785`, PR #4 |
| Запись попыток | Сохранить сообщения, ответы и причины repair | PR #5 |
| Пулы и возобновление | Собрать четыре ответа и отличить retry от новой генерации | PR #6–#7 |
| Офлайн-оценка | Сопоставлять те же ответы с gold, сохранять неопределённость и расходы | PR #8 |
| Dev и freeze | Довести сбор до 100 попыток и закрепить результаты | PR #9 |
| Диагностика | Разобрать потери в данных, repair и Z3 | `b43a73e`, `3eec301` |
| Сравнение | Разделить эффекты генерации, данных и оценщика | `df310e2`, `8049b68` |
| Восемь кандидатов | Проверить Python, самопроверку и слепые правки | `ec56723` → `5881e2b` |
"""


CSV_WALKTHROUGH = """
<a id="csv-example"></a>

## Пример `csv_first_column`

Функция оставляет часть каждой строки до первой запятой. Из `['a,b', ',x']`
получаем `['a', '']`. Контракт описывает допустимые входы (предусловие) и
допустимые для них результаты (постусловие).

1. **Исходный Dualify (E0).** Модель перенесла Python-срез и `.index()`
   прямо в формулу. При исправлении по обратной связи валидатора (repair)
   она допустила ошибку в границах индекса. В финале осталось невыполнимое
   предусловие и правило о совпадении длин списков.
2. **Перепроверка (E2).** Улучшенный оценщик нашёл вход, который разрешён
   эталоном и запрещён тем же кандидатом E0.
3. **Исправленный вариант (E6).** Компилятор вывел формулу из кода. Результат
   должен быть префиксом без запятой, за которым в исходной строке идёт
   запятая. Z3 подтвердил совпадение с эталоном.

Ниже видны сохранённые стадии первой попытки по коду. Полные сообщения,
ответы и запросы можно раскрыть прямо в ноутбуке.
"""


END = """
## Итоги и границы проверки

Для code-to-contract детерминированные операции сохранили формальные
свойства, которые модель теряла при repair. Для spec-to-contract
совместная генерация прежде всего снизила расход токенов. Точное
раскрытие одной операции в `average` дало дополнительное подтверждение
в сохранённом пуле. Эти наблюдения относятся к десяти dev-задачам,
которые также использовались при разработке методов.

Эксперименты различают дефект записи, дефект перевода в Z3,
неполный текст, ограниченное свойство в gold и реальную неэквивалентность.
Такая диагностика объясняет, почему меньше заглушек или больше
разбираемых формул сами по себе могут оставить pass@k прежним.

Например, на отдельном техническом воспроизведении 100 архивных финалов
сокращение `ret == ret` с 47 до 7 сопровождалось снижением числа строгих
совпадений с 13 до 11 при прежнем оценщике и эталонах. Убрались заглушки,
но оставались ошибки домена и арности. Это отдельный эксперимент
из `docs/rq1/research/dualify-dev-fixes.md`.

Срез фиксирует исследовательские данные до оценки на held-out.
Её протокол и отдельное разрешение описаны в `docs/rq1/RQ1.md`.
"""


APPENDIX = """
<a id="appendix"></a>

## Приложение

### Запуск и доступ к архиву

Для просмотра сохранённого примера достаточно открыть файл. Для выбора
другой задачи или повтора запроса откройте ноутбук в Jupyter и выполните
**Run All**. Для выпадающих списков нужен `ipywidgets`, для запуска Z3 —
`z3-solver` в окружении ядра. Репозиторий и ключ API не нужны.

Если Jupyter ещё не установлен, используйте Python 3.11 или новее.
В каталоге со скачанным файлом на Linux или macOS выполните следующие команды.

```bash
python3 -m venv .venv-dualify-notebook
.venv-dualify-notebook/bin/python -m pip install jupyterlab ipywidgets z3-solver==4.16.0.0
.venv-dualify-notebook/bin/jupyter lab Dualify_Dev_Walkthrough.ipynb
```

В репозитории ноутбук можно пересобрать командой
`PYTHONPATH=src:. poetry run python -m scripts.research.supervisor_notebook`.

Для доступа к полным записям снимите `#` с нужного вызова и запустите
следующую ячейку. `EVIDENCE` содержит архив целиком в объёме ноутбука.
"""


RAW_DATA = """
# Сохранённые трейсы, формулы, источники, запросы и вердикты по выбранной задаче.
# display(HTML(pre(EVIDENCE["cases"][current_trace()["task"]])))

# Метрики по задачам, расходы и методология.
# display(HTML(pre(EVIDENCE["summary"])))

# Записи дополнительных экспериментов по текстовым спецификациям.
# display(HTML(pre(EVIDENCE["spec_experiments"])))
"""


def _source_hashes(evidence: dict) -> dict:
    paths = (
        "docs/rq1/benchmark-manifest.json",
        "docs/rq1/artifacts/dev-2026-11-22-vpn-freeze.json",
        "docs/rq1/research/autonomous-dev/manifest.json",
        "docs/rq1/research/autonomous-dev/evidence.json",
        "docs/rq1/research/artifacts/oracle-comparison.json",
        "docs/rq1/research/artifacts/oracle-audit.json",
    )
    hashes = {
        **evidence["archive_hashes"],
        **{path: hashlib.sha256((ROOT / path).read_bytes()).hexdigest() for path in paths},
    }
    for path, digest in hashes.items():
        original = subprocess.check_output(["git", "-C", str(ROOT), "show", f"{RESEARCH}:{path}"])
        if hashlib.sha256(original).hexdigest() != digest:
            raise ValueError(f"Source artifact differs from the frozen research commit: {path}")
    return hashes


def build_notebook() -> dict:
    evidence = build_evidence()
    source_hashes = _source_hashes(evidence)
    data, digest = _packed_source(evidence)
    renderer = Path(__file__).with_name("supervisor_notebook_view.py").read_text(encoding="utf-8")
    historical = json.loads(
        (ROOT / "docs/rq1/artifacts/dev-2026-11-22-vpn-freeze.json").read_bytes()
    )
    freeze = {
        "date": DATE,
        "upstream": UPSTREAM,
        "research_commit": RESEARCH,
        "tasks": 10,
        "historical_dev_gate": {
            key: historical[key]
            for key in (
                "verdict",
                "reason",
                "completed_slots",
                "missing_slots",
                "held_out_requests",
            )
        },
        "research_scorer": {
            key: evidence["summary"]["inputs"][key]
            for key in ("z3_version", "timeout_per_query_ms", "bounded_timeout_per_query_ms")
        },
        "archive_sha256": digest,
        "sources_sha256": source_hashes,
    }
    cells = [
        _cell("markdown", INTRO),
        _cell("markdown", CSV_WALKTHROUGH),
        _cell("markdown", CHOOSE),
        _cell("code", data, jupyter={"source_hidden": True}),
        _cell("code", renderer, jupyter={"source_hidden": True}),
    ]
    cells.append(
        _cell(
            "code",
            """
        TASK = "csv_first_column"
        CHANNEL = "code"
        ATTEMPT = 1
        REPEAT = 0
        TRACE = select_trace(EVIDENCE, TASK, CHANNEL, ATTEMPT, REPEAT)
        print("Выбрано:", trace_title(TRACE))
        """,
        )
    )
    for step, (name, explanation, function) in enumerate(TRACE_STEPS, 1):
        cells.append(_cell("markdown", f"## {step}. {name}\n\n" + dedent(explanation).strip()))
        cells.append(_cell("code", f"display(HTML({function}(TRACE)))"))
    cells.extend(
        [
            _cell(
                "markdown",
                """
            <a id="trace-viewer"></a>

            ## 7. Просмотрщик всех задач

            Запустите ячейку и выберите задачу, канал, попытку и повтор E6.
            Если выпадающие списки недоступны, измените значения в ячейке
            «Выбор задачи» и повторно запустите нужные стадии.
            """,
            ),
            _cell("code", PICKER),
            _cell(
                "markdown",
                """
            ### Повтор сохранённых запросов Z3

            Запустите ячейку, чтобы проверить текущую позицию из просмотрщика.
            По умолчанию используется первый доступный запрос E6. Вывод содержит
            имена запросов, которые можно подставить в `QUERY_NAME`.
            Архивный E0 хранит выражения и статусы. Запросы E2 получены улучшенным
            оценщиком на той же формуле и том же gold.
            """,
            ),
            _cell("code", REPLAY),
            _cell(
                "markdown",
                """
            ### Два готовых запроса для примера CSV

            Первая строка проверки повторяет контрпример E2 (`sat`). Вторая
            проверяет, допускает ли кандидат E6 лишний результат (`unsat`).
            Ячейка всегда использует пример CSV, попытку 1 и R0.
            """,
            ),
            _cell(
                "code",
                """
            csv_trace = select_trace(EVIDENCE, "csv_first_column", "code", 1, 0)
            show_replay(csv_trace, "E2", "csv_singleton_pre_xor")
            show_replay(csv_trace, "E6", "additional_candidate_output")
            """,
            ),
            _cell("markdown", METRICS),
            _cell("code", METRIC_TABLE),
            _cell("markdown", SPEC),
            _cell("code", SPEC_TABLE),
            _cell("markdown", END),
            _cell("markdown", APPENDIX),
            _cell("code", RAW_DATA),
            *[_cell(kind, source) for kind, source in demo_cells()],
            _cell("markdown", HISTORY + "\n" + _history()),
            _cell(
                "markdown",
                """
                ### Два зафиксированных состояния

                Исторический dev-прогон собрал 100 из 100 попыток и получил
                статус `BLOCKED` из-за типа `parse_input` в исходном оценщике.
                Исторический freeze фиксирует 0 запросов к held-out.

                Исследовательский срез использует последующие исправления и
                сравнения на dev. Для этого ноутбука исходные артефакты сверены
                с деревом зафиксированного коммита. Контрольные суммы ниже
                относятся к исходным артефактам.
                """,
            ),
            _cell("code", "freeze = " + repr(freeze) + "\ndisplay(HTML(pre(freeze)))"),
        ]
    )
    return {
        "nbformat": 4,
        "nbformat_minor": 5,
        "cells": cells,
        "metadata": {
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python"},
            "dualify_research_freeze": freeze,
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DESTINATION)
    options = parser.parse_args()
    options.output.parent.mkdir(parents=True, exist_ok=True)
    notebook = json.dumps(build_notebook(), ensure_ascii=False, indent=1)
    options.output.write_text(notebook + "\n", encoding="utf-8")
    print(options.output)


if __name__ == "__main__":
    main()
