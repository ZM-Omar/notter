"""The note model: a list of blocks, each with styled characters.

Notes are stored as Markdown (with a little HTML for colors and underline) so
the files stay readable anywhere — but you never type or see that syntax.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace

# ---------------------------------------------------------------- formatting


@dataclass(frozen=True, slots=True)
class Fmt:
    bold: bool = False
    italic: bool = False
    underline: bool = False
    strike: bool = False
    light: bool = False
    code: bool = False
    color: str | None = None
    bg: str | None = None
    link: str | None = None


PLAIN = Fmt()

TEXT_KINDS = ("text", "h1", "h2", "h3", "bullet", "number", "todo", "quote", "callout", "code")
LIST_KINDS = ("bullet", "number", "todo")
HEADINGS = ("h1", "h2", "h3")


@dataclass
class Block:
    kind: str = "text"
    text: str = ""
    fmts: list[Fmt] = field(default_factory=list)
    indent: int = 0
    checked: bool = False
    src: str = ""  # image path
    icon: str = "💡"  # callout icon

    def __post_init__(self) -> None:
        if len(self.fmts) != len(self.text):
            fill = self.fmts[-1] if self.fmts else PLAIN
            self.fmts = (self.fmts + [fill] * len(self.text))[: len(self.text)]

    @property
    def is_text(self) -> bool:
        return self.kind in TEXT_KINDS

    def copy(self) -> "Block":
        return replace(self, fmts=list(self.fmts))


def text_block(text: str, kind: str = "text", fmt: Fmt = PLAIN, **kw) -> Block:
    return Block(kind, text, [fmt] * len(text), **kw)


# ---------------------------------------------------------------- palette
# Color palette. Values are stored in files as hex.
COLORS: list[tuple[str, str]] = [
    ("Gray", "#9b9a97"), ("Brown", "#b08463"), ("Orange", "#f2994a"), ("Yellow", "#e9c46a"),
    ("Green", "#6fcf97"), ("Blue", "#62a8ea"), ("Purple", "#bb87fc"), ("Pink", "#f78fb3"),
    ("Red", "#ff7369"),
]
BACKGROUNDS: list[tuple[str, str]] = [
    ("Gray", "#3a3a3a"), ("Brown", "#4a3528"), ("Orange", "#5c3b1e"), ("Yellow", "#5a4b1c"),
    ("Green", "#1f4a34"), ("Blue", "#1e3a5c"), ("Purple", "#3c2a5a"), ("Pink", "#5a2742"),
    ("Red", "#5c2522"),
]
HIGHLIGHT = "#5a4b1c"

# ---------------------------------------------------------------- inline writer
_ESC_ALWAYS = re.compile(r"([\\`*_\[\]<])")


def _esc(s: str) -> str:
    s = _ESC_ALWAYS.sub(r"\\\1", s)
    return s.replace("~~", r"\~\~").replace("==", r"\=\=")


def _css(f: Fmt) -> str:
    parts = []
    if f.color:
        parts.append(f"color:{f.color}")
    if f.bg:
        parts.append(f"background-color:{f.bg}")
    if f.light:
        parts.append("font-weight:300")
    return ";".join(parts)


def _run(text: str, f: Fmt, prev: str, nxt: str, touching: bool = False) -> str:
    if f == PLAIN or not text.strip():
        return _esc(text)
    core = text.strip(" ")
    lead = text[: len(text) - len(text.lstrip(" "))]
    trail = text[len(text.rstrip(" ")):]
    intraword = (not lead and (prev.isalnum() or touching)) or (not trail and nxt.isalnum())
    if f.code:
        ticks = "``" if "`" in core else "`"
        pad = " " if ticks == "``" else ""
        body = f"{ticks}{pad}{core}{pad}{ticks}"
    else:
        body = _esc(core)
    if f.italic:
        body = f"<i>{body}</i>" if intraword else f"*{body}*"
    if f.bold:
        body = f"<b>{body}</b>" if intraword else f"**{body}**"
    if f.strike:
        body = f"<s>{body}</s>" if intraword else f"~~{body}~~"
    if f.underline:
        body = f"<u>{body}</u>"
    if css := _css(f):
        body = f'<span style="{css}">{body}</span>'
    return lead + body + trail


def write_inline(text: str, fmts: list[Fmt]) -> str:
    runs: list[tuple[str, Fmt]] = []
    i = 0
    while i < len(text):
        j = i
        while j < len(text) and fmts[j] == fmts[i]:
            j += 1
        runs.append((text[i:j], fmts[i]))
        i = j
    out: list[str] = []
    k = 0
    pos = 0
    while k < len(runs):
        link = runs[k][1].link
        if link:
            m = k
            inner: list[str] = []
            start = pos
            while m < len(runs) and runs[m][1].link == link:
                t, f = runs[m]
                inner.append(_run(t, replace(f, link=None), text[pos - 1] if pos else " ",
                                  text[pos + len(t)] if pos + len(t) < len(text) else " ",
                                  bool(inner) and inner[-1][-1:] in ("*", "~", "_")))
                pos += len(t)
                m += 1
            label = "".join(inner) or _esc(link)
            out.append(f"[{label}]({link.replace(')', '%29').replace(' ', '%20')})")
            k = m
            del start
        else:
            t, f = runs[k]
            out.append(_run(t, f, text[pos - 1] if pos else " ",
                            text[pos + len(t)] if pos + len(t) < len(text) else " ",
                            bool(out) and out[-1][-1:] in ("*", "~", "_")))
            pos += len(t)
            k += 1
    return "".join(out)


# ---------------------------------------------------------------- inline parser
_TAG = re.compile(r"<(/?)([a-zA-Z]+)((?:\s+[a-zA-Z-]+\s*=\s*(?:\"[^\"]*\"|'[^']*'))*)\s*/?>")
_LINK = re.compile(r"\[((?:\\.|[^\]\\])*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_STYLE_ATTR = re.compile(r"style\s*=\s*[\"']([^\"']*)[\"']")


def _parse_css(css: str) -> dict:
    out: dict = {}
    for decl in css.split(";"):
        if ":" not in decl:
            continue
        k, v = (x.strip().lower() for x in decl.split(":", 1))
        if k == "color":
            out["color"] = v
        elif k in ("background", "background-color"):
            out["bg"] = v
        elif k == "font-weight":
            if v in ("bold", "bolder") or (v.isdigit() and int(v) >= 600):
                out["bold"] = True
            elif v in ("lighter",) or (v.isdigit() and int(v) <= 300):
                out["light"] = True
        elif k == "font-style" and v == "italic":
            out["italic"] = True
        elif k == "opacity":
            out["light"] = True
        elif k == "text-decoration":
            if "underline" in v:
                out["underline"] = True
            if "line-through" in v:
                out["strike"] = True
    return out


def parse_inline(s: str, base: Fmt = PLAIN) -> tuple[str, list[Fmt]]:
    chars: list[str] = []
    fmts: list[Fmt] = []
    md = {"bold": False, "italic": False, "strike": False, "hl": False}
    tags: list[tuple[str, dict]] = []  # open HTML tags and what they set

    def current() -> Fmt:
        f = {
            "bold": base.bold or md["bold"], "italic": base.italic or md["italic"],
            "strike": base.strike or md["strike"], "underline": base.underline,
            "light": base.light, "code": base.code, "color": base.color,
            "bg": HIGHLIGHT if md["hl"] else base.bg, "link": base.link,
        }
        for _, sets in tags:
            for k, v in sets.items():
                f[k] = v
        return Fmt(**f)

    def add(text: str, fmt: Fmt | None = None) -> None:
        fmt = fmt or current()
        for ch in text:
            chars.append(ch)
            fmts.append(fmt)

    n = len(s)
    i = 0
    while i < n:
        c = s[i]
        prev = s[i - 1] if i else " "
        nxt = s[i + 1] if i + 1 < n else " "
        if c == "\\" and i + 1 < n and not s[i + 1].isalnum() and s[i + 1] != " ":
            add(s[i + 1])
            i += 2
            continue
        if c == "`":
            m = re.match(r"`+", s[i:])
            ticks = m.group(0)
            end = s.find(ticks, i + len(ticks))
            if end >= 0:
                content = s[i + len(ticks) : end]
                if len(ticks) > 1 and content.startswith(" ") and content.endswith(" "):
                    content = content[1:-1]
                add(content, replace(current(), code=True))
                i = end + len(ticks)
                continue
        if s.startswith("**", i) or (s.startswith("__", i) and not prev.isalnum()) or (
            s.startswith("__", i) and md["bold"] and not (s[i + 2 : i + 3] or " ").isalnum()
        ):
            md["bold"] = not md["bold"]
            i += 2
            continue
        if s.startswith("~~", i):
            md["strike"] = not md["strike"]
            i += 2
            continue
        if s.startswith("==", i):
            md["hl"] = not md["hl"]
            i += 2
            continue
        if c in "*_":
            opening = not md["italic"] and nxt not in " \t" and (c == "*" or not prev.isalnum())
            closing = md["italic"] and prev not in " \t" and (c == "*" or not nxt.isalnum())
            if opening or closing:
                md["italic"] = not md["italic"]
                i += 1
                continue
        if c == "<":
            m = _TAG.match(s, i)
            if m:
                closing_tag, name, attrs = m.group(1) == "/", m.group(2).lower(), m.group(3) or ""
                sets: dict | None = {
                    "b": {"bold": True}, "strong": {"bold": True}, "i": {"italic": True},
                    "em": {"italic": True}, "u": {"underline": True}, "ins": {"underline": True},
                    "s": {"strike": True}, "del": {"strike": True}, "strike": {"strike": True},
                    "mark": {"bg": HIGHLIGHT}, "code": {"code": True}, "small": {"light": True},
                }.get(name)
                if name in ("span", "font"):
                    sm = _STYLE_ATTR.search(attrs)
                    sets = _parse_css(sm.group(1)) if sm else {}
                    cm = re.search(r"color\s*=\s*[\"']([^\"']+)", attrs)
                    if name == "font" and cm:
                        sets["color"] = cm.group(1)
                if name == "br":
                    add(" ")
                    i = m.end()
                    continue
                if sets is not None:
                    if closing_tag:
                        for k in range(len(tags) - 1, -1, -1):
                            if tags[k][0] == name:
                                del tags[k]
                                break
                    else:
                        tags.append((name, sets))
                    i = m.end()
                    continue
        if c == "[":
            m = _LINK.match(s, i)
            if m:
                url = m.group(2).replace("%20", " ").replace("%29", ")")
                t, f = parse_inline(m.group(1), replace(current(), link=url))
                chars.extend(t)
                fmts.extend(f)
                i = m.end()
                continue
        add(c)
        i += 1
    return "".join(chars), fmts


# ---------------------------------------------------------------- blocks
_DIVIDER = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")
_IMAGE = re.compile(r"^\s*!\[([^\]]*)\]\(([^)]+)\)\s*$")
_IMG_HTML = re.compile(r"^\s*<img\s[^>]*src=[\"']([^\"']+)[\"'][^>]*>\s*$", re.I)
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_TODO = re.compile(r"^[-*+]\s\[([ xX])\](?:\s(.*))?$")
_BULLET = re.compile(r"^[-*+](?:\s+(.*))?$")
_NUMBER = re.compile(r"^\d+[.)](?:\s+(.*))?$")
_QUOTE = re.compile(r"^>\s?(.*)$")
_ICON = re.compile(r"^([^\w\s\\<\[*_`~]{1,2}️?)\s+(.*)$")


def _indent_of(line: str) -> tuple[int, str]:
    expanded = line.expandtabs(4)
    stripped = expanded.lstrip(" ")
    return min((len(expanded) - len(stripped)) // 2, 8), stripped


def parse_doc(text: str, plain: bool = False) -> list[Block]:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if text.endswith("\n"):
        text = text[:-1]
    lines = text.split("\n")
    if plain:
        return [text_block(line) for line in lines] or [Block()]
    blocks: list[Block] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        indent, s = _indent_of(line)
        if s.startswith("```"):
            i += 1
            code: list[str] = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code.append(lines[i])
                i += 1
            i += 1
            for c in code or [""]:
                blocks.append(text_block(c, "code"))
            continue
        if _DIVIDER.match(line):
            blocks.append(Block("divider"))
        elif m := (_IMAGE.match(line) or _IMG_HTML.match(line)):
            src = m.group(2) if m.re is _IMAGE else m.group(1)
            alt = m.group(1) if m.re is _IMAGE else ""
            blocks.append(Block("image", alt, [PLAIN] * len(alt), src=src.strip().replace("%20", " "),
                                indent=indent))
        elif m := _HEADING.match(s):
            level = min(len(m.group(1)), 3)
            t, f = parse_inline(m.group(2))
            blocks.append(Block(f"h{level}", t, f))
        elif m := _TODO.match(s):
            t, f = parse_inline(m.group(2) or "")
            blocks.append(Block("todo", t, f, indent=indent, checked=m.group(1).lower() == "x"))
        elif m := _BULLET.match(s):
            t, f = parse_inline(m.group(1) or "")
            blocks.append(Block("bullet", t, f, indent=indent))
        elif m := _NUMBER.match(s):
            t, f = parse_inline(m.group(1) or "")
            blocks.append(Block("number", t, f, indent=indent))
        elif m := _QUOTE.match(s):
            body = m.group(1)
            cm = _ICON.match(body)
            if cm and not cm.group(1)[0].isascii():
                t, f = parse_inline(cm.group(2))
                blocks.append(Block("callout", t, f, indent=indent, icon=cm.group(1)))
            else:
                t, f = parse_inline(body)
                blocks.append(Block("quote", t, f, indent=indent))
        else:
            t, f = parse_inline(s)
            blocks.append(Block("text", t, f, indent=indent))
        i += 1
    return blocks or [Block()]


def number_labels(blocks: list[Block]) -> dict[int, int]:
    """Number for each 'number' block (restarts after a break at the same depth)."""
    out: dict[int, int] = {}
    counters: dict[int, int] = {}
    for i, b in enumerate(blocks):
        if b.kind == "number":
            for d in [d for d in counters if d > b.indent]:
                del counters[d]
            counters[b.indent] = counters.get(b.indent, 0) + 1
            out[i] = counters[b.indent]
        elif b.kind in LIST_KINDS and b.indent > 0:
            counters.pop(b.indent, None)
        else:
            for d in [d for d in counters if d >= b.indent]:
                del counters[d]
    return out


_NEEDS_ESC = re.compile(r"^(#{1,6}(\s|$)|[-+](\s|$)|\d+[.)](\s|$)|>|`{3}|[-*_]{3})")


def write_doc(blocks: list[Block], plain: bool = False) -> str:
    if plain:
        return "\n".join(
            "---" if b.kind == "divider" else (b.src if b.kind == "image" else b.text) for b in blocks
        ) + "\n"
    numbers = number_labels(blocks)
    out: list[str] = []
    i = 0
    while i < len(blocks):
        b = blocks[i]
        pre = "  " * b.indent
        if b.kind == "code":
            out.append("```")
            while i < len(blocks) and blocks[i].kind == "code":
                out.append(blocks[i].text)
                i += 1
            out.append("```")
            continue
        body = write_inline(b.text, b.fmts)
        if b.kind == "text":
            if body and b.text and body[0] == b.text[0] and _NEEDS_ESC.match(body):
                body = ("\\" + body) if not body[0].isdigit() else re.sub(r"^(\d+)([.)])", r"\1\\\2", body)
            out.append(pre + body)
        elif b.kind in HEADINGS:
            out.append("#" * int(b.kind[1]) + " " + body)
        elif b.kind == "bullet":
            out.append(f"{pre}- {body}")
        elif b.kind == "number":
            out.append(f"{pre}{numbers.get(i, 1)}. {body}")
        elif b.kind == "todo":
            out.append(f"{pre}- [{'x' if b.checked else ' '}] {body}")
        elif b.kind == "quote":
            out.append(f"{pre}> {body}")
        elif b.kind == "callout":
            out.append(f"{pre}> {b.icon or '💡'} {body}")
        elif b.kind == "divider":
            out.append("---")
        elif b.kind == "image":
            alt = b.text.replace("]", "")
            out.append(f"{pre}![{alt}]({b.src.replace(' ', '%20')})")
        i += 1
    return "\n".join(out) + "\n"


def plain_text(blocks: list[Block]) -> str:
    return "\n".join(b.text for b in blocks)
