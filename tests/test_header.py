"""Header: build stamp, and the two icon-only switches (recon + scan queue).

The buttons carry no text on purpose: the icon names the subsystem, the colour names
the state, and title/aria-label carry the words. This checks that pairing.
"""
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


def post(path):
    urllib.request.urlopen(urllib.request.Request(BASE + path, data=b"", method="POST"))


def brand(html):
    m = re.search(r'<span class="ver"[^>]*>(.*?)</span>', html, re.S)
    return m.group(1).strip() if m else None


def switches(html):
    block = re.search(r'<div class="global-switch">(.*?)</div>', html, re.S)
    if not block:
        return {}
    found = {}
    forms = re.findall(r'<form[^>]*action="([^"]+)"[^>]*>(.*?)</form>', block.group(1), re.S)
    for action, body in forms:
        m = re.search(r'<button type="(?:submit|button)" class="(is-\w+)"([^>]*)>(.*?)</button>',
                      body, re.S)
        if not m:
            continue
        markup = m.group(3)
        icon = ("radar" if "M12 12l5.9-5.9" in markup
                else "scan" if "M14 3H7" in markup else "?")
        aria = re.search(r'aria-label="([^"]*)"', m.group(2))
        found[action] = {
            "cls": m.group(1),
            "icon": icon,
            "label": re.sub(r"<[^>]+>", "", markup).strip(),
            "aria": aria.group(1) if aria else "",
            "disabled": " disabled" in m.group(2),
        }
    return found


print("T1 the two switches")
html = page()
state = switches(html)
print("  brand:", brand(html), "| switches:", state)
check("build stamp rendered", brand(html) is not None and brand(html) != "", brand(html))
check("recon switch present", "/recon/toggle" in state)
check("scan switch present", "/queue/global" in state)
if "/recon/toggle" in state and "/queue/global" in state:
    check("radar icon on the recon switch", state["/recon/toggle"]["icon"] == "radar")
    check("file+magnifier icon on the scan switch", state["/queue/global"]["icon"] == "scan")
    check("no text on either button",
          not state["/recon/toggle"]["label"] and not state["/queue/global"]["label"], state)
    check("both buttons have an accessible name",
          bool(state["/recon/toggle"]["aria"]) and bool(state["/queue/global"]["aria"]), state)

recon = state.get("/recon/toggle", {})
scan = state.get("/queue/global", {})

if scan.get("cls") == "is-locked":
    # This box has no usable LLM: the pipeline is stopped on purpose, and neither
    # switch may offer an action that would do nothing.
    check("locked scan switch is disabled", scan.get("disabled"), scan)
    check("locked recon switch is disabled too", recon.get("disabled"), recon)
    check("dashboard explains why", "pipeline stopped" in html)
    print("T2 paused/running states need a usable LLM; not exercised here")
else:
    check("scanner running is green", scan.get("cls") == "is-running", scan)
    post("/queue/global")
    html = page()
    paused = switches(html)["/queue/global"]
    print("  paused scan switch:", paused)
    check("scanner paused is red", paused["cls"] == "is-paused" and paused["icon"] == "scan",
          paused)
    post("/queue/global")

    recon_now = switches(page())["/recon/toggle"]
    check("recon is green or red, never locked with a working LLM",
          recon_now["cls"] in ("is-running", "is-paused"), recon_now)
    post("/recon/toggle")
    flipped = switches(page())["/recon/toggle"]
    check("recon switch flips state", flipped["cls"] != recon_now["cls"], flipped)
    post("/recon/toggle")

print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
sys.exit(0 if ok else 1)
