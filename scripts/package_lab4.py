import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "output" / "school-project-lab-4"


def copy_project() -> None:
    skip = {"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".DS_Store"}
    for folder in ("src", "tests", "scripts", "examples", "docs", "data", "results", "wheels"):
        for source in sorted((ROOT / folder).rglob("*")):
            if (not source.is_file() or any(part in skip or part.endswith(".egg-info") for part in source.parts)
                    or source.name.endswith((".sqlite-wal", ".sqlite-shm", ".sqlite.lock"))):
                continue
            if source.suffix in {".sqlite", ".db"} and source not in {ROOT / "results/lab3/demo.sqlite", ROOT / "results/lab4/demo.sqlite"}:
                continue
            target = DEST / source.relative_to(ROOT)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
    for name in ("README.md", "REPORT.md", "AI_USAGE.md", ".gitignore", "pyproject.toml", "requirements-dev.txt"):
        shutil.copy2(ROOT / name, DEST / name)


def git(*args: str) -> str:
    result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
                            cwd=DEST, text=True, capture_output=True, check=True)
    return result.stdout + result.stderr


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage-a", action="store_true")
    args = parser.parse_args()
    if args.stage_a:
        if DEST.exists():
            raise SystemExit(f"Папка уже существует: {DEST}")
        DEST.mkdir(parents=True)
        previous = ROOT / "output" / "school-project-lab-3" / ".git"
        if previous.is_dir():
            shutil.copytree(previous, DEST / ".git")
        else:
            git("init", "--initial-branch=main")
        copy_project()
        git("config", "user.name", "Lab snapshot")
        git("config", "user.email", "lab@example.invalid")
        git("add", "-A")
        git("commit", "-m", "Retry journal, recovery and plugin contracts stage-a")
        git("tag", "-a", "lab-4-stage-a", "-m", "Laboratory 4 stage A: reliability and passing contract tests")
        print(git("log", "-1", "--oneline", "--decorate"))
        return
    if not (DEST / ".git").is_dir():
        raise SystemExit("Сначала выполните --stage-a")
    copy_project()
    checks = []
    for args_ in (("pytest", "-q"), ("ruff", "check", "."), ("mypy", "src")):
        result = subprocess.run([sys.executable, "-m", *args_], cwd=DEST, capture_output=True, text=True, check=True)
        checks.append({"command": "python -m " + " ".join(args_), "stdout": result.stdout, "stderr": result.stderr})
        print(result.stdout.strip(), flush=True)
    (DEST / "results/lab4/verification.json").write_text(json.dumps(checks, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    entries = []
    for path in sorted(DEST.rglob("*")):
        relative = path.relative_to(DEST)
        if (not path.is_file() or relative.name == "MANIFEST.sha256"
                or any(part.startswith(".") or part == "__pycache__" for part in relative.parts)):
            continue
        entries.append(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {relative.as_posix()}")
    (DEST / "MANIFEST.sha256").write_text("\n".join(entries) + "\n", encoding="utf-8")
    git("add", "-A")
    demo_database = DEST / "results/lab4/demo.sqlite"
    if demo_database.exists():
        git("add", "-f", "results/lab4/demo.sqlite")
    git("commit", "-m", "Reliable pipeline, teacher review and release 1.0 lab-4")
    git("tag", "-a", "lab-4", "-m", "Laboratory 4: Python Core, main level")
    git("tag", "-a", "release-1.0", "-m", "school-lab 1.0.0")
    if git("status", "--porcelain").strip():
        raise RuntimeError("Поставка содержит незакоммиченные изменения")
    archive = DEST.with_suffix(".zip")
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
        for path in sorted(DEST.rglob("*")):
            relative = path.relative_to(DEST)
            if not path.is_file() or any(part in {"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"} for part in relative.parts):
                continue
            bundle.write(path, Path(DEST.name) / relative)
    with zipfile.ZipFile(archive) as bundle:
        assert bundle.testzip() is None
    print(git("log", "--oneline", "--decorate", "-4"))
    print(f"READY: {DEST}\nZIP: {archive}")


if __name__ == "__main__":
    main()
