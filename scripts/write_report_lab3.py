import json
import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    results = ROOT / "results/lab3"
    performance = json.loads((results / "performance.json").read_text(encoding="utf-8"))
    demo = json.loads((results / "demo.json").read_text(encoding="utf-8"))
    checks = json.loads((results / "verification.json").read_text(encoding="utf-8"))
    pytest_output = next(row["stdout"] for row in checks if "pytest" in row["command"])
    match = re.search(r"(\d+) passed", pytest_output)
    assert match is not None
    count = match.group(1)
    table = []
    medians = {}
    for row in performance["medians"]:
        medians[(row["workload"], row["mode"])] = row
        table.append(f"| {row['workload']} | {row['mode']} | {row['wall_seconds']:.6f} | "
                     f"{row['throughput_tasks_per_second']:.3f} | {row['successful_tasks_per_second']:.3f} | {row['errors']} |")
    io_speedup = medians[("delayed_io", "sequential")]["wall_seconds"] / medians[("delayed_io", "threads")]["wall_seconds"]
    cpu_speedup = medians[("cpu_token_ast", "sequential")]["wall_seconds"] / medians[("cpu_token_ast", "processes")]["wall_seconds"]
    statuses = dict(Counter(job["status"] for job in demo["jobs"]))
    environment = performance["environment"]
    report = '''# Лабораторная работа №3

## Конкурентная обработка и состояние системы

**Московский авиационный институт**, институт №8, кафедра 806.  
Дисциплина: «Библиотеки и фреймворки Python».  
Студент: Лисняк А.В. Группа: М8О-103СВ-26.  
Преподаватель: Халид С.А.  
Траектория: **Python Core**. Уровень: **основной**.  
Дата подготовки: **1 декабря 2026 года**.

## 1. Результат и выполненные требования

Существующий проект ЛР1–2 дополнен управляемым исполнителем заданий, SQLite-хранилищем
и CLI. Сохранены исходная схема Submission, неизменяемые версии, анализаторы ЛР1,
token/AST ЛР2 и 86 прежних тестов. Ранее изменённые пользователем документы ЛР2
сохранены в docs/lab2/. Runtime не использует сторонних зависимостей.

Реализованы AnalysisJob, отдельная постановка, ограниченные concurrency и очередь,
тайм-аут, отмена, collect-errors, атомарное сохранение результата, идемпотентность,
новые попытки без потери истории и чтение отчёта после перезапуска CLI.
Подробное соответствие пунктам ТЗ: docs/REQUIREMENTS.md.
HTTP, авторизация и MLflow относятся к другим траекториям и не требуются этому варианту.
Дополнительное углубление не заявляется.

## 2. Архитектура

| Компонент | Ответственность |
|---|---|
| job_models.py | Неизменяемый AnalysisJob, статусы, формат контекста и отчёта |
| job_repository.py | Общий интерфейс и контракт состояний; in-memory и SQLite реализации |
| job_runner.py | Постановка JobService, ограниченный asyncio-планировщик, sync-адаптер |
| job_worker.py | Вызов зарегистрированного синхронного analyze в управляемом процессе |
| job_analyzers.py | length/template/declaration из ЛР1; адаптация token/AST ЛР2; диагностика |
| jobs_cli.py | submit/analyze/status/report/run/cancel через SQLite |
| scripts/benchmark_lab3.py | Сравнение sequential, ThreadPoolExecutor и ProcessPoolExecutor |

Вся модель проекта не превращалась в async: доменные структуры, парсинг,
анализаторы и репозиторий синхронны. Асинхронно организованы ожидание процессов,
управление заданиями и остановка. Анализ CPU выполняется вне event loop.
Вызовов eval/exec для кода сдач нет: анализатор разбирает текст, tokenize и AST.

Для token/AST JobService фиксирует список подходящих принятых кандидатов
того же задания от других студентов. В config_hash входят Assignment, mode,
config_version, threshold, extra_templates и ID/hash всех кандидатов.
Контекст восстанавливается по неизменяемым сохранённым версиям. Отчёт относится
к одной основной сдаче, а объяснения similarity содержат ID/hash и диапазоны кандидата.
Сходство и review_required сохраняют смысл ручного разбора из ЛР2.

## 3. AnalysisJob и переходы состояний

У каждой попытки есть job_id, submission_id, submission_hash, analyzer_id,
config_hash, сохранённый config_json, idempotency_key, status, attempt_no,
timeout_seconds, created_at, updated_at, started_at, finished_at, error_code,
error_message и флаг cancel_requested. Timestamps — ISO 8601 в UTC.

| Исходное состояние | Событие | Новое состояние |
|---|---|---|
| Нет задания | Успешная постановка | pending |
| pending | Освободился слот исполнителя | running |
| pending | Отмена до старта | cancelled |
| running | Валидный отчёт и успешная транзакция | succeeded |
| running | Ошибка адаптера, отчёта либо записи | failed |
| running | Истёк timeout | timed_out |
| running | Отмена и завершённая очистка процесса | cancelled |
| running после прерванного запуска | Новый run получил эксклюзивный lock | failed / interrupted |

Терминальные состояния не перезаписываются поздней отменой или ошибкой.
Отмена running сначала сохраняет cancel_requested. Исполнитель отменяет задачу,
завершает дочерний процесс и только затем фиксирует cancelled. Если отмена успела
попасть в БД до commit результата, finish_success не разрешает публикацию отчёта.
Если commit уже завершён, cancel возвращает прежний succeeded.

Тайм-аут покрывает запуск рабочего процесса и выполнение analyze. Ожидание в
очереди в этот timeout не входит. Очистка процесса выполняется после срабатывания
тайм-аута и может немного увеличить фактическое время до терминального статуса.

## 4. Лимиты и владение ресурсами

queue_limit ограничивает число pending при постановке. Проверка вместимости,
ключа и INSERT выполняются в одной транзакции. При заполнении возвращается
queue_full; принятый ранее Submission сохраняется. Повтор существующего ключа
возвращает тот же job даже при полной очереди. Журнал завершённых заданий
сохраняется и не является ожидающей очередью.

JobRunner берёт из хранилища только число заданий, для которого есть свободные слоты.
concurrency_limit ограничивает одновременно выполняемые задачи; слот не освобождается
до завершения процесса и очистки. В тесте удерживаемой очистки второй job остаётся
pending до освобождения ресурса. Пакет из 20 заданий показал максимум 3 активных
анализатора при лимите 3; настоящая демонстрация также измеряет максимум 3 дочерних процесса.

Синхронный анализ запускается через asyncio.create_subprocess_exec. Это адаптация
существующего analyze без изменения его синхронного контракта. Поток Python нельзя
безопасно принудительно остановить, а отмена Future уже запущенного процесса в общем
пуле сама по себе не прекращает функцию. Поэтому управляемым job выбран отдельный
процесс: его можно terminate, при необходимости kill, затем await и reap.

Родитель держит stdin worker открытым на всё время анализа. Отдельный сторожевой
поток worker ждёт EOF этого канала; при смерти родителя даже зависший диагностический
анализатор завершится с кодом 70. Тест закрывает этот канал после события ready.
Обычная остановка и тайм-аут всегда дожидаются дочернего процесса. Отмена во время
самого запуска также защищена очисткой. active_pids после завершения пуст.

CancelledError в задаче выполнения фиксируется в истории и повторно выбрасывается.
Планировщик собирает отмену отдельного job как результат пакета. Внешняя отмена
самого run распространяется вызывающему коду после очистки. Ctrl+C CLI даёт код 130;
уже начатые задания отменяются, ещё не начатые остаются pending в SQLite.
Тестовые барьеры — asyncio.Event и Queue, а не случайные sleep.

Политика collect-errors сохраняет результаты остальных заданий. Повторов адаптера
нет: временные retries относятся к следующей работе. ThreadPoolExecutor и
ProcessPoolExecutor в эксперименте закрываются контекстными менеджерами.

## 5. Хранение и граница транзакции

SQLite содержит submissions, jobs, reports и metadata версии схемы. Сдача хранится
как канонический JSON с SHA-256; запись с тем же ID и другим содержимым даёт conflict.
Первоначальная версия не изменяется. FK связывает jobs с submissions, reports — с jobs.
idempotency_key уникален, job_id отчёта также уникален.

Успешное завершение:

1. BEGIN IMMEDIATE; проверяется running, отмена, версия сдачи и контекст.
2. Валидируется AnalysisReport: hash, analyzer/version, config_hash, score, timestamps и evidence.
3. INSERT отчёта.
4. UPDATE job в succeeded с finished_at.
5. COMMIT. При любой ошибке ROLLBACK откатывает обе операции.

Дополнительно SQLite trigger запрещает UPDATE succeeded без существующего отчёта.
В приложении нет отдельной публичной операции «пометить succeeded без отчёта».
SQLite включён с foreign_keys=ON и WAL; другая CLI-сессия может читать историю и
отправлять cancel во время выполнения. Соединения не разделяются между процессами.

Для демонстрации создан trigger, который прерывает UPDATE succeeded после INSERT
отчёта. Получен storage_error; число отчётов до/после равно 20, новой строки отчёта нет.
После rollback исполнитель отдельной транзакцией фиксирует failed/storage_error.
Общий параметризованный контракт проверяет rollback и для in-memory реализации:
её транзакция восстанавливает снимок словарей при исключении.

Если само хранилище недоступно и запись failed невозможна, ошибка попадает в
fatal_errors; запуск не объявляется успешным. Оставшийся running при следующем
владельце lock однозначно закрывается как interrupted.

## 6. Идемпотентность и рестарт

Ключ сравнивается по (submission_hash, analyzer_id, config_hash). Одинаковая тройка
возвращает прежний job_id и attempt_no независимо от terminal-статуса. Другая
тройка по тому же ключу даёт conflict. Параметр timeout сохранён в первой попытке;
повтор ключа не меняет ни timeout, ни историю.

После failed повтор с прежним ключом не выполняет анализ снова. Новый ключ создаёт
новую попытку с новым job_id и следующим attempt_no для той же тройки.
В демонстрации оба задания test-error остаются failed с номерами 1 и 2.

Один файл БД обслуживает только один работающий JobRunner. Межпроцессный файловый
lock снимается ОС при смерти процесса. Новый run сначала получает lock, затем
переводит оставшиеся running в failed/interrupted. Pending сохраняются и выполняются
явной командой run. Уже succeeded и их отчёты не пересоздаются. Автоматического
повторного исполнения прерванного running нет — для него требуется новый ключ.
status/report сами не выполняют анализ и не восстанавливают задания.

Это детерминированная политика основного уровня; автоматическое продолжение
прерванных попыток и ограниченные повторы конкурентной записи как углубление не заявляются.

## 7. CLI и демонстрация защиты

```bash
python -m school_lab submit data/lab2/submissions.jsonl --db data/lab3/school.sqlite
python -m school_lab analyze --db data/lab3/school.sqlite \\
  --assignments data/lab2/assignments.json --analyzer token --limit 20 \\
  --concurrency-limit 3 --queue-limit 20 --timeout 10 --key-prefix first-run
python -m school_lab status --db data/lab3/school.sqlite
python -m school_lab report JOB_ID --db data/lab3/school.sqlite
```

JOB_ID заменяется идентификатором из вывода. Постановка отдельно:
analyze с --enqueue-only; выполнение: run --db ... . Отмена в другом терминале:
cancel JOB_ID --db ... . CLI печатает итоговые статусы и отдельные отказы постановки.
Коды выхода: 0 — успешно/pending принят; 1 — неверные данные, отказ либо неуспешная
попытка; 2 — недоступный файл/ошибка аргументов; 130 — Ctrl+C.

```bash
python scripts/demo_lab3.py
```

Демонстрация использует настоящие процессы и сохраняет demo.json, demo.sqlite:
20 succeeded при лимите 3, pending cancel, running cancel после ready, timed_out,
adapter_error, повтор ключа, conflict, новый attempt, rollback и interrupted recovery.
Новый процесс CLI читает прежний report_id; исходный hash Submission неизменен.
Итог демонстрации: DEMO_STATUSES; всего 28 попыток и 21 отчёт.
Все jobs терминальны, активных дочерних процессов после завершения нет.

## 8. Измерения

ENVIRONMENT

Фиксированы 20 задач, concurrency=3, seed=20261201, по 3 повтора. Порядок задач
задан seed и одинаков для режимов; порядок режимов чередуется. Wall time —
perf_counter от начала выполнения до выхода из контекста executor, включая создание
и закрытие пула. Процессы создаются методом spawn. Все 15 исходных замеров сохранены.

Две нагрузки:

- Delayed I/O: 20 вызовов источника с управляемой задержкой 0.04 секунды; внешняя сеть не используется.
- CPU: каждая из 20 задач делает 250 циклов parse_submission, извлечения token/AST
  для пары небольших программ и расчёта Jaccard. Это реальная обработка признаков ЛР2,
  повторённая для измеримой нагрузки, без чтения БД и сериализации полных отчётов.

В каждой нагрузке ровно один контролируемый RuntimeError после обработки задачи
с index=7. Ожидается 19 результатов и 1 ошибка во всех режимах. Хеши всех результатов
и ошибок совпали между режимами и повторами — ошибка не прекращает пакет.
Throughput total=N/wall включает все завершённые попытки, successful=(N-errors)/wall.

| Нагрузка | Режим | Wall time, с | Всего задач/с | Успешных/с | Ошибок из 20 |
|---|---|---:|---:|---:|---:|
PERFORMANCE_TABLE

Таблица содержит медианы трёх повторов. Для источника с задержкой потоки дали
IO_SPEEDUP× относительно последовательного режима. Для CPU процессы дали
CPU_SPEEDUP×; потоки для этого CPU-примера сопоставимы с последовательным исполнением.
Это согласуется с тем, что ожидание может перекрываться в потоках, а обработка
Python AST на данной сборке CPython не получает такого же параллелизма в потоках.

Для CPU выбран процессный sync-адаптер. Сам benchmark использует пул, а JobRunner
создаёт отдельный процесс на попытку ради принудительной отмены. Поэтому ускорение
пула не приписывается CLI целиком: короткие jobs дополнительно оплачивают запуск
worker, передачу снимка кандидатов и транзакции SQLite. На другой машине или малой
нагрузке выигрыша может не быть. Измерения не обещают ускорение любых анализаторов.

## 9. Проверки и воспроизводимость

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e . -r requirements-dev.txt
python scripts/reproduce.py
```

Быстрая проверка без повторных нагрузочных замеров:
`python scripts/reproduce.py --skip-benchmark`. Прежний эксперимент:
`python scripts/reproduce.py --lab2 --skip-benchmark`.

Фактически: **TEST_COUNT passed**, ruff — All checks passed,
mypy — no issues found in 22 source files. verification.json содержит команды
и их stdout/stderr. Репозиторные тесты запускают одни проверки для memory/SQLite;
отдельные интеграционные тесты создают новые процессы CLI.

Проверены: лимит 3 для 20 jobs; очередь; pending/running cancel; реальный hang;
тайм-аут во время запуска и анализа; отсутствие дочерних процессов после остановки;
CancelledError; адаптерная ошибка; продолжение остальных jobs; невалидный отчёт;
идемпотентность; payload conflict; новая попытка; rollback; защита succeeded;
чтение после закрытия/перезапуска; lock двух runner и policy interrupted.
События и готовность worker устраняют зависимость от случайного времени sleep в тестах.

Собран wheel school_lab-0.3.0-py3-none-any.whl. Проверка изолированной установки
сверяет каждый .py в wheel с исходниками, создаёт чистый venv, устанавливает
без сети и dev-зависимостей, затем отдельными CLI выполняет submit, AST analyze,
status и report. Worker также запускается из установленного пакета. Лог —
installation_check.json. Сам код тестов и измерений использует стандартную библиотеку;
pytest/ruff/mypy нужны только при разработке.

## 10. Ограничения

1. Это локальная CLI-система, не распределённая очередь или HTTP-сервис.
   Один файл SQLite имеет одного runner; SQLite использует busy timeout 5 секунд,
   собственной политики повторов записи нет.
2. Pending устойчивы к перезапуску; running закрываются как failed/interrupted.
   Автоматического возобновления внутри ранее начатого анализа нет.
3. queue_limit ограничивает pending, но не полный журнал истории и не весь объём
   сохранённых Submission. Рост диска и размера снимков кандидатов требует отдельной политики.
4. Отдельный процесс на job даёт строгую очистку, но стоит дороже пула для мелких задач.
   Остановка может завершиться позже дедлайна из-за terminate/kill/reap.
5. Базовые анализаторы не исполняют студенческие программы. Process isolation здесь
   нужна для управления жизненным циклом анализатора и не заявляется как sandbox для недоверенного кода.
6. Измерения описывают только синтетические фиксированные нагрузки. Значения времени,
   UUID и timestamps меняются при повторе; смысл результатов, статусы сценариев и хеши нагрузочных
   исходов воспроизводятся при той же версии Python и параметрах.
7. Результаты similarity сохраняют ограничения ЛР2: маленький учебный корпус,
   несовершенная нормализация и отсутствие доказательства нарушения по score.

## 11. Сдача

Готовая папка и ZIP включают исходники, тесты, README, AI_USAGE, отчёт, измерения,
демонстрационную историю и wheel. Сохранена прежняя локальная история проекта ЛР2;
новые коммиты имеют суффиксы stage-a и lab-3, теги — lab-3-stage-a и lab-3.
Промежуточный снимок создавался после проверки executor; итоговый — после
демонстраций, измерений и проверки упаковки. Реальные студенческие работы и секреты
в поставку не добавлялись.
'''
    report = report.replace("PERFORMANCE_TABLE", "\n".join(table))
    report = report.replace("ENVIRONMENT", f"Python {environment['python']}; {environment['platform']}; "
                            f"os.cpu_count()={environment['cpu_count']}; SQLite {environment['sqlite']}.")
    report = report.replace("IO_SPEEDUP", f"{io_speedup:.2f}").replace("CPU_SPEEDUP", f"{cpu_speedup:.2f}")
    report = report.replace("TEST_COUNT", count).replace("DEMO_STATUSES", json.dumps(statuses, ensure_ascii=False))
    (ROOT / "REPORT.md").write_text(report, encoding="utf-8")
    print("Updated REPORT.md from saved lab-3 artifacts")


if __name__ == "__main__":
    main()
