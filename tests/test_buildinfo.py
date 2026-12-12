"""buildinfo: git checkout, env override, and the no-git fallback."""
import os
import pathlib
import subprocess
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import buildinfo, fsutil  # noqa: E402

ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


root = pathlib.Path(__file__).resolve().parents[1] / "var" / "tmp" / "gitprobe"
fsutil.rmtree(root)
root.mkdir(parents=True)


def git(*args, env=None):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                          env=env).stdout.strip()


git("init", "-q", "-b", "main")
git("config", "user.email", "test@example.com")
git("config", "user.name", "test")
git("remote", "add", "origin", "git@github.com:acme/keikan.git")
(root / "a.txt").write_text("x\n")
date = "2026-11-29T12:00:00+00:00"
env = {**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
git("add", "a.txt")
git("commit", "-q", "-m", "probe", env=env)
sha = git("rev-parse", "HEAD")

build = buildinfo.detect(root)
print(f"  {build}")
check("date is the commit date", build.date == "2026-11-29", build.date)
check("sha is the full commit", build.sha == sha, build.sha)
check("short is 7 chars", len(build.short) == 7 and sha.startswith(build.short), build.short)
check("label shape", build.label == f"2026-11-29 ({sha[:7]})", build.label)
check("branch detected", build.ref == "main", build.ref)
check("ssh remote normalised", build.remote == "https://github.com/acme/keikan", build.remote)
check("commit url", build.commit_url == f"https://github.com/acme/keikan/commit/{sha}")

# a second commit moves the label
(root / "b.txt").write_text("y\n")
git("add", "b.txt")
git("commit", "-q", "-m", "second", env={**os.environ, "GIT_AUTHOR_DATE": "2026-12-01T00:00:00+00:00",
                                           "GIT_COMMITTER_DATE": "2026-12-01T00:00:00+00:00"})
check("label follows HEAD", buildinfo.detect(root).label.startswith("2026-12-01 ("),
      buildinfo.detect(root).label)

# env override wins (rsync deploys, tarballs)
os.environ["KEIKAN_BUILD_SHA"] = "deadbeef" * 5
os.environ["KEIKAN_BUILD_DATE"] = "2026-11-30"
os.environ["KEIKAN_BUILD_REF"] = "release"
over = buildinfo.detect(root)
check("env override", over.label == "2026-11-30 (deadbee)" and over.source == "env", over.label)
for key in ("KEIKAN_BUILD_SHA", "KEIKAN_BUILD_DATE", "KEIKAN_BUILD_REF"):
    del os.environ[key]

# no repository at all
plain = root / "plain"
plain.mkdir(exist_ok=True)
plain_build = buildinfo.detect(plain)
check("no git falls back to the version", plain_build.source == "version"
      and plain_build.label == buildinfo.__version__, plain_build.label)
check("no-git title explains itself", "not a git checkout" in plain_build.title,
      plain_build.title)

print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
sys.exit(0 if ok else 1)
