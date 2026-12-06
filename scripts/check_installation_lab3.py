import json
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    wheel = ROOT / "wheels/school_lab-0.3.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel) as archive:
        for source in (ROOT / "src/school_lab").glob("*.py"):
            if source.read_bytes() != archive.read(f"school_lab/{source.name}"):
                raise RuntimeError(f"Wheel не соответствует исходникам: {source.name}. Пересоберите пакет.")
    log = []
    with tempfile.TemporaryDirectory(prefix="school-lab3-install-") as temporary:
        path = Path(temporary)
        environment = path / "venv"
        subprocess.run([sys.executable, "-m", "venv", str(environment)], check=True)
        python = environment / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")

        def run(*args: str) -> dict:
            result = subprocess.run([str(python), *args], cwd=path, text=True, capture_output=True, check=True)
            log.append({"command": ["python", *args], "stdout": result.stdout, "stderr": result.stderr})
            try:
                return json.loads(result.stdout)
            except json.JSONDecodeError:
                return {}

        run("-m", "pip", "install", "--no-index", "--no-deps", str(wheel))
        run("-c", "import school_lab,sys; from pathlib import Path; from importlib.metadata import version; "
            "assert Path(school_lab.__file__).is_relative_to(sys.prefix); "
            "assert version('school-lab') == '0.3.0'; print('isolated 0.3.0 import OK')")
        run("-m", "school_lab", "--help")
        run("-m", "school_lab", "import", str(ROOT / "data/submissions.jsonl"))
        database = str(path / "persistent.sqlite")
        run("-m", "school_lab", "submit", str(ROOT / "data/lab2/submissions.jsonl"), "--db", database)
        result = run("-m", "school_lab", "analyze", "--db", database, "--assignments", str(ROOT / "data/lab2/assignments.json"),
                     "--analyzer", "ast", "--limit", "2", "--key-prefix", "offline", "--concurrency-limit", "2")
        assert result["executor"]["statuses"] == {"succeeded": 2}
        job_id = result["jobs"][0]["job_id"]
        assert run("-m", "school_lab", "status", job_id, "--db", database)["status"] == "succeeded"
        assert run("-m", "school_lab", "report", job_id, "--db", database)["analyzer_id"] == "ast"
    output = ROOT / "results/lab3/installation_check.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps({"success": True, "exact_wheel_sources": True, "checks": log},
                                 ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("PASS: exact wheel sources, isolated offline 0.3.0 install, sync worker, persisted report in new CLI")


if __name__ == "__main__":
    main()
