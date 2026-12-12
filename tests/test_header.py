"""Header: build stamp and the global switch's state/label pairing."""
import os
import re
import sys
import urllib.request

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
BASE = os.environ.get("KEIKAN_WEB_URL", "http://127.0.0.1:8765")
if not os.environ.get("KEIKAN_WEB_URL"):
    print("SKIP: set KEIKAN_WEB_URL to a running dashboard to exercise this")
    raise SystemExit(77)
ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


def page():
    return urllib.request.urlopen(BASE + "/").read().decode()


def brand(html):
    m = re.search(r'<span class="ver"[^>]*>(.*?)</span>', html, re.S)
    return m.group(1).strip() if m else None


def switch(html):
    m = re.search(r'<button type="(?:submit|button)" class="(is-\w+)"([^>]*)>(.*?)</button>',
                  html, re.S)
    if not m:
        return None
    body = m.group(3)
    icon = "play" if "M7 4.6v14.8L20 12z" in body else "pause" if "<rect" in body else "?"
    label = re.sub(r"<[^>]+>", "", body).strip()
    return {"cls": m.group(1), "icon": icon, "label": label,
            "disabled": " disabled" in m.group(2)}


print("T1 switch state")
html = page()
state = switch(html)
print("  brand:", brand(html), "| switch:", state)
check("build stamp rendered", brand(html) is not None and brand(html) != "", brand(html))

if state["cls"] == "is-locked":
    # This box has no usable LLM: the pipeline is stopped on purpose, and the switch
    # must say so instead of offering a pause that would do nothing.
    check("locked label with a pause icon",
          state["label"] == "llm stopped" and state["icon"] == "pause", state)
    check("locked switch is not clickable", state["disabled"], state)
    check("dashboard explains why", "pipeline stopped" in html)
    print("T2 paused/running states need a usable LLM; not exercised here")
else:
    check("running label with a play icon",
          state["label"] == "scanner running" and state["icon"] == "play", state)
    urllib.request.urlopen(urllib.request.Request(
        BASE + "/queue/global", data=b"", method="POST"))
    html = page()
    print("  switch:", switch(html))
    check("paused label with a pause icon",
          switch(html)["label"] == "scanner paused" and switch(html)["icon"] == "pause",
          switch(html))
    urllib.request.urlopen(urllib.request.Request(
        BASE + "/queue/global", data=b"", method="POST"))

print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
sys.exit(0 if ok else 1)
