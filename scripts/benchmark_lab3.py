import argparse
import json
import multiprocessing
import os
import platform
import random
import sqlite3
import statistics
import sys
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

from school_lab.comparison import jaccard
from school_lab.features import extract_features
from school_lab.hashing import stable_hash
from school_lab.models import Assignment
from school_lab.parsing import parse_submission

ROOT = Path(__file__).resolve().parents[1]
SEED = 20261201
TASKS = 20
CONCURRENCY = 3
DELAY = 0.04
ROUNDS = 250
CODE = """def solve(values):
    total = 0
    for number in values:
        if number >= 0:
            total += number * number
    return total
"""
RAW = {
    "schema_version": 1, "submission_id": "load", "student_id": "synthetic",
    "assignment_id": "cpu-load", "submitted_at": "2026-12-01T12:00:00+03:00",
    "text": "Синтетическая нагрузка, без оценки качества", "code": CODE, "template_id": None,
    "ai_declaration": {"used": True, "tool": "OpenAI Codex", "purpose": "Нагрузочный пример",
                       "verified_by_student": False},
}
ASSIGNMENT = Assignment("cpu-load", "", ("solve",))


def workload_io(index: int) -> float:
    time.sleep(DELAY)
    if index == 7:
        raise RuntimeError("controlled_load_error")
    return float(index)


def workload_cpu(index: int) -> float:
    result = 0.0
    for _ in range(ROUNDS):
        value = parse_submission(dict(RAW, submission_id=f"load-{index}"))
        variant = parse_submission(dict(RAW, submission_id=f"peer-{index}", student_id="peer",
                                        code=CODE.replace("values", "data").replace("number", "item")))
        left, right = extract_features(value, ASSIGNMENT), extract_features(variant, ASSIGNMENT)
        result += (jaccard(left.token.locations, right.token.locations) or 0.0)
        result += (jaccard(left.ast.locations, right.ast.locations) or 0.0)
    if index == 7:
        raise RuntimeError("controlled_load_error")
    return result


def execute(workload: str, mode: str, indices: list[int]) -> dict[str, object]:
    function = workload_io if workload == "delayed_io" else workload_cpu
    outcomes = []
    start = time.perf_counter()
    if mode == "sequential":
        for index in indices:
            try:
                outcomes.append({"index": index, "result": function(index), "error": None})
            except RuntimeError as exc:
                outcomes.append({"index": index, "result": None, "error": str(exc)})
    else:
        pool = (ThreadPoolExecutor(max_workers=CONCURRENCY) if mode == "threads" else
                ProcessPoolExecutor(max_workers=CONCURRENCY, mp_context=multiprocessing.get_context("spawn")))
        with pool:
            futures = [(index, pool.submit(function, index)) for index in indices]
            for index, future in futures:
                try:
                    outcomes.append({"index": index, "result": future.result(), "error": None})
                except RuntimeError as exc:
                    outcomes.append({"index": index, "result": None, "error": str(exc)})
    elapsed = time.perf_counter() - start
    errors = sum(row["error"] is not None for row in outcomes)
    return {"workload": workload, "mode": mode, "tasks": TASKS, "concurrency": 1 if mode == "sequential" else CONCURRENCY,
            "wall_seconds": elapsed, "throughput_tasks_per_second": TASKS / elapsed,
            "successful_tasks_per_second": (TASKS - errors) / elapsed, "errors": errors,
            "outcomes_hash": stable_hash(outcomes)}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "results/lab3")
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.repeats < 3:
        parser.error("Для отчёта используются минимум три повтора")
    indices = list(range(TASKS))
    random.Random(SEED).shuffle(indices)
    samples = []
    configurations = [("delayed_io", "sequential"), ("delayed_io", "threads"),
                      ("cpu_token_ast", "sequential"), ("cpu_token_ast", "threads"), ("cpu_token_ast", "processes")]
    for repeat in range(args.repeats):
        for workload, mode in (configurations if repeat % 2 == 0 else list(reversed(configurations))):
            row = dict(execute(workload, mode, indices), repeat=repeat + 1)
            samples.append(row)
            print(f"{workload}/{mode} repeat={repeat + 1}: {row['wall_seconds']:.4f}s, "
                  f"throughput={row['throughput_tasks_per_second']:.2f}, errors={row['errors']}", flush=True)
    medians = []
    for workload, mode in configurations:
        rows = [row for row in samples if row["workload"] == workload and row["mode"] == mode]
        medians.append({"workload": workload, "mode": mode, "errors": rows[0]["errors"],
                        **{key: statistics.median(row[key] for row in rows) for key in (
                            "wall_seconds", "throughput_tasks_per_second", "successful_tasks_per_second")}})
    for workload in ("delayed_io", "cpu_token_ast"):
        assert len({row["outcomes_hash"] for row in samples if row["workload"] == workload}) == 1
        assert all(row["errors"] == 1 for row in samples if row["workload"] == workload)
    result = {"environment": {"python": sys.version, "platform": platform.platform(), "cpu_count": os.cpu_count(),
                               "sqlite": sqlite3.sqlite_version},
              "seed": SEED, "tasks": TASKS, "concurrency_limit": CONCURRENCY, "repeats": args.repeats,
              "delay_seconds": DELAY, "cpu_rounds": ROUNDS, "task_order": indices,
              "policy": "collect-errors; один управляемый RuntimeError после нагрузки; без повторов",
              "timing_boundary": "perf_counter включает создание и закрытие executor; warm-up отдельно не вычитается",
              "workloads": {"delayed_io": "20 управляемых задержек источника по 0.04 с, без сети",
                            "cpu_token_ast": "20 задач по 250 циклов parse + token/AST features + Jaccard для пары"},
              "source_hashes": {name: stable_hash((ROOT / "src/school_lab" / name).read_text(encoding="utf-8"))
                                for name in ("features.py", "comparison.py", "job_runner.py")},
              "samples": samples, "medians": medians}
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "performance.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
