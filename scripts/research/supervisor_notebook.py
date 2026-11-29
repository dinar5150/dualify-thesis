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

Исследовательский срез dev на 29 ноября 2026 года. Ноутбук показывает,
как исходный Dualify извлекал формальные контракты и что изменилось в форке.
Все примеры для метрик взяты из десяти авторских задач. Промпты, ответы,
формулы и результаты проверки сохранены внутри файла.

Контракт состоит из **предусловия** и **постусловия**. Предусловие задаёт
допустимые входы. Постусловие задаёт допустимые результаты `ret` на этих
входах. **Gold** — проверенный эталон для сравнения. Он может описывать одно
свойство результата, например длину списка. Поэтому точная формула результата
и эталон иногда логически различаются, хотя обе согласуются с кодом.

**Маршрут одной задачи**

`данные → промпт → ответ → разбор и repair → формула → Z3 → вердикт`

В исходном варианте **E0** модель получает код или текст и формулирует
контракт. При ошибке Dualify может передать сообщение валидатора обратно
модели, попробовать более простой ответ и в итоге вернуть заглушку.
Исправленный вариант **E6** получает проверенный контекст автора. На
поддержанных кодовых конструкциях он строит формулу детерминированно.
В остальных случаях он использует компактный промпт и нормализацию
логических связок. Затем отдельный оценщик сравнивает результат с эталоном.

**Как читать.** Ниже уже показан один полный пример. Для нового выберите
параметры в разделе «Выбор задачи» и выполните ячейки трассы. При наличии
`ipywidgets` просмотрщик в разделе 7 обновляет стадии автоматически.
Разворачиваемые блоки хранят полные тексты. Чтобы выполнить все ячейки,
откройте файл в Jupyter и используйте **Run All**. Для повторного запуска
решателя установите `z3-solver` в окружение ядра. Ключ API не нужен.

Если Jupyter ещё не установлен, используйте Python 3.11 или новее.
В каталоге со скачанным файлом на Linux или macOS выполните:

```bash
python3 -m venv .venv-dualify-notebook
.venv-dualify-notebook/bin/python -m pip install jupyterlab ipywidgets z3-solver==4.16.0.0
.venv-dualify-notebook/bin/jupyter lab Dualify_Dev_Walkthrough.ipynb
```
"""


CHOOSE = """
## Выбор задачи

Начните с `csv_first_column` в канале `code`. Это пример, в котором видны
и попытки repair, и детерминированная формула после исправления.

| Что посмотреть | Задача | Канал | Попытка |
| --- | --- | --- | --- |
| Несколько вызовов repair и перевод из Python без LLM | `csv_first_column` | `code` | 1 |
| Упущенные границы дней и два фактических промпта | `duration` | `code` | 1 |
| Неоднородный кортеж и ошибка исходного оценщика | `parse_input` | `code` | 1 |
| Требование ближайшего рейса и неотрицательного времени | `next_departure` | `code` | 1 |
| Преднамеренно частичное свойство результата | `average` | `spec` | 1 |

`code` передаёт код, `spec` передаёт естественно-языковое описание.
Позиции 1–4 — четыре попытки из основного сравнения. Для E6 есть два
повтора, `0` и `1`. Слева всегда архивный E0. Позиция синхронизирует
просмотр, а каждый вариант генерации использует свой сохранённый ответ.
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
     видны промежуточные стадии, решения о repair и результат компиляции.
     Заглушка `ret == ret` типизируется, но не ограничивает результат.
     Исправленная нормализация использует проверенные преобразования
     связок. Наличие разбираемой формулы само по себе качества не гарантирует.
     """,
        "view_validation",
    ),
    (
        "Z3 и вердикт",
        """
     Оценщик ищет вход или результат, допустимый только одной стороной.
     `sat` даёт свидетельство различия. `unsat` исключает различие в данном
     запросе. `unknown` оставляет вопрос открытым. В улучшенном протоколе
     такие проверки выполняются отдельно для двух направлений по входу и
     по выходу. Дополнительно проверяются информативность и допустимость
     контракта. У исходного оценщика объём сохранённой диагностики зависит
     от места остановки. В частности, при ошибке типа запрос может не дойти
     до решателя. Записанный SMT-LIB можно раскрыть и повторить ниже.
     """,
        "view_solver",
    ),
    (
        "Что изменилось по отдельности",
        """
     Сравнение крайних вариантов E0 и E6 показывает совокупный эффект.
     Эта ячейка показывает, что произошло с выбранной позицией в контролях
     R0. E0→E1 меняет генератор. E0→E2 переоценивает те же кандидаты.
     E0→E3 меняет вход и gold для штатного генератора. E3→E4 меняет только
     оценщик. E5→E6 меняет вход и gold при гибридном генераторе и улучшенном
     оценщике. Изменившийся текст получает новый архивный ответ.
     """,
        "view_contrast",
    ),
]


PICKER = """
try:
    import ipywidgets as widgets
except ImportError:
    print("Меняйте TASK, CHANNEL, ATTEMPT и REPEAT в ячейке выбора, затем запускайте стадии.")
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
    def refresh(_change=None):
        selected = select_trace(EVIDENCE, task_picker.value, channel_picker.value,
                                attempt_picker.value, repeat_picker.value)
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
# E6 проверяет новый контракт. E2 берёт исходный кандидат и исходный gold.
# E0 показывает архивные выражения и статусы в ячейке выше.
# Для примера CSV в E2 можно выбрать csv_singleton_pre_xor.
SCORER_TRACE = "E6"
QUERY_NAME = "additional_candidate_input"
scorer_traces = {"E0": TRACE["old"], "E6": TRACE["new"],
                 "E2": TRACE["traces"][CHANNEL]["alternatives"]["E2"][ATTEMPT - 1]}
