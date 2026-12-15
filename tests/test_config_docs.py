"""Config documentation: every default explained, every description real."""
import pathlib
import json
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import config as cfg, config_docs  # noqa: E402

ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


print("every default has a description")
missing = sorted(set(cfg.DEFAULTS) - set(config_docs.KEYS))
extra = sorted(set(config_docs.KEYS) - set(cfg.DEFAULTS))
check("no default is undocumented", not missing, ", ".join(missing))
check("no description names a key that does not exist", not extra, ", ".join(extra))
check("every description is a sentence", all(
    d.endswith(".") and len(d) <= 100 for d in config_docs.KEYS.values()),
    max(len(d) for d in config_docs.KEYS.values()))
check("no unused key is undocumented", config_docs.UNUSED <= set(cfg.DEFAULTS))

print("grouping")
rows = [{"key": k, "value": json.dumps(cfg.DEFAULTS[k]), "updated_by": "defaults",
         "updated_at": 0} for k in sorted(cfg.DEFAULTS)]
rows.append({"key": "custom.thing", "value": "1", "updated_by": "me", "updated_at": 0})
sections = config_docs.sections(rows)
ids = [s["id"] for s in sections]
check("groups follow GROUPS order", ids == [
    "queue", "worker", "updates", "recon", "scan", "triage", "review", "llm", "sandbox",
    "scoring", "notify", "other"], ids)
check("agent.* joins the sandbox group",
      any(i["key"] == "agent.max_steps" for i in sections[ids.index("sandbox")]["rows"]))
check("only agent/sandbox live there",
      all(i["key"].split(".")[0] in ("agent", "sandbox")
          for i in sections[ids.index("sandbox")]["rows"]))
check("unknown keys are kept", sections[-1]["rows"][0]["key"] == "custom.thing")
check("unknown key has no description", sections[-1]["rows"][0]["desc"] == "")
check("every group has a blurb", all(s["blurb"].endswith(".") for s in sections))
check("item counts add up", sum(len(s["rows"]) for s in sections) == len(rows))
check("unused flag is per key", [i["key"] for s in sections for i in s["rows"]
                                 if i["unused"]] == sorted(config_docs.UNUSED))
dupes = {d for d in config_docs.KEYS.values() if list(config_docs.KEYS.values()).count(d) > 1}
check("descriptions are not copy-pasted", not dupes, ", ".join(sorted(dupes)))

print("free-text keys")
check("every text key exists and defaults to a string",
      config_docs.TEXT_KEYS <= set(cfg.DEFAULTS)
      and all(isinstance(cfg.DEFAULTS[k], str) for k in config_docs.TEXT_KEYS))
check("hints belong to real keys", set(config_docs.HINTS) <= set(cfg.DEFAULTS))
by_key = {i["key"]: i for s in sections for i in s["rows"]}
check("recon.instructions is edited as text", by_key["recon.instructions"]["text"])
check("empty text decodes to empty", by_key["recon.instructions"]["text_value"] == "")
check("json keys are not text", not by_key["llm.model"]["text"])
filled = config_docs.sections([{"key": "recon.instructions",
                               "value": json.dumps("- prefer 10-100 star repos\n- no forks"),
                               "updated_by": "me", "updated_at": 0}])
item = filled[0]["rows"][0]
check("text value round-trips through the editor",
      item["text_value"] == "- prefer 10-100 star repos\n- no forks", item["text_value"])
check("the hint is attached", "recon.min_stars" in item["hint"])

print("non-default marker")
check("a default value is not marked", not by_key["queue.max_attempts"]["changed"])
check("a custom key is marked", sections[-1]["rows"][0]["changed"])
moved = config_docs.sections([{"key": "llm.limit_daily_usd", "value": "2.0",
                               "updated_by": "user", "updated_at": 0}])
check("a saved value is marked", moved[0]["rows"][0]["changed"])
same = config_docs.sections([{"key": "scoring.weights",
                              "value": json.dumps(cfg.DEFAULTS["scoring.weights"]),
                              "updated_by": "user", "updated_at": 0}])
check("reformatting alone is not a change", not same[0]["rows"][0]["changed"])

print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
sys.exit(0 if ok else 1)
