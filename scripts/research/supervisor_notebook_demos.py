"""Standalone diagnostic cells for the supervisor notebook."""

from textwrap import dedent


def demo_cells() -> list[tuple[str, str]]:
    cells = [
        (
            "markdown",
            """
            ### Четыре короткие проверки

            Ячейки воспроизводят отдельные шаги на данных dev от проверки условий
            на вход до запросов к Z3. Каждую можно запустить отдельно.
            Первым двум нужен только Python. Для двух проверок Z3 нужен пакет `z3-solver`.
            `sat` означает, что условия выполнимы, `unsat` — что решения для них нет.

            #### `duration` · откуда берётся допустимый вход

            В вырезанном теле метода осталось `end - start + 1`. Порядок дат исходный
            gold сохраняет, а границы дней года задаёт конструктор `Entry`. В
            исследовательский вход для генерации по коду добавили домен конструктора
            `1 <= start <= end <= 366`.

            **Ожидается.** На `(7, 7)` функция возвращает `1`, и обе проверки входа
            проходят. На `(10, 8)` вырезанное тело возвращает `-1`, обе проверки
            запрещают вызов. На `(360, 367)` тело возвращает `8`. Исходный gold
            допускает такой вход, конструктор его исключает.

            Источник — `docs/rq1/research/autonomous-data.md`, строка `duration`.
            """,
        ),
        (
            "code",
            """
            def duration(start, end):
                return end - start + 1


            for start, end in [(7, 7), (10, 8), (360, 367)]:
                gold_domain = start <= end
                constructor_domain = 1 <= start <= end <= 366
                print(
                    f"{(start, end)}: тело → {duration(start, end)}, "
                    f"gold допускает → {gold_domain}, Entry допускает → {constructor_domain}"
                )
            """,
        ),
        (
            "markdown",
            """
            #### `csv_first_column` · почему отклоняется сравнение с запятой

            В архивном repair `0059` (`csv_first_column / spec / 1`) модель
            написала `lines[i][j] == ','`.
            Нормализатор пометил литерал как символ `Char(',')`. Исходный валидатор
            запрещает `Char`. Если разрешить вызов, следующий шаг с пустым ID задачи
            всё равно заменяет скобки с аргументом на `ret`. В эксперименте добавили
            `Char` в список допустимых вызовов и передали непустой ID.

            **Ожидается.** Сначала в списке запрещённых вызовов появится `Char`, затем
            получится `lines[i][j] == Charret`. С непустым ID сохраняется рабочая
            запись `lines[i][j] == Char(',')`. Это воспроизведение двух преобразований
            одной части формулы. Условие, что запятая первая, проверяется отдельно.

            Источник — `docs/rq1/supervisor/02-dualify-z3-failure-analysis.md`, `exp-char`.
            """,
        ),
        (
            "code",
            r"""
            import ast
            import re

            expression = ast.parse("lines[i][j] == ','", mode="eval")
            comparison = expression.body
            comparison.comparators[0] = ast.Call(
                func=ast.Name(id="Char", ctx=ast.Load()),
                args=[comparison.comparators[0]],
                keywords=[],
            )
            normalized = ast.unparse(expression)
            calls = {node.func.id for node in ast.walk(expression) if isinstance(node, ast.Call)}
            original_allowed = {"And", "Exists", "Length"}  # Фрагмент списка валидатора.
            updated_allowed = original_allowed | {"Char"}
            print("После нормализации:", normalized)
            print("Исходный список, запрещены:", sorted(calls - original_allowed))
            print("После добавления Char, запрещены:", sorted(calls - updated_allowed))


            def replace_benchmark_call(source, benchmark_id):
                pattern = rf"\b{re.escape(benchmark_id)}\s*\([^)]*\)"
                return re.sub(pattern, "ret", source)


            print("Пустой ID:", replace_benchmark_call(normalized, ""))
            print("Непустой ID:", replace_benchmark_call(normalized, "csv_first_column"))
            """,
        ),
        (
            "markdown",
            """
            #### `parse_input` · как тип результата открывает проверку

            Функция возвращает `(ширина, высота, строка)`. Dualify берёт тип первого
            компонента и переводит весь кортеж в последовательность целых. Поэтому
            выражение `Length(ret[2])` из gold падает при переводе. Позиционный
            кортеж Z3 даёт третьему полю сорт `String`.

            **Ожидается.** Исходный перевод выдаёт `Non-sequence passed as a sequence`.
            С позиционным кортежем длина третьего поля имеет тип `Int`. Отдельный запрос
            о домене даёт `sat` на `lines=[]`. Архивный финал с `pre=[]` допускает
            пустой список, а исходное предусловие gold требует хотя бы одну строку.
            Такой свидетель выявляет несовпадение предусловий независимо от постусловия.

            Источник — `docs/rq1/research/corrected-gold.md`, раздел «Вердикты тех же
            кандидатов».
            """,
        ),
        (
            "code",
            """
            try:
                import z3
            except ImportError:
                print("Для этой проверки нужен пакет z3-solver.")
            else:
                old_ret = z3.Const("old_ret", z3.SeqSort(z3.IntSort()))
                try:
                    z3.Length(old_ret[2])
                except z3.Z3Exception as error:
                    print("Исходный перевод:", error)

                result_sort, _, (_, _, text) = z3.TupleSort(
                    "ParseResult", [z3.IntSort(), z3.IntSort(), z3.StringSort()]
                )
                ret = z3.Const("parse_ret", result_sort)
                print("С позиционными типами:", text(ret).sort(), "→", z3.Length(text(ret)).sort())

                lines_sort = z3.SeqSort(z3.StringSort())
                lines = z3.Const("lines", lines_sort)
                gold_pre = z3.Length(lines) > 0
                candidate_pre = z3.BoolVal(True)  # Архивное pre=[] означает отсутствие ограничений.
                solver = z3.Solver()
                empty_input = lines == z3.Empty(lines_sort)
                status = solver.check(empty_input, candidate_pre, z3.Not(gold_pre))
                print("lines=[] удовлетворяет предусловию кандидата и нарушает gold:", status)
            """,
        ),
        (
            "markdown",
            """
            #### `average` · как записать уже найденное моделью свойство

            Кандидат №5 в spec-прогоне R0 задал непустой список и границы
            `min(numbers) <= ret <= max(numbers)`. В Dualify `min` и `max` сворачивают
            отдельные числа. При одном аргументе `numbers` возвращается сама
            последовательность, и сравнение с `ret` падает при переводе.

            У непустого списка минимум и максимум достигаются на элементах списка.
            Нижнюю границу можно выразить как «есть элемент `<= ret`», верхнюю — как
            «есть элемент `>= ret`», в обоих случаях с индексом внутри списка.

            ```text
            And(Exists([i], And(0 <= i, i < Length(numbers), numbers[i] <= ret)),
                Exists([j], And(0 <= j, j < Length(numbers), numbers[j] >= ret)))
            ```

            **Ожидается.** В исходной записи получится сорт `Seq(Real)` и `sort mismatch`.
            При каждой длине от 1 до 6 ячейка раскрывает `Exists` в `Or` по известным
            индексам. Z3 выдаёт `unsat` на запрос о различии интервальной записи
            и её раскрытия, при произвольных вещественных элементах данной длины.
            В архивном офлайн-пересчёте оценщик подтвердил эквивалентность формулы
            с кванторами интервальному gold и непустоту её домена.

            Источник — `docs/rq1/research/spec-blind-repair.md`, пример `average`.
            """,
        ),
        (
            "code",
            """
            try:
                import z3
            except ImportError:
                print("Для этой проверки нужен пакет z3-solver.")
            else:
                def extreme(*values, maximum):
                    result = values[0]
                    for value in values[1:]:
                        keep = result >= value if maximum else result <= value
                        result = z3.If(keep, result, value)
                    return result


                numbers_sort = z3.SeqSort(z3.RealSort())
                numbers = z3.Const("numbers", numbers_sort)
                ret = z3.Real("average_ret")
                old_min = extreme(numbers, maximum=False)
                old_max = extreme(numbers, maximum=True)
                print("Сорты min(numbers), max(numbers):", old_min.sort(), old_max.sort())
                try:
                    z3.And(ret >= old_min, ret <= old_max)
                except z3.Z3Exception as error:
                    print("Исходный перевод:", error)

                for size in range(1, 7):
                    items = [z3.Real(f"a{k}") for k in range(size)]
                    interval = z3.And(
                        extreme(*items, maximum=False) <= ret,
                        ret <= extreme(*items, maximum=True),
                    )
                    expanded = z3.And(
                        z3.Or([item <= ret for item in items]),
                        z3.Or([item >= ret for item in items]),
                    )
                    solver = z3.Solver()
                    solver.set(timeout=5000)
                    status = solver.check(z3.Xor(interval, expanded))
                    print(f"Длина {size}, различие формул:", status)
            """,
        ),
    ]
    return [(kind, dedent(source).strip()) for kind, source in cells]
