# RQ1/RQ2 — controlled synthetic experiments

Python **3.12+**, зависимости уже есть в upstream `pyproject.toml`.
Все команды из корня проекта. Не меняем оригинальный Dualify, Z3 или gold
старого benchmark. Используем внешний scalar extractor и оригинальный
`check_equivalence`, без native repair. Это отдельное экспериментальное условие.

## Быстрый старт

```bash
poetry env use python3.12
poetry install
poetry run python -m pytest tests/test_synthetic_experiment.py -q
poetry run python -m experiments.synthetic.dataset results/synthetic-dataset.json --variants 4
poetry run python -m experiments.synthetic.audit results/synthetic-dataset.json
```

32 задачи (12 dev, 20 eval), 8 семейств. Gold задаётся шаблонами, не LLM.
Аудит проверяет self-equivalence, отрицательный контроль, выполнимость
и однозначность gold, а также Python-поведение на конечной сетке.
Он не доказывает соответствие Python на всех входах.
Чтобы изменить задачи, редактируй генератор до первого эксперимента.
Проверка отклоняет JSON, не совпадающий с генератором.

## Генерация

Положи `GROQ_API_KEY` в окружение или локальный `.env`.
Укажи реально доступную бесплатную модель Groq в `--model`.
Пример ниже — только шаблон команды, доступность исторической модели
нужно проверить в Groq Console. Настройку reasoning задавай только
если выбранная модель её поддерживает.

```bash
poetry run python -m experiments.synthetic.generate results/synthetic-dataset.json \
  results/synthetic-dev --split dev --model YOUR_GROQ_MODEL
```

По умолчанию оба канала (spec/code) и три условия:

- single: отдельный запрос, 1 кандидат;
- independent: 8 отдельных запросов, каждый возвращает 1 кандидата;
- joint: 1 запрос, 8 кандидатов с confidence.

В dev при 4 variants это 240 начальных запросов, в eval — 400.
Если квота ограничена, начать с `--methods single joint` в отдельном
каталоге. Это не заменяет independent baseline; отчёт должен указать
отсутствующее сравнение. Для маленького smoke test можно заранее выбрать
`--variants 1` при создании отдельного датасета.

`--interval` задаёт паузу между запросами (по умолчанию 15 секунд).
`--single-tokens` и `--joint-tokens` задают лимиты ответа (256 и 1000).
Не обходить free-tier квоты. При HTTP 429/ошибке остановка; продолжить
той же командой после допустимой паузы. Не менять модель/температуру/
параметры на том же run. Каталог запроса сохраняет точный prompt,
HTTP-ответ и время; ключ API не сохраняется. Успешный HTTP 200 с
невалидным JSON остаётся попыткой, а не поводом для скрытого retry.

После анализа dev зафиксировать настройки и только затем запустить
`--split eval` в новом каталоге с теми же условиями. Не использовать eval
для выбора промпта, модели или количества вариантов. Не переиспользовать
отложенные задачи исходного Dualify.

## Offline-оценка

```bash
poetry run python -m experiments.synthetic.evaluate results/synthetic-dataset.json \
  results/synthetic-dev
```

Результат: `evaluation.json` с verdict/reason/counterexample всех
кандидатов завершённых условий, числом запросов, токенами, coverage@k,
independent pass@k, confidence ranking и аналитическим random baseline.
Ранжирование сравнивает тот же joint-пул; при равном confidence сохраняет
порядок генерации. Missing/invalid/unknown не удаляются из знаменателя;
inconclusive отдельно учитываются в optimistic coverage. Незавершённые
условия не получают метрик. Для повторной оценки используй новый
`--output` (старый файл не перезаписывается).

Gold используется только offline. Coverage@k означает наличие эквивалентного
эталону контракта, а не вероятность успешного production-выбора.
Для RQ2 top-1 измеряет качество выбранного кандидата; MRR и mean checks —
насколько рано встречается правильный кандидат при гипотетическом
gold-guided поиске. Confidence — самооценка, не калиброванная вероятность.
Random baseline рассчитывается точно, без случайного шума.

Дополнительная оценка реального выбора пары spec/code, без доступа к gold:

```bash
poetry run python -m experiments.synthetic.evaluate results/synthetic-dataset.json \
  results/synthetic-dev --pair-search --output results/synthetic-dev/pairs.json
```

Перебор идёт по сумме рангов (до 64 комбинаций на задачу). Сравниваются
исходный порядок и confidence. После первого доказанного совпадения
gold используется только для оценки: оба выбранных контракта могут быть
неправильными. Опция не нужна для основных RQ1/RQ2 и не делает LLM-вызовов.

## Что показать руководителю

Для каждого канала: coverage@1/2/4/8, число invalid/missing/unknown,
запросы и токены для RQ1; top-1, MRR, mean checks для RQ2. Анализировать
отдельно dev/eval и семейства. Варианты одного семейства коррелированы:
32 задачи не означают 32 независимых семантических семейства.
Не объявлять равенство методов статистически доказанным на малом наборе.
Если ответы все правильные или все неправильные, честно зафиксировать
ceiling/floor effect. Не удалять неудачные задачи ради улучшения метрики.

RQ3/PEFT не реализуется сейчас. Формат JSON хранит spec, code, signature,
gold и family, поэтому позднее можно сформировать SFT train/validation
из отдельных семейств, не обучаясь на eval.
