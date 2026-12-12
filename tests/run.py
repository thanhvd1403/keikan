"""Run the standalone suites in tests/.

Each ``test_*.py`` is a script, not a pytest module: it prints PASS lines and exits
0 on success, 1 on failure, or 77 when it cannot run here (missing cached checkout,
no network, no dashboard). They were ad-hoc dev scripts before this runner existed.

The runner gives every test its own database at ``var/t-<name>.db`` (deleted first),
so a test that calls ``db.connect()`` never touches ``var/keikan.db`` and one test
cannot change another's config or queue. Tests that need the demo rows name
themselves in NEEDS_SEED; the runner seeds a fresh DB for them first.

Usage:
    python tests/run.py              # everything
    python tests/run.py queue update # only tests whose name contains a word
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
SKIP_EXIT = 77

# Tests that read the demo targets/jobs rather than creating their own rows.
NEEDS_SEED = {
    "test_agent_tools",
    "test_budget_gate",
    "test_llm",
    "test_recon_stub",
    "test_triage_stub",
}


def test_files() -> list[pathlib.Path]:
    files = sorted(pathlib.Path(__file__).parent.glob("test_*.py"))
    words = [a.lower() for a in sys.argv[1:]]
    if words:
        files = [f for f in files if any(w in f.stem.lower() for w in words)]
    return files


def env_for(name: str) -> dict[str, str]:
    env = os.environ.copy()
    # A real key would make the budget tests non-deterministic; tests that need one
    # set a fake key themselves.
    for key in ("OPENCODE_API_KEY", "OPENCODE_GO_API_KEY", "KEIKAN_LLM_KEY"):
        env.pop(key, None)
    env["KEIKAN_DB"] = str(ROOT / "var" / f"t-{name}.db")
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(ROOT)
    return env


def run_module(module_args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", *module_args],
        cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


def clean(db: pathlib.Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        pathlib.Path(str(db) + suffix).unlink(missing_ok=True)


def main() -> int:
    files = test_files()
    if not files:
        print("no tests matched")
        return 2

    failures: list[str] = []
    skipped: list[str] = []
    started = time.monotonic()

    for path in files:
        name = path.stem
        env = env_for(name)
        db = pathlib.Path(env["KEIKAN_DB"])
        clean(db)

        init = run_module(["keikan", "init"], env)
        if init.returncode != 0:
            failures.append(name)
            print(f"FAIL {name}  (init)\n{init.stdout}{init.stderr}")
            continue
        if name in NEEDS_SEED:
            seed = run_module(["keikan", "seed-demo", "--reset"], env)
            if seed.returncode != 0:
                failures.append(name)
                print(f"FAIL {name}  (seed)\n{seed.stdout}{seed.stderr}")
                continue

        began = time.monotonic()
        proc = subprocess.run(
            [sys.executable, str(path)],
            cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8",
            errors="replace",
        )
        took = time.monotonic() - began
        clean(db)

        if proc.returncode == SKIP_EXIT:
            skipped.append(name)
            reason = next((line for line in proc.stdout.splitlines()
                           if line.startswith("SKIP")), "skipped")
            print(f"SKIP {name:26s} {reason}")
        elif proc.returncode == 0:
            print(f"PASS {name:26s} {took:5.1f}s")
        else:
            failures.append(name)
            tail = "\n".join((proc.stdout + proc.stderr).splitlines()[-25:])
            print(f"FAIL {name:26s} {took:5.1f}s  exit={proc.returncode}\n{tail}")

    took = time.monotonic() - started
    print(f"\n{len(files) - len(failures) - len(skipped)} passed, "
          f"{len(skipped)} skipped, {len(failures)} failed in {took:.1f}s")
    if failures:
        print("failed:", ", ".join(failures))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