checks = smt_checks(scorer_traces[SCORER_TRACE])
saved_query = checks.get(QUERY_NAME, {})
if saved_query.get("smt2"):
    observed = replay_query(saved_query["smt2"])
    display(HTML(table(("Условие", "Запрос", "В архиве", "При повторе"),
                       [(SCORER_TRACE, QUERY_NAME, saved_query["status"], observed["status"])])))
    if observed.get("model") or observed.get("reason"):
        display(HTML(pre(observed)))
    if observed["status"] == "missing_z3":
        print("Установите z3-solver в окружение ядра для повторного запуска.")
else:
    names = [name for name, entry in checks.items()
             if isinstance(entry, dict) and entry.get("smt2")]
    print("Доступные сохранённые запросы:", ", ".join(names) if names else "нет")
    if SCORER_TRACE == "E0":
        print("Полного SMT-LIB для E0 в архиве нет. Для того же кандидата используйте E2.")
"""


METRICS = """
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
display(HTML(details("Поштучные результаты, расходы и методология", pre(EVIDENCE["summary"]))))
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
`next_departure` и отдельные следы слепого исправления.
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
## Что было сделано с начала форка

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
### Как прочитать этот трейс на примере CSV

Оставьте `csv_first_column / code / 1 / R0`, чтобы повторить этот маршрут.

1. **Данные.** Функция берёт часть каждой строки до первой запятой. В примере
   Python использует поиск позиции запятой и затем срез.
2. **Первый ответ.** Модель записала срез и вызов `.index()` прямо в формуле.
   Валидатор также нашёл неподдерживаемую запись связок и импликации.
3. **Repair.** Модель поменяла срез на `Extract`, но оставила `.index()`.
   На третьем вызове она записала ограничение на индекс в заключении
   импликации. Для `i = Length(lines)` эта импликация требует
   `i < Length(lines)`. Так исходное предусловие стало невыполнимым.
4. **Финал.** В архиве сохранилось только постусловие о числе строк.
   Оно потеряло правило первой запятой. Исходный оценщик оставил вердикт
   неопределённым. Контроль E2 нашёл расхождение домена на той же формуле
   для списка из одной строки. Повторите `csv_singleton_pre_xor` в E2.
5. **Исправленный путь.** Компилятор прочитал поиск запятой из Python. Он
   потребовал запятую во входной строке. Выход должен быть префиксом без
   запятой. Если дописать к этому префиксу запятую, результат всё ещё
   должен быть префиксом входной строки. Так формула указывает первую
   запятую через `PrefixOf`, `Contains` и `Concat`.
6. **Доказательство.** Четыре запроса о различии с gold дали `unsat`.
   Отдельные запросы на информативность остались `unknown`. Для них
   сохранён конкретный вход `['a,b,c', ',x', 'a,']`. Формула принимает
   `['a', '', 'a']` и отвергает `['a,b', '', 'a']`. Пример подтверждает
   информативность, а эквивалентность доказана четырьмя общими запросами.
   Эта попытка подтверждена без вызова LLM.

Теперь выберите `duration / code / 1 / R0`, чтобы сравнить два реально
отправленных промпта. Сначала посмотрите, откуда взялись границы дней.
Затем найдите их в формуле и сравните запросы о расхождении доменов.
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
Указанные ниже контрольные суммы относятся к исходным артефактам.
В репозитории ноутбук можно пересобрать командой
`PYTHONPATH=src:. poetry run python -m scripts.research.supervisor_notebook`.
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
        _cell("code", data, jupyter={"source_hidden": True}),
        _cell("code", renderer, jupyter={"source_hidden": True}),
        _cell("markdown", CHOOSE),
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
        if function == "view_solver":
            cells.append(_cell("code", REPLAY))
    cells.extend(
        [
            _cell("markdown", CSV_WALKTHROUGH),
            _cell(
                "markdown",
                """
            ## 7. Просмотрщик всех задач

            После запуска ячейки выберите задачу, канал, попытку и повтор E6.
            Все шесть панелей обновляются сразу. Чтобы отдельно запустить
            запрос Z3 для той же позиции, задайте её в ячейке «Выбор задачи».
            Для выпадающих списков достаточно `ipywidgets` в окружении ядра.
            """,
            ),
            _cell("code", PICKER),
            *[_cell(kind, source) for kind, source in demo_cells()],
            _cell("markdown", METRICS),
            _cell("code", METRIC_TABLE),
            _cell("markdown", SPEC),
            _cell("code", SPEC_TABLE),
            _cell("markdown", HISTORY + "\n" + _history()),
            _cell("markdown", END),
            _cell(
                "markdown",
                """
                ### Два зафиксированных состояния

                Исторический dev-прогон собрал 100 из 100 попыток и получил
                статус `BLOCKED` из-за типа `parse_input` в исходном оценщике.
                Исторический freeze фиксирует 0 запросов к held-out.

                Исследовательский срез использует последующие исправления и
                сравнения на dev. Для этого ноутбука исходные артефакты сверены
                с деревом зафиксированного коммита.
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
