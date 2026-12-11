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
        for name in ("scripted", "reference"):
            report = json.loads((root / name / "results.json").read_text())
            if report["summary"]["tasks_completed"] != 14:
                raise SystemExit(f"Installed wheel did not complete all tasks: {name}")
        subprocess.run(
            [str(python), "-m", "unittest", "discover", "-s", str(Path("tests").resolve()), "-q"],
            cwd=root,
            check=True,
        )
    print("Installed wheel passed both agents and the behavioral suite outside the checkout.")


if __name__ == "__main__":
    smoke()
