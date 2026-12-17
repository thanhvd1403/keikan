"""Budget-parked jobs resume at triage without re-fetching, re-scanning or re-copying
the sandbox rootfs; pre-scan parks still do the deterministic stages on the retry."""
import os
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import config as cfg, db, sandbox  # noqa: E402
from keikan.sandbox import lifecycle  # noqa: E402
from keikan.worker import job as jobmod, runner, scanners  # noqa: E402
from keikan.worker.fetch import Snapshot  # noqa: E402

os.environ["OPENCODE_API_KEY"] = "sk-test-not-used"

conn = db.connect()
cfg.set_value(conn, "sandbox.backend", "bwrap")
cfg.set_value(conn, "queue.max_attempts", "3")
cfg.set_value(conn, "llm.base_url", "https://opencode.ai/zen/go/v1")
for key in ("llm.limit_5h_usd", "llm.limit_daily_usd", "llm.limit_weekly_usd"):
    cfg.set_value(conn, key, 0)

fixture = pathlib.Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "fixture"
base_root = pathlib.Path(__file__).resolve().parents[1] / "var" / "tmp" / "resume-rootfs"
if base_root.exists():
    from keikan.fsutil import rmtree

    rmtree(base_root)
(base_root / "usr").mkdir(parents=True, exist_ok=True)
cfg.set_value(conn, "sandbox.rootfs", str(base_root))

ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


counts = {"fetch": 0, "scan": 0, "triage": 0, "copy": 0}
triage_mode = {"value": "park"}
first_job_id = [None]


def fake_backend(_conn):
    return "bwrap"


def fake_copy(_conn, _base, dest):
    counts["copy"] += 1
    (dest / "usr").mkdir(parents=True, exist_ok=True)
    (dest / "marker").write_text(str(counts["copy"]), encoding="utf-8")


lifecycle.backend = fake_backend  # type: ignore[assignment]
lifecycle.copy_rootfs = fake_copy  # type: ignore[assignment]


def fake_fetch(_conn, _target):
    counts["fetch"] += 1
    return Snapshot(sha=f"{counts['fetch']:040x}", branch="main",
                    committed_at=1795880000000, path=fixture, bytes=4096, cached=True)


def fake_scan(_conn, job_id, _repo):
    counts["scan"] += 1
    cand = scanners.Candidate(
        tool="ast-grep", rule_id="test-resume", path="app/danger.py", line=1,
        severity="medium", snippet="eval(x)", message="test candidate",
    )
    scanners.store(_conn, job_id, [cand])
    return [cand]


def fake_triage(conn_, job, target, repo, *, keep_env=False):
    counts["triage"] += 1
    env = sandbox.create_env(conn_, job["id"], repo)
    if triage_mode["value"] == "park":
        assert counts["copy"] == 1, counts
        (env.work / "sentinel.txt").write_text("kept", encoding="utf-8")
        return {"error": "5-hour spend limit reached ($0.01 of $0.01)",
                "stopped": "budget", "candidates": 1}
    if job["id"] == first_job_id[0] and triage_mode["value"] == "done":
        # The resumed session sees the untouched work dir and copied rootfs.
        check("resumed triage keeps work scratch",
              (env.work / "sentinel.txt").exists(), env.work)
        check("resumed triage reuses the copied rootfs",
              env.rootfs is not None and (env.rootfs / "marker").read_text() == "1",
              env.rootfs)
    conn_.execute("UPDATE findings SET triage_state = 'false' WHERE job_id = ?",
                  (job["id"],))
    return {"stopped": "done", "summary": "resumed and verified", "candidates": 1}


jobmod.fetch.fetch = fake_fetch  # type: ignore[assignment]
jobmod.scanners.run = fake_scan  # type: ignore[assignment]
jobmod.triage.triage = fake_triage  # type: ignore[assignment]

wid = runner.worker_id()
runner.register(conn, wid)


def make_job(slug, commit=""):
    with db.tx(conn):
        tid = conn.execute(
            "INSERT INTO targets (host, owner, repo, url, state, lane, position, language) "
            "VALUES ('github.com', 'resume-test', ?, ?, 'active', 'agent', 0, 'python') "
            "RETURNING id",
            (slug, f"https://github.com/resume-test/{slug}"),
        ).fetchone()["id"]
        jid = conn.execute(
            "INSERT INTO jobs (target_id, commit_sha, state, lease_owner, lease_expires_at, "
            "                  token_budget) "
            "VALUES (?, ?, 'claimed', ?, unixepoch()*1000 + 600000, 0) RETURNING id",
            (tid, commit, wid),
        ).fetchone()["id"]
    return tid, jid


