# Лабораторная работа 4 — Надёжность и релиз

**Python Core, основной уровень. Python 3.12+. Релиз 1.0.0.**

Продолжение ЛР1–3: ограниченные повторы временных ошибок, восстановление по SQLite-журналу, диагностика, plugin API и отдельные решения преподавателя.

## Запуск

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --no-index --no-deps wheels/school_lab-1.0.0-py3-none-any.whl
python scripts/demo_lab4.py
```

Демонстрация проверяет два сбоя процесса, восстановление, историю решений и backup/restore. Результаты — в `results/lab4/`.

## Основные команды

```bash
python -m school_lab submit data/submissions.jsonl --db data/lab4/school.sqlite
python -m school_lab analyze --db data/lab4/school.sqlite \
  --assignments data/assignments.json --plugins data/lab4/plugins.json \
  --analyzer word-count --retry-config data/lab4/retry.json --key-prefix first-run

python -m school_lab status --db data/lab4/school.sqlite
python -m school_lab report JOB_ID --db data/lab4/school.sqlite
python -m school_lab decide JOB_ID --db data/lab4/school.sqlite \
  --teacher-id teacher-01 --outcome no_issue --rationale "Проверено" --feedback "Работа принята"
python -m school_lab student-report JOB_ID --db data/lab4/school.sqlite --student-id student-001

python -m school_lab diagnostics --db data/lab4/school.sqlite
python -m school_lab logs --db data/lab4/school.sqlite --output results/lab4/jobs.jsonl
python -m school_lab backup --db data/lab4/school.sqlite --output backup.sqlite
python -m school_lab restore --backup backup.sqlite --db restored.sqlite
```

`JOB_ID` заменяется идентификатором из вывода. Повторный запуск с тем же ключом возвращает прежний job. Для новой попытки завершённого задания укажите новый `--key-prefix`.
