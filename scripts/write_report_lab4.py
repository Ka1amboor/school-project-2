import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    output = ROOT / "results/lab4"
    performance = json.loads((output / "performance.json").read_text(encoding="utf-8"))
    demo = json.loads((output / "demo.json").read_text(encoding="utf-8"))
    checks = json.loads((output / "verification.json").read_text(encoding="utf-8"))
    test_output = next(row["stdout"] for row in checks if "pytest" in row["command"])
    count = re.search(r"(\d+) passed", test_output).group(1)
    old = json.loads((ROOT / "results/lab2/quality.json").read_text(encoding="utf-8"))
    current = json.loads((output / "lab2_regression/quality.json").read_text(encoding="utf-8"))
    regression = {method: old["methods"][method]["evaluation"] == current["methods"][method]["evaluation"]
                  and old["methods"][method]["threshold"] == current["methods"][method]["threshold"]
                  for method in ("token", "ast")}
    assert all(regression.values())
    (output / "regression.json").write_text(json.dumps(regression, indent=2) + "\n", encoding="utf-8")
    table = "\n".join(
        f"| {int(row['max_attempts'])} | {row['wall_seconds']:.6f} | {row['throughput']:.3f} | "
        f"{int(row['successful'])} | {int(row['errors'])} | {int(row['retries'])} | {int(row['attempts'])} |"
        for row in performance["medians"]
    )
    environment = performance["environment"]
    diagnostic = demo["diagnostics"]
    report = '''# Лабораторная работа №4

## Надёжность интеллектуального сервиса и релиз

**МАИ, институт №8, кафедра 806.**  
Дисциплина: «Библиотеки и фреймворки Python».  
Студент: Лисняк А.В., группа М8О-103СВ-26.  
Преподаватель: Халид С.А.  
**Python Core, основной уровень. Релиз 1.0.0. 6 декабря 2026 года.**

## 1. Результат

Проект ЛР1–3 дополнен классификацией ошибок, ограниченными повторами,
SQLite-журналом попыток и событий, восстановлением, диагностикой, plugin API,
ручными решениями преподавателя и воспроизводимой поставкой wheel.
Сохранены прежние команды, строгая схема Submission и 153 теста предыдущих работ.
Прежние документы сохранены в docs/lab3/ до изменения. Runtime — стандартная библиотека.

Выбран основной Python Core. Backend/AI требования и углублённый уровень не заявляются.
Таблица требований: docs/lab4/REQUIREMENTS.md. Схема и переходы:
docs/lab4/SCHEMA.md. Установка и короткий сценарий: README.md.

## 2. Ошибки и повторы

Permanent: неверная схема, недопустимый код, неверный отчёт, конфигурация или обычный
сбой plugin. Неверный Submission не создаёт job; invalid_code/plugin_failure/invalid_report
завершают попытку без автоматического повтора. Ошибочный plugin не отменяет другие job.

Transient: объявленная недоступность зависимости, timeout, сбой хранения и interrupted.
Политика хранится вместе с job: max_attempts, backoff_base, backoff_cap, jitter, random_seed.
В примере max_attempts=3, base=0.02 с, cap=0.2 с, jitter=0.2, seed=20261206.
Backoff удваивается, ограничивается cap и получает управляемое случайное смещение.
Случайный генератор и sleep подменяются в тестах; произвольные случайные sleep
для синхронизации не используются. По умолчанию библиотечный API сохраняет поведение
ЛР3 с одной попыткой; CLI ЛР4 выбирает три. Повтор существующего ключа не меняет
уже зафиксированную политику, timeout или идентичность job.

Автоматический повтор сохраняет job_id, закрывает предыдущую запись attempts,
увеличивает attempt_no/retry_count и удерживает слот исполнителя во время backoff.
Число параллельных анализаторов остаётся ограниченным; очередь не расширяется
из-за повторов. max_attempts ограничивает число исполнений внутри job, а attempt_no
продолжает историческую нумерацию попыток ЛР3. После окончательного failed новую
попытку по инициативе пользователя создаёт новый ключ.

## 3. Журнал и восстановление

Добавлены attempts, job_events, teacher_decisions и schema_revisions. Обновление
БД ЛР3 аддитивное: прежние JSON и отчёты не перезаписываются, новые поля читаются
со значениями по умолчанию. Корректность старых данных проверена тестом.

Попытка хранит фазу executing/computed/finished, timestamps, status, duration_ms,
error_code и error_kind. Позиция обработки определяется сохранёнными job и их
попытками; отдельный ненадёжный счётчик позиции файла не используется.

В двух точках реально завершался процесс CLI:

| Точка | До рестарта | Политика | После рестарта |
|---|---|---|---|
| after_compute, exit 91 | running, computed, канонического отчёта нет | interrupted записывается в историю; в пределах max_attempts повторяется тот же job | succeeded, две попытки, один отчёт |
| after_save, exit 92 | succeeded, отчёт сохранён, acknowledged_at пуст | готовый канонический результат читается и подтверждается | succeeded, одна попытка, прежний report_id |

Восстановление выполняется только владельцем эксклюзивного runner-lock. При
исчерпанном лимите interrupted становится failed, при принятой отмене — cancelled.
Если остановка произошла во время backoff, продолжается уже запланированная попытка:
лимит не уменьшается второй раз. Завершённые job остаются завершёнными.

Report и succeeded записываются атомарно. UNIQUE(job_id) исключает второй
канонический отчёт. Повторное сохранение эквивалентного результата возвращает
первый отчёт; несовместимый результат даёт result_conflict. При неизвестном
результате commit исполнитель сначала читает хранилище: если отчёт уже есть,
подтверждает его, не пересчитывая анализ. Это проверено отдельным тестом.

Timeout не доказывает отсутствие внешнего побочного эффекта. Идемпотентность
публикации здесь обеспечена job_id и транзакцией SQLite. Для стороннего сервиса
потребуется его собственный ключ; произвольные внешние записи безопасными не объявляются.
Worker отслеживает EOF канала родителя и завершается после его гибели.

## 4. Диагностика

JobEvent содержит correlation_id, job_id, attempt_no, status, duration_ms,
error_code, analyzer_version, event и created_at. Correlation_id сохраняется
между попытками. Журнал экспортируется JSONL командой logs.

Логи не содержат исходный код, полный контекст или тексты исключений. Причины
представлены контролируемыми кодами. Тест передаёт исключение с секретом и
фрагментом кода и проверяет их отсутствие в логах и диагностике.
Человек находит проблемный job по correlation/job/attempt и коду причины.

diagnostics содержит число job по статусам, число попыток и повторов,
сумму измеренных длительностей, незавершённые job и неподтверждённые результаты.
Для прерванной попытки длительность может быть неизвестна, а не подменяется
временем простоя до восстановления. Сводка run отдельно измеряет wall time.
Общий журнал сбоев демонстрации находится в results/lab4/events.jsonl.

## 5. Plugin API

Синхронный контракт Analyzer сохранён: analyze(Submission, AnalysisContext) → AnalysisReport.
Plugin задаётся доверенной конфигурацией module:Class, analyzer_id, version и api_version=1.
Фабрика вызывается без аргументов в управляемом worker. Совпадение ID/версии,
структура отчёта, hash, score и evidence проверяются перед публикацией.

Поставлены word-count, broken-plugin, flaky-plugin и offline-plugin.
Broken завершается один раз и не мешает остальным. Flaky дважды объявляет
TransientError, затем возвращает собственный отчёт; fallback за другой метод не выдаётся.
Offline исчерпывает три попытки и остаётся failed/dependency_unavailable.
Внешний line-count из examples/custom_plugin.py запускается только изменением
конфигурации/PYTHONPATH, без изменения ядра. Это проверено контрактным тестом,
новым CLI и установленным wheel вне исходного каталога.

Подробности: docs/lab4/PLUGIN_API.md. Plugin — доверенный Python-код,
а процессная изоляция здесь управляет отменой и не является security sandbox.

## 6. Решение преподавателя

TeacherDecision хранится отдельно: decision_id, report_id, teacher_id, outcome,
rationale, created_at и явно разрешённый public_feedback. Outcome принимает
no_issue, needs_clarification либо policy_violation. Для последнего требуется
непустое rationale; score его не создаёт и не подставляет.

Анализатор возвращает только AnalysisReport и не имеет API записи решений.
Единственный путь создания решения в сценарии — явная CLI-команда decide.
Два разных решения добавляются как история с разными ID. Изменения отчёта нет.

В demo студент отправляет работу с AI-декларацией. Преподаватель читает основания,
сохраняет needs_clarification, затем после пояснения no_issue. Student-report
возвращает свой отчёт, outcome и разрешённую обратную связь, исключая внутренние
rationale. Другой student_id получает not_found. Это учебная проверка принадлежности:
локальный CLI доверяет оператору и не реализует настоящую аутентификацию.

## 7. Эксперименты

ENVIRONMENT

На одном фиксированном наборе из 20 синтетических задач сравнивались max_attempts=1
и max_attempts=3 при concurrency=3 и queue_limit=20. По три повтора; порядок режимов
чередовался, seed=20261206. Нагрузка: 12 обычных plugin, 4 flaky, 2 offline, 2 broken.
Wall time включает worker, журнал, backoff, commit и очистку, но не первичную постановку.
Throughput = 20 / wall time, то есть число завершённых job, включая неуспешные.

| max_attempts | Wall time, с | Job/с | Succeeded | Failed | Повторов | Исполнений |
|---:|---:|---:|---:|---:|---:|---:|
PERFORMANCE_TABLE

Медианы трёх повторов; все шесть запусков, параметры и среда сохранены в performance.json.
Повторы восстановили четыре временно ошибавшихся job, но увеличили число исполнений
и задержку. Permanent не повторялись. Это не обещание ускорения: надёжность имеет цену.
Хеши исходов совпали между повторами каждого режима.

На фиксированных парах ЛР2 повторно рассчитаны token/AST. Пороги, матрицы ошибок,
precision/recall/F1 и доля неопределённых совпали с сохранённой оценкой ЛР2.
Результат — lab2_regression/quality.json и regression.json. Надёжность исполнения
не выдаётся за рост качества самого метода сходства.

## 8. Проверки релиза

Фактически: **TEST_COUNT passed**, ruff — All checks passed, mypy — no issues found
in 27 source files. Включены 153 прежних теста и проверки исчерпания повторов,
permanent/transient, двух crash, повторной публикации, неизвестного commit,
отсутствия секретов, внешнего plugin, истории решений, backup/restore и старой БД.

check_installation_lab4.py сверяет исходники с wheel, создаёт чистый venv в
временном каталоге вне проекта и устанавливает пакет без сети/dev-зависимостей.
Разные процессы CLI выполняют submit, flaky analysis с двумя повторами, решение,
student-report, внешний plugin и backup/restore. Лог — installation_check.json.

Отдельная проверка другим студентом или преподавателем **ожидается**, по ответу
пользователя. Автоматический тест не называется такой проверкой. Команды и ожидаемый
результат сохранены в docs/lab4/PEER_CHECK.md; результат человеком не выдумывается.

Основная демонстрация содержит DEMO_JOBS job, DEMO_ATTEMPTS исполнений, 4 канонических
отчёта и два решения преподавателя. demo.json сохраняет точные команды, exit codes,
результаты crash и публичный ответ студенту; demo.sqlite позволяет открыть историю
новым процессом. Отдельные искусственные отказы в demo являются ожидаемыми проверками.

## 9. Установка и передача

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --no-index --no-deps wheels/school_lab-1.0.0-py3-none-any.whl
python scripts/demo_lab4.py
```

Для разработки: pip install -e . -r requirements-dev.txt.
Полное воспроизведение: python scripts/reproduce.py; без повторных измерений:
python scripts/reproduce.py --skip-benchmark.

README содержит submit/analyze/report/decide/student-report/diagnostics/logs.
Backup и restore используют SQLite backup API и integrity_check; restore требует
новый путь и сохраняет решения, IDs и отчёты. Существующий файл не перезаписывается.
Теги: lab-4-stage-a, lab-4 и release-1.0; версия wheel — 1.0.0.

## 10. Ограничения и защита

Это учебный локальный прототип, не production-система. Один runner на SQLite,
доверенный оператор CLI, без сетевой авторизации и распределённой очереди.
Лимиты ограничивают ожидающую очередь и активные вызовы, но не размер истории на диске.
Код сдач не исполняется; plugin доверенный и не ограничен безопасной песочницей.
Синтетический корпус не доказывает точность на реальных студентах; score не является
решением о нарушении. Подробнее — docs/lab4/LIMITATIONS.md.

На защите за 10–15 минут можно показать demo, записи двух crash, восстановление,
историю решений, диагностику и таблицу измерений. Для локального изменения правила
шаблона сохранён scripts/demo_template.py и соответствующие тесты ЛР2.
Архитектурное решение: канонический отчёт отделён от подтверждения доставки.
Механизм Python: управляемый async worker с отменой и обязательным ожиданием процесса.
'''
    report = report.replace("PERFORMANCE_TABLE", table)
    report = report.replace("ENVIRONMENT", f"Python {environment['python']}; {environment['platform']}; SQLite {environment['sqlite']}.")
    report = report.replace("TEST_COUNT", count).replace("DEMO_JOBS", str(diagnostic["jobs_total"]))
    report = report.replace("DEMO_ATTEMPTS", str(diagnostic["attempts_total"]))
    (ROOT / "REPORT.md").write_text(report, encoding="utf-8")
    print("Updated REPORT.md from saved release checks")


if __name__ == "__main__":
    main()