print("T1 park during triage keeps sandbox and resumes without fetch/scan/copy")
_tid, job_id = make_job("parked")
first_job_id[0] = job_id
result = runner.run_job(conn, wid, job_id)
row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
job_dir = sandbox.job_dir(conn, job_id)
check("first run parked", result.get("state") == "parked", result)
check("job returned to queued", row["state"] == "queued", row["state"])
check("triage stage recorded for resume", row["resume_stage"] == "triaging",
      row["resume_stage"])
check("work_env kept", row["work_env"] == str(job_dir), row["work_env"])
check("job dir kept with sandbox", job_dir.is_dir() and (job_dir / "work" / "sentinel.txt").exists())
check("one fetch/scan/triage/copy before park",
      counts == {"fetch": 1, "scan": 1, "triage": 1, "copy": 1}, counts)

with db.tx(conn):
    conn.execute(
        "UPDATE jobs SET state = 'claimed', lease_owner = ?, paused_at = NULL, "
        "  lease_expires_at = unixepoch()*1000 + 600000 WHERE id = ?", (wid, job_id))
triage_mode["value"] = "done"
result2 = runner.run_job(conn, wid, job_id)
row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
check("resumed run finishes done", result2.get("state") == "done", result2)
check("no second fetch or scan", counts["fetch"] == 1 and counts["scan"] == 1, counts)
check("no second rootfs copy", counts["copy"] == 1, counts)
check("triage ran twice total", counts["triage"] == 2, counts)
check("resume_stage cleared on done", row["resume_stage"] is None, row["resume_stage"])
check("work_env cleared on done", row["work_env"] is None, row["work_env"])
check("job dir removed on done", not job_dir.exists())
check("finding verified", conn.execute(
    "SELECT triage_state FROM findings WHERE job_id = ?", (job_id,)).fetchone()[0] == "false")

print("T2 a budget park before scanning does not pin the triage checkpoint")
_tid2, job_id2 = make_job("pregate")
cfg.set_value(conn, "llm.limit_5h_usd", 0.10)
conn.execute(
    "INSERT INTO llm_calls (job_id, purpose, model, tokens_in, tokens_out, cost_usd, created_at) "
    "VALUES (NULL, 'triage', 'm', 1, 1, 0.20, unixepoch()*1000)")
conn.commit()
before = dict(counts)
result = runner.run_job(conn, wid, job_id2)
row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id2,)).fetchone()
check("blocked at entry without work", result.get("state") == "parked" and counts == before, counts)
check("no resume stage recorded", row["resume_stage"] is None, row["resume_stage"])
check("no work_env created", row["work_env"] is None, row["work_env"])

conn.execute("DELETE FROM llm_calls")
cfg.set_value(conn, "llm.limit_5h_usd", 0)
conn.commit()
with db.tx(conn):
    conn.execute(
        "UPDATE jobs SET state = 'claimed', lease_owner = ?, paused_at = NULL, "
        "  lease_expires_at = unixepoch()*1000 + 600000 WHERE id = ?", (wid, job_id2))
result = runner.run_job(conn, wid, job_id2)
check("after the window clears it fetches/scans/triages",
      result.get("state") == "done"
      and counts["fetch"] == before["fetch"] + 1
      and counts["scan"] == before["scan"] + 1
      and counts["triage"] == before["triage"] + 1, counts)

print("T3 missing checkout falls back to a fresh fetch and scan")
_tid3, job_id3 = make_job("lostcache", commit="old-commit")
with db.tx(conn):
    conn.execute(
        "UPDATE jobs SET resume_stage = 'triaging', repo_dir = ? WHERE id = ?",
        (str(base_root / "missing-checkout"), job_id3))
stale_env = sandbox.create_env(conn, job_id3, base_root / "missing-checkout")
stale_marker = (stale_env.rootfs / "marker").read_text()
before = dict(counts)


def fake_triage_fallback(conn_, job, target, repo, *, keep_env=False):
    counts["triage"] += 1
    env = sandbox.create_env(conn_, job["id"], repo)
    check("fallback created a fresh rootfs copy",
          env.rootfs is not None
          and (env.rootfs / "marker").read_text() != stale_marker,
          env.rootfs)
    conn_.execute("UPDATE findings SET triage_state = 'false' WHERE job_id = ?",
                  (job["id"],))
    return {"stopped": "done", "summary": "rescanned after cache loss"}


jobmod.triage.triage = fake_triage_fallback  # type: ignore[assignment]
result = runner.run_job(conn, wid, job_id3)
row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id3,)).fetchone()
check("fallback job done", result.get("state") == "done", result)
check("fallback re-fetched, re-scanned and triaged",
      counts["fetch"] == before["fetch"] + 1
      and counts["scan"] == before["scan"] + 1
      and counts["triage"] == before["triage"] + 1
      and counts["copy"] == before["copy"] + 1, counts)
check("missing resume state cleared or replaced by completion",
      row["resume_stage"] is None and row["state"] == "done", dict(row))

print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
conn.close()
sys.exit(0 if ok else 1)
