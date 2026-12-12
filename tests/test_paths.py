"""State-relative paths: the VM keeps job dirs and the repo cache beside state.db."""
import pathlib
import sys
import tempfile

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import config as cfg, db, sandbox  # noqa: E402
from keikan.sandbox.rootfs import copy_rootfs  # noqa: E402

ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


tmp = pathlib.Path(tempfile.mkdtemp(prefix="keikan-paths-")).resolve()
conn = db.connect(tmp / "state.db")
db.migrate(conn)
cfg.seed_defaults(conn)

print("T1 relative defaults follow the database")
check("worker.job_dir", cfg.path(conn, "worker.job_dir") == tmp / "var" / "jobs",
      cfg.path(conn, "worker.job_dir"))
check("scan.cache_dir", cfg.path(conn, "scan.cache_dir") == tmp / "var" / "cache" / "repos",
      cfg.path(conn, "scan.cache_dir"))

print("T2 the sandbox uses the same anchor")
check("job_dir under state dir", sandbox.job_dir(conn, 7) == (tmp / "var" / "jobs" / "7"),
      sandbox.job_dir(conn, 7))

print("T3 an absolute override is left alone")
cfg.set_value(conn, "worker.job_dir", str(tmp / "elsewhere"))
check("absolute wins", cfg.path(conn, "worker.job_dir") == tmp / "elsewhere",
      cfg.path(conn, "worker.job_dir"))
check("job_dir follows the override",
      sandbox.job_dir(conn, 8) == (tmp / "elsewhere" / "8"), sandbox.job_dir(conn, 8))

print("T4 a full disk refuses the copy before writing anything")
cfg.set_value(conn, "sandbox.min_free_mb", 10 ** 9)
base = tmp / "base"
(base / "bin").mkdir(parents=True)
dest = tmp / "copy"
try:
    copy_rootfs(conn, base, dest)
    check("SandboxError raised", False, "no exception")
except sandbox.SandboxError as exc:
    check("SandboxError raised", True, str(exc))
check("no partial tree left behind", not dest.exists())

conn.close()
print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
sys.exit(0 if ok else 1)
