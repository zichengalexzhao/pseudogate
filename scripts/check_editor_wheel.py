"""Build and test clean editor API wheels: python scripts/check_editor_wheel.py BASE OUTPUT."""

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def commit(ref):
    return run("git", "rev-parse", "--verify", f"{ref}^{{commit}}", cwd=ROOT, text=True, stdout=subprocess.PIPE).stdout.strip()


def build(head, output, scratch):
    checkout = scratch / head
    checkout.mkdir()
    with tempfile.TemporaryFile() as archive:
        run("git", "archive", head, cwd=ROOT, stdout=archive)
        archive.seek(0)
        run("tar", "-xf", "-", "-C", checkout, stdin=archive)
    run("uv", "build", "--wheel", "--out-dir", output, checkout, cwd=checkout)
    wheels = list(output.glob("*.whl"))
    if len(wheels) != 1:
        raise SystemExit("Expected exactly one wheel per commit.")
    return wheels[0]


def digest(wheel):
    with wheel.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def verify(wheel, expected):
    if digest(wheel) != expected:
        raise ValueError("Wheel SHA-256 does not match its pin.")


def install(wheel, expected, venv, requirements):
    verify(wheel, expected)
    run("uv", "venv", "--python", sys.executable, venv)
    python = venv / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    run("uv", "pip", "install", "--python", python, "--no-deps", "-r", requirements, wheel, cwd=venv)
    return python


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", help="Untouched commit without the editor API, as a negative control")
    parser.add_argument("output", type=Path, help="New directory for the two wheels and their provenance")
    args = parser.parse_args()
    status = run("git", "status", "--porcelain", cwd=ROOT, stdout=subprocess.PIPE).stdout
    if status:
        raise SystemExit("Commit the change before testing its wheel.")
    output = args.output.resolve()
    output.mkdir()
    head, base = commit("HEAD"), commit(args.base)
    with tempfile.TemporaryDirectory(dir=output) as directory:
        scratch = Path(directory)
        candidate = build(head, output / "candidate", scratch)
        previous = build(base, output / "base", scratch)
        manifest = {
            label: {"commit": version, "file": str(wheel.relative_to(output)), "sha256": digest(wheel)}
            for label, version, wheel in (("candidate", head, candidate), ("base", base, previous))
        }
        pins = output / "wheels.json"
        pins.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        print(pins.read_text(), flush=True)
        pins = json.loads(pins.read_text())
        candidate_pin, base_pin = pins["candidate"]["sha256"], pins["base"]["sha256"]
        requirements = scratch / "runtime.txt"
        with requirements.open("w") as file:
            run("uv", "export", "--locked", "--no-dev", "--no-emit-project", cwd=scratch / head, stdout=file)
        rejected_env = scratch / "rejected-venv"
        try:
            wrong_pin = ("0" if candidate_pin[0] != "0" else "1") + candidate_pin[1:]
            install(candidate, wrong_pin, rejected_env, requirements)
        except ValueError:
            if rejected_env.exists():
                raise SystemExit("An environment was created before the digest was checked.")
            print("Installer rejected an incorrect digest before creating an environment.", flush=True)
        else:
            raise SystemExit("Incorrect digest accepted.")
        candidate_python = install(candidate, candidate_pin, scratch / "candidate-venv", requirements)
        base_python = install(previous, base_pin, scratch / "base-venv", requirements)
        identify = "from importlib.metadata import version; print('Installed pseudogate ' + version('pseudogate'))"
        run(base_python, "-I", "-c", identify, cwd=scratch)
        run(
            base_python, "-I", "-c",
            "from importlib.util import find_spec; "
            "assert not find_spec('pseudogate.editor') and not find_spec('pseudogate.editor_person'); "
            "print('Base wheel rejected: both v1 interfaces are absent.')",
            cwd=scratch,
        )
        run(candidate_python, "-I", "-c", identify, cwd=scratch)
        constraints = scratch / "dev-constraints.txt"
        with constraints.open("w") as file:
            run("uv", "export", "--locked", "--only-group", "dev", "--no-hashes", cwd=scratch / head, stdout=file)
        # uv splits --constraint values at spaces even when given one argument.
        run("uv", "pip", "install", "--python", candidate_python, "--constraint", constraints.name, "pytest", "numpy", cwd=scratch)
        tests = scratch / "contract"
        tests.mkdir()
        (tests / "fixtures").mkdir()
        shutil.copy(scratch / head / "tests/test_editor_contract.py", tests)
        shutil.copy(scratch / head / "tests/memory_keyring.py", tests)
        shutil.copy(scratch / head / "tests/fixtures/editor-v1.json", tests / "fixtures")
        run(candidate_python, "-I", "-m", "pytest", "-qs", tests, cwd=scratch)


if __name__ == "__main__":
    main()
