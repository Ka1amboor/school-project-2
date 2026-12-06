# Лабораторная работа 3 — Конкурентная обработка и состояние системы

**Траектория: Python Core. Уровень: основной. Python 3.12+.**

Продолжение ЛР1–2. Добавлены исполнитель с ограничением очереди и числа параллельных заданий, тайм-ауты, отмена и хранение истории в SQLite. Повторный запрос с тем же ключом возвращает прежнее задание. Используется стандартная библиотека Python.

## Запуск

Из корня проекта:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e . -r requirements-dev.txt
python scripts/reproduce.py
```

Быстрая проверка без измерений: `python scripts/reproduce.py --skip-benchmark`.
Результаты сохраняются в `results/lab3/`, подробности — в `REPORT.md`.

## Основные команды

```bash
# Сохранение сдач
python -m school_lab submit data/lab2/submissions.jsonl --db data/lab3/school.sqlite

# Анализ 20 сдач с лимитом 3
python -m school_lab analyze --db data/lab3/school.sqlite \
  --assignments data/lab2/assignments.json --analyzer token --limit 20 \
  --concurrency-limit 3 --queue-limit 20 --timeout 10 --key-prefix lab3

# История, отчёт и отмена задания
python -m school_lab status --db data/lab3/school.sqlite
python -m school_lab report JOB_ID --db data/lab3/school.sqlite
python -m school_lab cancel JOB_ID --db data/lab3/school.sqlite

# Демонстрация и измерения
python scripts/demo_lab3.py
python scripts/benchmark_lab3.py

# Проверки
python -m pytest -q
python -m ruff check .
python -m mypy src
```

Вместо `JOB_ID` укажите идентификатор из вывода команды анализа или истории.
