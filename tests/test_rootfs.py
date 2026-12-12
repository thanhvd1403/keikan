"""rootfs copy: files and links survive, devices/fifos and mount points do not.

The copy is the one operation that can fill the disk (a device node read as a stream),
so it gets a test of its own when it moves out of sandbox/__init__.py.
"""
import os
import pathlib
import sys
import tempfile

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import config as cfg, db, fsutil, sandbox  # noqa: E402
from keikan.sandbox import rootfs  # noqa: E402

ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


tmp = pathlib.Path(tempfile.mkdtemp(prefix="keikan-rootfs-"))
try:
    conn = db.connect(tmp / "state.db")
    db.migrate(conn)
    cfg.set_value(conn, "sandbox.min_free_mb", 0)

    base = tmp / "base"
    (base / "usr" / "bin").mkdir(parents=True)
    (base / "usr" / "bin" / "ok").write_text("hello\n", encoding="utf-8")
    (base / "etc").mkdir()
    for mount in ("dev", "proc", "sys", "run"):
        (base / mount).mkdir()
        (base / mount / "should-not-copy").write_text("x", encoding="utf-8")

    try:
        os.symlink("../usr/bin/ok", base / "etc" / "link")
        linked = True
    except (OSError, NotImplementedError):
        linked = False
        print("  note: symlinks need a privilege on this host; link check omitted")

    fifo = hasattr(os, "mkfifo")
    if fifo:
        os.mkfifo(base / "usr" / "pipe")

    dest = tmp / "dest"
    rootfs.copy_rootfs(conn, base, dest)

    check("regular file copied", (dest / "usr" / "bin" / "ok").read_text() == "hello\n")
    for mount in ("dev", "proc", "sys", "run"):
        check(f"{mount}/ was not copied",
              (dest / mount).is_dir() and not any((dest / mount).iterdir()))
    if linked:
        check("symlink stays a symlink", (dest / "etc" / "link").is_symlink())
    if fifo:
        check("fifo skipped instead of streamed", not (dest / "usr" / "pipe").exists())

    cfg.set_value(conn, "sandbox.min_free_mb", 10 ** 9)
    try:
        rootfs.copy_rootfs(conn, base, tmp / "too-small")
    except sandbox.SandboxError as exc:
        check("disk guard refuses the copy", "min_free_mb" in str(exc), str(exc))
    else:
        check("disk guard refuses the copy", False, "no SandboxError")

    conn.close()
finally:
    fsutil.rmtree(tmp)

print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
sys.exit(0 if ok else 1)
