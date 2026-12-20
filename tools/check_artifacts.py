import tarfile
import zipfile
from pathlib import Path, PurePosixPath


def check() -> None:
    wheels = list(Path("dist").glob("*.whl"))
    archives = list(Path("dist").glob("*.tar.gz"))
    if len(wheels) != 1 or len(archives) != 1:
        raise SystemExit("Expected exactly one wheel and one source distribution in dist/")
    with zipfile.ZipFile(wheels[0]) as wheel:
        wheel_names = wheel.namelist()
    with tarfile.open(archives[0]) as archive:
        source_names = archive.getnames()
    for name in [*wheel_names, *source_names]:
        path = PurePosixPath(name)
        if (
            "operations" in path.parts
            or path.name == "AGENTS.md"
            or "artifacts" in path.parts
            or path.name.startswith(".env")
        ):
            raise SystemExit(f"Private or generated content in distribution: {name}")
    for fixture in ("calibration.json", "responses-refund.json"):
        if f"actionbench/fixtures/{fixture}" not in wheel_names:
            raise SystemExit(f"Fixture missing from wheel: {fixture}")
        if not any(name.endswith(f"/src/actionbench/fixtures/{fixture}") for name in source_names):
            raise SystemExit(f"Fixture missing from source distribution: {fixture}")
    print("Wheel and source distribution include fixtures and exclude private workspace content.")


if __name__ == "__main__":
    check()
