"""The dependency rule: domain code must not import the dashboard.

The queue is shared by the web process and the worker. If a queue module imports
`keikan.web` (or the worker does), the two processes are coupled again and the next
dashboard refactor can break the scanner. Pin it so it does not drift back.
"""
import ast
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = pathlib.Path(__file__).resolve().parents[1] / "keikan"

ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


def resolved(path: pathlib.Path) -> set[str]:
    """Every module this file imports, with relative imports expanded."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    parts = path.relative_to(ROOT).with_suffix("").parts
    package = parts[:-1] if path.name != "__init__.py" else parts
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                # level 1 = this package, level 2 = its parent, ...
                keep = len(package) - (node.level - 1)
                base = "keikan." + ".".join(package[:keep]) if keep else "keikan"
            else:
                base = ""
            if node.module:
                out.add(f"{base}.{node.module}" if base else node.module)
            else:
                out.update(f"{base}.{alias.name}" if base else alias.name
                           for alias in node.names)
    return out


def files(folder: str) -> list[pathlib.Path]:
    return sorted((ROOT / folder).rglob("*.py"))


DOMAIN = (files("queue") + files("worker") + files("sandbox") + files("recon")
          + files("llm")
          + [ROOT / "events.py", ROOT / "overview.py", ROOT / "settings.py",
             ROOT / "extensions.py"])
for path in DOMAIN:
    imports = resolved(path)
    check(f"{path.relative_to(ROOT).as_posix()} does not import keikan.web",
          not any(m == "keikan.web" or m.startswith("keikan.web.")
                  for m in imports),
          ", ".join(sorted(m for m in imports if m.startswith("keikan.web"))))

for path in files("queue"):
    imports = resolved(path)
    check(f"{path.relative_to(ROOT).as_posix()} does not import worker/recon/web",
          not any(m.startswith(("keikan.web", "keikan.worker", "keikan.recon"))
                  for m in imports),
          ", ".join(sorted(m for m in imports
                           if m.startswith(("keikan.web", "keikan.worker", "keikan.recon")))))

print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
sys.exit(0 if ok else 1)
