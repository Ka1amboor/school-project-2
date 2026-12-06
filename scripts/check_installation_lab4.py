import json
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    wheel = ROOT / "wheels/school_lab-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel) as archive:
        for source in (ROOT / "src/school_lab").glob("*.py"):
            assert source.read_bytes() == archive.read(f"school_lab/{source.name}"), source.name
    checks = []
    with tempfile.TemporaryDirectory(prefix="school-release-1-") as temporary:
        directory = Path(temporary)
        environment = directory / "venv"
        subprocess.run([sys.executable, "-m", "venv", str(environment)], check=True)
        python = environment / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")

        def run(*args, env=None):
            result = subprocess.run([str(python), *map(str, args)], cwd=directory, text=True,
                                    capture_output=True, check=True, env=env)
            checks.append({"command": ["python", *map(str, args)], "stdout": result.stdout, "stderr": result.stderr})
            try:
                return json.loads(result.stdout)
            except json.JSONDecodeError:
                return None

        run("-m", "pip", "install", "--no-index", "--no-deps", wheel)
        run("-c", "import school_lab,sys; from pathlib import Path; from importlib.metadata import version; "
            "assert Path(school_lab.__file__).is_relative_to(sys.prefix); "
            "assert version('school-lab') == '1.0.0'; print('isolated 1.0.0 import OK')")
        run("-m", "school_lab", "--help")
        database = directory / "school.sqlite"
        run("-m", "school_lab", "submit", ROOT / "data/submissions.jsonl", "--db", database)
        result = run("-m", "school_lab", "analyze", "--db", database,
                     "--assignments", ROOT / "data/assignments.json", "--plugins", ROOT / "data/lab4/plugins.json",
                     "--analyzer", "flaky-plugin", "--submission-id", "sub-001", "--key-prefix", "offline",
                     "--retry-config", ROOT / "data/lab4/retry.json")
        assert result["executor"]["retries"] == 2 and result["jobs"][0]["status"] == "succeeded"
        job_id = result["jobs"][0]["job_id"]
        run("-m", "school_lab", "decide", job_id, "--db", database, "--teacher-id", "teacher-01",
            "--outcome", "no_issue", "--rationale", "Проверено", "--feedback", "Работа принята")
        view = run("-m", "school_lab", "student-report", job_id, "--db", database, "--student-id", "student-001")
        assert view["feedback"][0]["outcome"] == "no_issue"
        plugin_environment = dict(os.environ, PYTHONPATH=str(ROOT / "examples"))
        external = run("-m", "school_lab", "analyze", "--db", database,
                       "--assignments", ROOT / "data/assignments.json", "--plugins", ROOT / "examples/plugins.json",
                       "--analyzer", "line-count", "--limit", "1", "--key-prefix", "external", env=plugin_environment)
        assert external["jobs"][0]["status"] == "succeeded"
        run("-m", "school_lab", "backup", "--db", database, "--output", directory / "backup.sqlite")
        run("-m", "school_lab", "restore", "--backup", directory / "backup.sqlite", "--db", directory / "restored.sqlite")
        assert run("-m", "school_lab", "student-report", job_id, "--db", directory / "restored.sqlite",
                   "--student-id", "student-001") == view
    output = ROOT / "results/lab4/installation_check.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps({"success": True, "network": False, "outside_source": True,
                                  "human_check": False, "checks": checks}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("PASS: release 1.0.0, clean offline venv, retries, teacher decision, external plugin and restore")


if __name__ == "__main__":
    main()
