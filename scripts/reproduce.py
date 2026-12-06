

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECKS: list[dict[str, object]] = []


def run(*args: str) -> None:
    print("+", sys.executable, *args, flush=True)
    result = subprocess.run([sys.executable, *args], cwd=ROOT, check=False, capture_output=True, text=True)
    print(result.stdout, end="", flush=True)
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr, flush=True)
    CHECKS.append({"command": ["python", *args], "stdout": result.stdout, "stderr": result.stderr,
                   "exit_code": result.returncode})
    result.check_returncode()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-benchmark", action="store_true", help="Быстрая проверка без нагрузочных замеров")
    parser.add_argument("--lab2", action="store_true", help="Воспроизвести предыдущий эксперимент ЛР2")
    parser.add_argument("--lab3", action="store_true", help="Воспроизвести сценарии ЛР3")
    args = parser.parse_args()
    if args.lab2:
        run("scripts/generate_corpus.py")
    run("-m", "pytest", "-q")
    run("-m", "ruff", "check", ".")
    run("-m", "mypy", "src")
    if not args.lab2 and not args.lab3:
        run("scripts/demo_lab4.py")
        if not args.skip_benchmark:
            run("scripts/benchmark_lab4.py")
        run("scripts/check_installation_lab4.py")
        run("-m", "school_lab", "evaluate", "data/lab2/submissions.jsonl",
            "--assignments", "data/lab2/assignments.json", "--config", "data/lab2/config.json",
            "--provenance", "data/lab2/provenance.jsonl", "--pairs", "data/lab2/pairs.jsonl",
            "--output", "results/lab4/lab2_regression")
        output = ROOT / "results/lab4/verification.json"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(CHECKS, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        run("scripts/write_report_lab4.py")
        return
    if not args.lab2:
        run("scripts/demo_lab3.py")
        if not args.skip_benchmark:
            run("scripts/benchmark_lab3.py")
        output = ROOT / "results/lab3/verification.json"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(CHECKS, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return
    run("-m", "school_lab", "evaluate", "data/lab2/submissions.jsonl",
        "--assignments", "data/lab2/assignments.json", "--config", "data/lab2/config.json",
        "--provenance", "data/lab2/provenance.jsonl", "--pairs", "data/lab2/pairs.jsonl",
        "--output", "results/lab2")
    run("-m", "school_lab", "analyze", "data/lab2/submissions.jsonl",
        "--assignments", "data/lab2/assignments.json", "--config", "data/lab2/config.json",
        "--output", "results/lab2/analysis")
    run("scripts/demo_template.py")
    if not args.skip_benchmark:
        run("scripts/benchmark_lab2.py")
    run("scripts/check_installation.py")


if __name__ == "__main__":
    main()
