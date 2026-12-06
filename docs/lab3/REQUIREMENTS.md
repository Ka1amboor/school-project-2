# Соответствие ТЗ ЛР3

Python Core, основной уровень. Используется стандартная библиотека; Backend/AI
варианты и дополнительные углубления не заявляются.

| Требование | Реализация / проверка |
|---|---|
| Продолжить ЛР1–2 | Сохранены 86 тестов, строгий Submission, прежние CLI и анализаторы; token/AST подключены к executor |
| AnalysisJob и обязательные поля | `job_models.AnalysisJob`: UUID, submission/hash, analyzer/config, status, attempt_no, timestamps |
| Постановка отдельно от исполнения | `JobService.enqueue`, `analyze --enqueue-only`, `run` |
| Медленный/ошибочный/зависший адаптер | `test-delay`, `test-error`, `test-hang`; тестовый ControlledAdapter с Event |
| concurrency_limit | JobRunner удерживает слот до завершения и очистки; 20 заданий / лимит 3 |
| queue_limit и отказ | Атомарный подсчёт pending при постановке; queue_full без потери Submission |
| Тайм-аут каждого задания | asyncio.timeout, отдельное timed_out/timeout, остановка и reap процесса |
| Отмена pending/running | request_cancel, CLI cancel, тесты до старта и во время анализа |
| Не проглатывать CancelledError | `_execute` фиксирует cancelled и повторно выбрасывает; run также распространяет внешнюю отмену |
| Адаптация синхронного analyze | SubprocessAnalyzerAdapter → job_worker → реестр sync-анализаторов |
| Сравнить sequential/threads/processes | `benchmark_lab3.py`: одинаковые 20 задач, 3 повтора, error count, throughput и wall time |
| Ресурсы закрываются | Context managers пулов и БД, finally/await дочерних процессов; контроль пустого active_pids |
| Один сбой не теряет остальные результаты | collect-errors; тест одного failed и одного succeeded; все задания остаются в истории |
| Сохранить Submission/Job/Report | SQLiteJobRepository, схема и FK, immutable Submission, `report JOB_ID` |
| Атомарный succeeded + отчёт | Одна транзакция INSERT report + UPDATE job; дополнительный SQLite trigger |
| История после рестарта | Новый CLI видит прежний отчёт; незавершённые running → failed/interrupted под runner-lock |
| Идемпотентность | Уникальный idempotency_key; та же тройка hash/analyzer/config → тот же job; иначе conflict |
| Новая попытка после failed | Только новый ключ, новый job_id, attempt_no+1; failed по прежнему ключу не перезапускается |
| CLI submit/analyze/status/report | Сохранены команды в `cli.py`, отдельная реализация `jobs_cli.py`; дополнительно run/cancel |
| Rollback при ошибке сохранения | Реальный SQL trigger прерывает UPDATE после INSERT; количество отчётов не меняется |
| Контракт in-memory и SQLite | Одни параметризованные тесты принятия, конфликта, очереди, состояний, rollback |
| Детерминированные тесты | asyncio.Event, Queue и готовность worker; без случайных sleep; временные задержки только для тайм-аутов/нагрузки |
| Демонстрация защиты | `demo_lab3.py`: running cancel, новое открытие report, rollback, idempotency и restart |
| Тег, тесты, README, AI_USAGE, отчёт | Папка и ZIP с прежней Git-историей; теги lab-3-stage-a и lab-3 |

Основная демонстрация сохраняет 28 попыток и 21 отчёт в `results/lab3/demo.sqlite`,
объяснения и контрольные проверки — в `demo.json`. Масштабные данные не являются
реальными студенческими сдачами. Пользовательские базы игнорируются Git; в сдачу
явно добавлена только сгенерированная демонстрационная база.
