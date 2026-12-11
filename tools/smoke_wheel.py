import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def smoke() -> None:
    wheels = list(Path("dist").glob("*.whl"))
    if len(wheels) != 1:
        raise SystemExit("Expected exactly one wheel in dist/")
    wheel = wheels[0].resolve()
    Path("artifacts").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="wheel-smoke-", dir="artifacts") as temporary:
        root = Path(temporary).resolve()
        environment = root / "environment"
        subprocess.run(["uv", "venv", "--python", sys.executable, str(environment)], check=True)
        binaries = environment / ("Scripts" if os.name == "nt" else "bin")
        python = binaries / ("python.exe" if os.name == "nt" else "python")
        cli = binaries / ("actionbench.exe" if os.name == "nt" else "actionbench")
        subprocess.run(
            ["uv", "pip", "install", "--offline", "--no-deps", "--python", str(python), str(wheel)],
            check=True,
        )
        subprocess.run([str(cli), "validate"], cwd=root, check=True)
        subprocess.run([str(cli), "run", "--output", "scripted"], cwd=root, check=True)
        subprocess.run(
            [str(cli), "run", "--agent", "reference", "--output", "reference"], cwd=root, check=True
        )
        subprocess.run(
            [
                str(cli),
                "run",
                "--agent",
                "responses-replay",
                "--isolate-cases",
                "--output",
                "replay",
            ],
            cwd=root,
            check=True,
        )
        subprocess.run([str(cli), "inspect", "scripted"], cwd=root, check=True)
        subprocess.run([str(cli), "compare", "scripted", "reference"], cwd=root, check=True)
        for name, expected in (("scripted", 14), ("reference", 14), ("replay", 1)):
            report = json.loads((root / name / "results.json").read_text())
            if report["summary"]["tasks_completed"] != expected:
                raise SystemExit(f"Installed wheel did not complete all tasks: {name}")
        subprocess.run(
            [str(python), "-m", "unittest", "discover", "-s", str(Path("tests").resolve()), "-q"],
            cwd=root,
            check=True,
        )
    print("Installed wheel passed deterministic agents, offline replay, and behavioral tests.")


if __name__ == "__main__":
    smoke()
