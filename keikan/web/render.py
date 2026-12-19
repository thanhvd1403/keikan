"""Template environment and display filters. No Starlette templating wrapper —
one less thing that can change between library versions."""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import re
import time

import jinja2
from markupsafe import Markup, escape

TEMPLATES = pathlib.Path(__file__).with_name("templates")
STATIC = pathlib.Path(__file__).with_name("static")

env = jinja2.Environment(
    loader=jinja2.FileSystemLoader(TEMPLATES),
    autoescape=jinja2.select_autoescape(["html"]),
    trim_blocks=True,
    lstrip_blocks=True,
    auto_reload=True,
)


def _ts(ms: int | None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    if not ms:
        return "—"
    return dt.datetime.fromtimestamp(ms / 1000).strftime(fmt)


def _ago(ms: int | None) -> str:
    if not ms:
        return "never"
    delta = int(time.time() - ms / 1000)
    future = delta < 0
    delta = abs(delta)
    if delta < 60:
        text = f"{delta}s"
    elif delta < 3600:
        text = f"{delta // 60}m"
    elif delta < 86400:
        text = f"{delta // 3600}h"
    else:
        text = f"{delta // 86400}d"
    return f"in {text}" if future else f"{text} ago"


def _countdown(ms: int | None, now_ms: int | None = None) -> str:
    """Relative time until a future timestamp, e.g. ``in 4h 58m`` helper."""
    if ms is None:
        return "—"
    now = time.time() * 1000 if now_ms is None else float(now_ms)
    remaining = int(ms) - int(now)
    if remaining <= 0:
        return "now"
    seconds = (remaining + 999) // 1000
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


def _money(value: float | None) -> str:
    if not value:
        return "$0.00"
    return f"${value:,.4f}" if value < 1 else f"${value:,.2f}"


def _num(value: int | float | None) -> str:
    if value is None:
        return "—"
    if isinstance(value, float) and value != int(value):
        return f"{value:,.2f}"
    return f"{int(value):,}"


def _kb(value: int | None) -> str:
    if not value:
        return "—"
    return f"{value / 1024:,.0f} MB"


def _pretty(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return value
    return json.dumps(value, indent=2, ensure_ascii=False)


def render(name: str, **context) -> str:
    template = env.get_template(name)
    return template.render(**context)


# ---------------------------------------------------------------- markdown
# The triage agent writes markdown. Rendering it is worth ~50 lines because a report
# with headings and lists is readable where a wall of text is not. Everything is
# escaped *first*, then only the tags below are emitted, so this is not an HTML
# injection surface even if a repository contains hostile strings.
_INLINE = re.compile(r"`([^`]+)`|\*\*([^*]+)\*\*")
_HEADING = re.compile(r"^(#{1,4})\s+(.*)$")
_BULLET = re.compile(r"^[-*]\s+(.*)$")
_NUMBERED = re.compile(r"^\d+[.)]\s+(.*)$")


def _inline(text: str) -> str:
    def replace(m: re.Match[str]) -> str:
        if m.group(1) is not None:
            return f"<code>{m.group(1)}</code>"
        return f"<strong>{m.group(2)}</strong>"

    return _INLINE.sub(replace, text)


def markdown(text: str | None) -> Markup:
    """A deliberately small subset: headings, lists, fenced code, `code`, **bold**."""
    if not text:
        return Markup("")
    lines = str(text).replace("\r\n", "\n").split("\n")
    out: list[str] = []
    para: list[str] = []
    code: list[str] | None = None
    list_tag: str | None = None

    def flush_para() -> None:
        if para:
            out.append(f"<p>{_inline(escape(' '.join(para)))}</p>")
            para.clear()

    def close_list() -> None:
        nonlocal list_tag
        if list_tag:
            out.append(f"</{list_tag}>")
            list_tag = None

    for raw in lines:
        if raw.strip().startswith("```"):
            if code is None:
                flush_para()
                close_list()
                code = []
            else:
                out.append(f"<pre><code>{escape(chr(10).join(code))}</code></pre>")
                code = None
            continue
        if code is not None:
            code.append(raw)
            continue

        line = raw.strip()
        if not line:
            flush_para()
            close_list()
            continue

        m = _HEADING.match(line)
        if m:
            flush_para()
            close_list()
            level = min(len(m.group(1)) + 2, 5)   # report headings start at h3
            out.append(f"<h{level}>{_inline(escape(m.group(2)))}</h{level}>")
            continue

        m = _BULLET.match(line)
        if m:
            flush_para()
            if list_tag != "ul":
                close_list()
                out.append("<ul>")
                list_tag = "ul"
            out.append(f"<li>{_inline(escape(m.group(1)))}</li>")
            continue

        m = _NUMBERED.match(line)
        if m:
            flush_para()
            if list_tag != "ol":
                close_list()
                out.append("<ol>")
                list_tag = "ol"
            out.append(f"<li>{_inline(escape(m.group(1)))}</li>")
            continue

        close_list()
        para.append(line)

    flush_para()
    close_list()
    if code is not None:
        out.append(f"<pre><code>{escape(chr(10).join(code))}</code></pre>")
    return Markup("\n".join(out))


def _conf(value) -> dict:
    """Confidence as a word, so "0.62" does not have to be interpreted in the moment."""
    try:
        number = float(value) if value is not None else None
    except (TypeError, ValueError):
        number = None
    if number is None:
        return {"label": "unrated", "cls": "none"}
    if number >= 0.8:
        return {"label": "confident", "cls": "high"}
    if number >= 0.5:
        return {"label": "likely", "cls": "mid"}
    return {"label": "low confidence", "cls": "low"}


env.filters["md"] = markdown
env.filters["conf"] = _conf


def asset_v(name: str) -> str:
    """Cache-buster for /static files.

    A stylesheet URL never changes, so a browser keeps the old copy across a deploy
    and you end up debugging CSS that is not on disk. The mtime is enough: it changes
    exactly when the file does, and it costs one stat per render.
    """
    try:
        return str(int((STATIC / name).stat().st_mtime))
    except OSError:
        return "0"


env.globals["asset_v"] = asset_v
env.filters["ts"] = _ts
env.filters["ago"] = _ago
env.filters["countdown"] = _countdown
env.filters["money"] = _money
env.filters["num"] = _num
env.filters["kb"] = _kb
env.filters["pretty"] = _pretty
