"""Report rendering: the markdown subset, escaping, and the confidence bands."""
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan.web.render import _conf, markdown  # noqa: E402

ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


html = str(markdown("""## Attack path

# Top

The value reaches `eval()` from **request kwargs**.

- first bullet
- second with `code`

1. step one
2. step two

```
payload = "__import__('os')"
```
"""))
for needle, label in [
    ("<h4>Attack path</h4>", "h2 heading -> h4 (panels own h2)"),
    ("<h3>Top</h3>", "h1 heading -> h3"),
    ("<code>eval()</code>", "inline code"),
    ("<strong>request kwargs</strong>", "bold"),
    ("<ul>", "bullets"),
    ("<ol>", "numbered"),
    ("<pre><code>payload", "fence"),
]:
    check(label, needle in html, needle)

print("escaping")
danger = str(markdown('<script>alert(1)</script> **bold** & `x`\n\n<img src=x onerror=alert(1)>'))
check("no raw script tag", "<script>" not in danger, danger[:80])
check("angle brackets escaped", "&lt;script&gt;" in danger or "&lt;img" in danger)
check("still renders markdown around it", "<strong>bold</strong>" in danger)

print("confidence bands")
check("0.9 confident", _conf(0.9)["label"] == "confident")
check("0.6 likely", _conf(0.6)["label"] == "likely")
check("0.2 low", _conf(0.2)["label"] == "low confidence")
check("0.0 is rated, not unrated", _conf(0.0)["label"] == "low confidence", _conf(0.0))
check("None unrated", _conf(None)["label"] == "unrated")
check("garbage unrated", _conf("abc")["label"] == "unrated")

print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
sys.exit(0 if ok else 1)
