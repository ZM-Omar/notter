"""A visual (what-you-see-is-what-you-get) block editor.

You never see Markdown: bold is bold, headings are big, to-dos are checkboxes.
"""

from __future__ import annotations

import functools
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from urllib.parse import unquote, urlparse

from rich.cells import get_character_cell_size
from rich.segment import Segment
from rich.style import Style
from textual import events
from textual.binding import Binding
from textual.geometry import Offset, Size
from textual.message import Message
from textual.scroll_view import ScrollView
from textual.strip import Strip

from .bigtext import BigText
from .motion import SmoothScroll
from .config import IMAGE_EXTS
from .spell import WORD_RE, speller
from .doc import (
    HEADINGS, LIST_KINDS, PLAIN, Block, Fmt, number_labels, parse_doc, plain_text, text_block,
)

Pos = tuple[int, int]
WORD_END = " .,;:!?)]}\"»…"


@functools.lru_cache(maxsize=4096)
def cw(ch: str) -> int:
    return get_character_cell_size(ch)


def wrap(text: str, width: int) -> list[tuple[int, int]]:
    """Word-wrap into (start, end) character ranges that fit `width` cells."""
    width = max(4, width)
    if not text:
        return [(0, 0)]
    rows: list[tuple[int, int]] = []
    start, used, last_space, i = 0, 0, -1, 0
    n = len(text)
    while i < n:
        c = text[i]
        w = cw(c)
        if used + w > width and i > start:
            if c == " ":
                rows.append((start, i + 1))
                start, used, last_space = i + 1, 0, -1
                i += 1
                continue
            brk = last_space + 1 if last_space >= start else i
            rows.append((start, brk))
            start = brk
            used = sum(cw(x) for x in text[start:i])
            last_space = -1
            continue
        if c == " ":
            last_space = i
        used += w
        i += 1
    rows.append((start, n))
    return rows


# ---------------------------------------------------------------- clipboard
def _wayland() -> bool:
    return bool(os.environ.get("WAYLAND_DISPLAY")) and shutil.which("wl-paste") is not None


def system_copy(text: str) -> None:
    if _wayland() and shutil.which("wl-copy"):
        try:
            subprocess.run(["wl-copy"], input=text.encode(), timeout=2,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            pass
    elif shutil.which("xclip") and os.environ.get("DISPLAY"):
        try:
            subprocess.run(["xclip", "-selection", "clipboard"], input=text.encode(), timeout=2)
        except (OSError, subprocess.SubprocessError):
            pass


def system_paste() -> tuple[str, object] | None:
    if _wayland():
        try:
            types = subprocess.run(["wl-paste", "--list-types"], capture_output=True, timeout=2).stdout.decode()
            for mime in ("image/png", "image/jpeg", "image/webp", "image/gif"):
                if mime in types.split():
                    data = subprocess.run(["wl-paste", "--type", mime], capture_output=True, timeout=4).stdout
                    return ("image:" + mime.split("/")[1], data)
            out = subprocess.run(["wl-paste", "--no-newline"], capture_output=True, timeout=2)
            if out.returncode == 0:
                return ("text", out.stdout.decode("utf-8", "replace"))
        except (OSError, subprocess.SubprocessError):
            return None
    elif shutil.which("xclip") and os.environ.get("DISPLAY"):
        try:
            out = subprocess.run(["xclip", "-selection", "clipboard", "-o"], capture_output=True, timeout=2)
            return ("text", out.stdout.decode("utf-8", "replace"))
        except (OSError, subprocess.SubprocessError):
            return None
    return None


def image_paths_in(text: str) -> list[Path]:
    found = []
    for raw in text.strip().splitlines():
        raw = raw.strip().strip("'\"")
        if raw.startswith("file://"):
            raw = unquote(urlparse(raw).path)
        if not raw:
            continue
        p = Path(raw).expanduser()
        try:
            ok = p.suffix.lower() in IMAGE_EXTS and p.is_file()
        except OSError:
            ok = False
        if not ok:
            return []
        found.append(p)
    return found


@dataclass
class Row:
    bi: int
    kind: str  # text | big | img | div | gap | missing
    start: int = 0
    end: int = 0
    first: bool = True
    last: bool = True
    seg: list | None = None


PLACEHOLDERS = {
    "text": "Type '/' for blocks, or just write…",
    "h1": "Heading 1", "h2": "Heading 2", "h3": "Heading 3",
    "bullet": "List", "number": "List", "todo": "To-do", "quote": "Quote",
    "callout": "Callout", "code": "Code",
}
GUTTER = {"h1": "H1", "h2": "H2", "h3": "H3"}
AUTOFORMAT = {
    "#": "h1", "##": "h2", "###": "h3", "-": "bullet", "*": "bullet", "+": "bullet",
    "1.": "number", "1)": "number", "[]": "todo", "[ ]": "todo", ">": "quote", "```": "code",
}


class RichEditor(SmoothScroll, ScrollView, can_focus=True):
    """The page you write on."""

    COMPONENT_CLASSES = {
        "editor--cursor", "editor--selection", "editor--muted", "editor--accent", "editor--code",
        "editor--callout", "editor--placeholder", "editor--error", "editor--done",
        "editor--misspelled",
    }

    DEFAULT_CSS = """
    RichEditor {
        background: $background;
        color: $foreground;
        scrollbar-size-vertical: 1;
    }
    RichEditor > .editor--cursor { background: $block-cursor-background; color: $block-cursor-foreground; }
    RichEditor > .editor--selection { background: $primary 45%; }
    RichEditor > .editor--muted { color: $text-muted; }
    RichEditor > .editor--accent { color: $accent; }
    RichEditor > .editor--code { background: $surface; color: $text-warning; }
    RichEditor > .editor--callout { background: $surface; }
    RichEditor > .editor--placeholder { color: $text-disabled; }
    RichEditor > .editor--error { color: $text-error; }
    RichEditor > .editor--done { color: $text-muted; }
    RichEditor > .editor--misspelled { color: $text-error; text-style: underline; }
    """

    BINDINGS = [
        Binding("ctrl+a", "select_all", "Select all", show=False),
        Binding("ctrl+c", "copy", "Copy", show=False),
        Binding("ctrl+x", "cut", "Cut", show=False),
        Binding("ctrl+v", "paste", "Paste", show=False),
        Binding("ctrl+z", "undo", "Undo", show=False),
        Binding("ctrl+y,ctrl+shift+z", "redo", "Redo", show=False),
        Binding("ctrl+b", "toggle('bold')", "Bold", show=False),
        Binding("ctrl+i,alt+i", "toggle('italic')", "Italic", show=False),
        Binding("ctrl+u", "toggle('underline')", "Underline", show=False),
        Binding("ctrl+shift+x,alt+x", "toggle('strike')", "Strikethrough", show=False),
        Binding("ctrl+e", "toggle('code')", "Inline code", show=False),
        Binding("ctrl+shift+h,alt+h", "highlight", "Highlight", show=False),
        Binding("ctrl+d", "duplicate", "Duplicate block", show=False),
        Binding("ctrl+shift+k", "delete_block", "Delete block", show=False),
        Binding("alt+up", "move_block(-1)", "Move up", show=False),
        Binding("alt+down", "move_block(1)", "Move down", show=False),
        Binding("ctrl+enter,alt+enter", "toggle_todo", "Toggle to-do", show=False),
        Binding("ctrl+alt+0", "kind('text')", "Text", show=False),
        Binding("ctrl+alt+1", "kind('h1')", "Heading 1", show=False),
        Binding("ctrl+alt+2", "kind('h2')", "Heading 2", show=False),
        Binding("ctrl+alt+3", "kind('h3')", "Heading 3", show=False),
        Binding("ctrl+alt+4", "kind('todo')", "To-do", show=False),
        Binding("ctrl+alt+5", "kind('bullet')", "Bullets", show=False),
        Binding("ctrl+alt+6", "kind('number')", "Numbers", show=False),
        Binding("ctrl+backslash", "app.toggle_sidebar", show=False),
    ]

    # ------------------------------------------------------------ messages
    class Changed(Message):
        def __init__(self, editor: "RichEditor") -> None:
            super().__init__()
            self.editor = editor

    class CursorMoved(Message):
        def __init__(self, editor: "RichEditor") -> None:
            super().__init__()
            self.editor = editor

    class SlashTyped(Message):
        def __init__(self, editor: "RichEditor", bi: int, ci: int) -> None:
            super().__init__()
            self.editor, self.bi, self.ci = editor, bi, ci

    class ImageData(Message):
        def __init__(self, editor: "RichEditor", data: bytes, ext: str) -> None:
            super().__init__()
            self.editor, self.data, self.ext = editor, data, ext

    class ImageFiles(Message):
        def __init__(self, editor: "RichEditor", paths: list[Path]) -> None:
            super().__init__()
            self.editor, self.paths = editor, paths

    class OpenLink(Message):
        def __init__(self, url: str) -> None:
            super().__init__()
            self.url = url

    class EditRequested(Message):
        def __init__(self, editor: "RichEditor") -> None:
            super().__init__()
            self.editor = editor

    class SpellMenu(Message):
        """Right-click on an underlined word."""
        def __init__(self, editor: "RichEditor", bi: int, start: int, word: str, at: Offset) -> None:
            super().__init__()
            self.editor, self.bi, self.start, self.word, self.at = editor, bi, start, word, at

    class LinkRequested(Message):
        def __init__(self, editor: "RichEditor") -> None:
            super().__init__()
            self.editor = editor

    # ------------------------------------------------------------ setup
    def __init__(self, blocks: list[Block], *, plain: bool = False, base_dir: Path | None = None,
                 **kwargs) -> None:
        super().__init__(**kwargs)
        self.blocks: list[Block] = blocks or [Block()]
        self.plain = plain
        self.base_dir = base_dir or Path.home()
        self.cur: Pos = (0, 0)
        self.anchor: Pos | None = None
        self.read_only = False
        self.narrow = True
        self.big_headings = True
        self.heading_font = "monospace"
        self.typing_fmt: Fmt | None = None
        self.big = BigText()
        self._rows: list[Row] = []
        self._first_row: list[int] = []
        self._left = 4
        self._page = 80
        self._pref_x: int | None = None
        self._undo: list[tuple] = []
        self._redo: list[tuple] = []
        self._last_snap = ("", 0.0)
        self._dragging = False
        self._clip_plain = ""
        self._clip_blocks: list[Block] = []
        self.version = 0
        # spelling
        self.spellcheck = True     # underline unknown words
        self.autocorrect = True    # fix obvious typos when a word is finished
        self._spell_spans: dict[str, list[tuple[int, int]]] = {}
        self._spell_queue: set[str] = set()
        self._spell_busy = False
        self._last_fix: tuple | None = None   # (word, version) of the last autocorrect

    def on_mount(self) -> None:
        self.relayout()

    def on_resize(self) -> None:
        self.relayout()

    def on_focus(self) -> None:
        self.refresh()

    def on_blur(self) -> None:
        self.refresh()

    # ------------------------------------------------------------ geometry
    @property
    def active_block(self) -> int:
        return -1 if self.read_only else self.cur[0]

    def _prefix_width(self, b: Block, number: int = 0) -> int:
        return {
            "bullet": 3, "todo": 3, "quote": 2, "code": 2,
            "callout": 5, "number": len(f"{number}.") + 1,
        }.get(b.kind, 0)

    def relayout(self) -> None:
        width = self.scrollable_content_region.width or self.size.width or 80
        if self.narrow:
            page = min(width - 8, 96)
        else:
            page = width - 8
        page = max(page, 16)
        left = max(4, (width - page) // 2)
        self._left, self._page = left, page
        numbers = number_labels(self.blocks)
        self._numbers = numbers
        rows: list[Row] = []
        first: list[int] = []
        active = self.active_block
        fg = self.app.theme_variables.get("foreground", "#dddddd") if self.is_mounted else "#dddddd"
        accent = self.app.theme_variables.get("accent", fg) if self.is_mounted else fg
        for bi, b in enumerate(self.blocks):
            if b.kind in ("h1", "h2") and bi > 0 and not self.plain:
                rows.append(Row(bi, "gap"))
            first.append(len(rows))
            ind = b.indent * 3
            avail = max(8, page - ind - self._prefix_width(b, numbers.get(bi, 0)))
            if b.kind == "divider":
                rows.append(Row(bi, "div"))
                continue
            if b.kind == "image":
                path = Path(b.src).expanduser()
                if not path.is_absolute():
                    path = self.base_dir / path
                segrows = self.big.picture(path, min(avail, 72)) if path.exists() else None
                if segrows:
                    for k, seg in enumerate(segrows):
                        rows.append(Row(bi, "img", first=k == 0, last=k == len(segrows) - 1, seg=seg))
                else:
                    rows.append(Row(bi, "missing"))
                continue
            if (b.kind in HEADINGS and bi != active and self.big_headings and not self.plain
                    and b.text.strip()):
                segrows = self.big.heading(b.text, b.fmts, b.kind, avail, self.heading_font,
                                             accent if b.kind == "h1" else fg, accent)
                if segrows:
                    for k, seg in enumerate(segrows):
                        rows.append(Row(bi, "big", 0, len(b.text), k == 0, k == len(segrows) - 1, seg))
                    continue
            parts = wrap(b.text, avail - 1)
            for k, (s, e) in enumerate(parts):
                rows.append(Row(bi, "text", s, e, k == 0, k == len(parts) - 1))
        self._rows = rows
        self._first_row = first
        self.virtual_size = Size(width, len(rows) + max(3, self.size.height // 3))
        self.refresh()

    def _cursor_row(self) -> int:
        bi, ci = self.cur
        if not self._first_row or bi >= len(self._first_row):
            return 0
        r = self._first_row[bi]
        while r < len(self._rows) and self._rows[r].bi == bi:
            row = self._rows[r]
            if row.kind != "text":
                return r
            if row.start <= ci < row.end or (ci == row.end and row.last):
                return r
            r += 1
        return min(self._first_row[bi], len(self._rows) - 1)

    def _text_col(self, row: Row) -> int:
        b = self.blocks[row.bi]
        return self._left + b.indent * 3 + self._prefix_width(b, self._numbers.get(row.bi, 0))

    def _cursor_x(self) -> int:
        r = self._cursor_row()
        if not self._rows:
            return 0
        row = self._rows[r]
        if row.kind != "text":
            return 0
        text = self.blocks[row.bi].text
        return sum(cw(c) for c in text[row.start : self.cur[1]])

    def _ci_at(self, row: Row, x: int) -> int:
        b = self.blocks[row.bi]
        if row.kind == "big":
            return min(len(b.text), max(0, x))
        if row.kind != "text":
            return 0
        used = 0
        for i in range(row.start, row.end):
            w = cw(b.text[i])
            if used + w / 2 > x:
                return i
            used += w
        if not row.last and row.end > row.start:
            return row.end - 1 if b.text[row.end - 1] == " " else row.end
        return row.end

    def _pos_at(self, y: int, x: int) -> Pos:
        if not self._rows:
            return (0, 0)
        y = max(0, min(y, len(self._rows) - 1))
        row = self._rows[y]
        if row.kind == "gap" and y + 1 < len(self._rows):
            row = self._rows[y + 1]
        return (row.bi, self._ci_at(row, x - self._text_col(row)))

    def scroll_to_cursor(self) -> None:
        """Keep the cursor in view: small steps snap, bigger jumps glide."""
        r = self._cursor_row()
        height = self.size.height
        if height <= 0:
            return
        top = self.scroll_destination
        margin = 2 if height > 8 else 0
        if r - margin < top:
            target = max(0, r - margin)
        elif r + margin + 1 > top + height:
            target = r + margin + 1 - height
        else:
            return
        if abs(target - top) <= 2 and not self._gliding():
            self.scroll_to(y=target, animate=False, force=True)
        else:
            self.glide_to(target, duration=0.14)

    # ------------------------------------------------------------ rendering
    def _fmt_style(self, f: Fmt, accent: Style, code: Style) -> Style:
        st = Style(
            bold=f.bold or None, italic=f.italic or None,
            underline=(f.underline or bool(f.link)) or None, strike=f.strike or None,
            dim=f.light or None,
        )
        if f.code:
            st = st + code
        if f.link and not f.color:
            st = st + Style(color=accent.color)
        if f.color:
            st = st + Style(color=f.color)
        if f.bg:
            st = st + Style(bgcolor=f.bg)
        return st

    def render_line(self, y: int) -> Strip:
        width = self.size.width
        base = self.rich_style
        idx = y + int(self.scroll_offset.y)
        if idx >= len(self._rows):
            return Strip.blank(width, base)
        row = self._rows[idx]
        b = self.blocks[row.bi]
        gs = self.get_component_rich_style
        muted, accent, code = gs("editor--muted"), gs("editor--accent"), gs("editor--code")
        sel_style, cur_style = gs("editor--selection"), gs("editor--cursor")
        is_active = row.bi == self.active_block
        show_cursor = self.has_focus and not self.read_only
        sel = self.selection()
        segs: list[Segment] = []

        # gutter
        gutter = ""
        if is_active and row.first and not self.read_only:
            gutter = GUTTER.get(b.kind, "▶" if b.kind in ("image", "divider") else "")
        segs.append(Segment(gutter.rjust(self._left - 2) + "  ", base + muted))
        if row.kind == "gap":
            return Strip(segs).adjust_cell_length(width, base)
        segs.append(Segment(" " * (b.indent * 3), base))

        block_bg = base
        if b.kind == "code":
            block_bg = base + code
        elif b.kind == "callout":
            block_bg = base + gs("editor--callout")

        # prefix
        n = self._numbers.get(row.bi, 0)
        pw = self._prefix_width(b, n)
        if pw:
            if row.first:
                if b.kind == "bullet":
                    segs.append(Segment(f"{'•◦▪'[b.indent % 3]}  ", base + accent))
                elif b.kind == "number":
                    segs.append(Segment(f"{n}. ", base + accent))
                elif b.kind == "todo":
                    box = "☑" if b.checked else "☐"
                    segs.append(Segment(f"{box}  ", base + (accent if b.checked else muted)))
                elif b.kind == "quote":
                    segs.append(Segment("▌ ", base + accent))
                elif b.kind == "callout":
                    icon = b.icon or "💡"
                    icon_w = sum(cw(c) for c in icon)
                    segs.append(Segment(" " + icon + " " * max(1, pw - 1 - icon_w), block_bg))
                else:
                    segs.append(Segment(" " * pw, block_bg))
            else:
                if b.kind == "quote":
                    segs.append(Segment("▌ ", base + accent))
                else:
                    segs.append(Segment(" " * pw, block_bg))

        if row.kind == "div":
            selected = sel is not None and sel[0] <= (row.bi, 0) < sel[1]
            st = base + (accent if is_active and not self.read_only else muted)
            if selected:
                st = st + sel_style
            segs.append(Segment("─" * (self._page - b.indent * 3), st))
        elif row.kind in ("img", "big"):
            selected = sel is not None and sel[0] <= (row.bi, 0) < sel[1]
            segs.extend(row.seg or [])
            if selected:
                segs.append(Segment(" ", base + sel_style))
        elif row.kind == "missing":
            segs.append(Segment(f"🖼  Image not found: {b.src}", base + gs("editor--error")))
        else:
            text = b.text
            kind_style = block_bg
            if b.kind in HEADINGS:
                kind_style = kind_style + Style(bold=True)
                if b.kind == "h1":
                    kind_style = kind_style + Style(color=accent.color)
            if b.kind == "todo" and b.checked:
                kind_style = kind_style + gs("editor--done") + Style(strike=True)
            if b.kind == "quote":
                kind_style = kind_style + Style(italic=True)
            cursor_ci = self.cur[1] if (show_cursor and row.bi == self.cur[0]) else -1
            if not text and is_active and not self.read_only:
                ph = PLACEHOLDERS.get(b.kind, "")
                if b.kind == "text" and len(self.blocks) == 1:
                    ph = "Start writing… type '/' for headings, to-dos, images and more"
                if show_cursor:
                    segs.append(Segment(" ", cur_style))
                    segs.append(Segment(ph[1:] if ph else "", base + gs("editor--placeholder")))
                else:
                    segs.append(Segment(ph, base + gs("editor--placeholder")))
            elif not text and len(self.blocks) == 1 and not self.read_only:
                segs.append(Segment("Start writing…", base + gs("editor--placeholder")))
            else:
                bad = self._misspelled_chars(row.bi, b, cursor_ci)
                bad_style = gs("editor--misspelled")
                run_text, run_style = "", None
                for i in range(row.start, row.end):
                    st = kind_style + self._fmt_style(b.fmts[i], accent, code)
                    if i in bad:
                        st = st + bad_style
                    if sel is not None and sel[0] <= (row.bi, i) < sel[1]:
                        st = st + sel_style
                    if i == cursor_ci:
                        st = st + cur_style
                    if st != run_style and run_text:
                        segs.append(Segment(run_text, run_style))
                        run_text = ""
                    run_style = st
                    run_text += text[i]
                if run_text:
                    segs.append(Segment(run_text, run_style))
                if cursor_ci == row.end and row.last:
                    segs.append(Segment(" ", cur_style))
                elif sel is not None and row.end == len(text) and row.last and \
                        sel[0] <= (row.bi, len(text)) < sel[1] and row.bi < sel[1][0]:
                    segs.append(Segment(" ", base + sel_style))
        strip = Strip(segs)
        # Fill callouts / code blocks across the page.
        if b.kind in ("code", "callout") and row.kind == "text":
            page_end = self._left + self._page
            if strip.cell_length < page_end:
                strip = Strip(segs + [Segment(" " * (page_end - strip.cell_length), block_bg)])
        return strip.adjust_cell_length(width, base)

    # ------------------------------------------------------------ selection helpers
    def selection(self) -> tuple[Pos, Pos] | None:
        if self.anchor is None or self.anchor == self.cur:
            return None
        a, b = sorted((self.anchor, self.cur))
        return a, b

    def selected_blocks(self) -> range:
        sel = self.selection()
        if sel is None:
            return range(self.cur[0], self.cur[0] + 1)
        a, b = sel
        end = b[0] if (b[1] == 0 and b[0] > a[0]) else b[0]
        return range(a[0], end + 1)

    def _iter_selected_chars(self):
        sel = self.selection()
        if sel is None:
            return
        (b1, c1), (b2, c2) = sel
        for bi in range(b1, b2 + 1):
            blk = self.blocks[bi]
            if not blk.is_text:
                continue
            s = c1 if bi == b1 else 0
            e = c2 if bi == b2 else len(blk.text)
            for i in range(s, e):
                yield blk, i

    def selected_text(self) -> str:
        sel = self.selection()
        if sel is None:
            return ""
        return plain_text(self._fragment(*sel))

    # ------------------------------------------------------------ undo
    def _snap(self, kind: str = "edit") -> None:
        now = time.monotonic()
        if kind == "type" and self._last_snap[0] == "type" and now - self._last_snap[1] < 1.2:
            self._last_snap = ("type", now)
            return
        self._undo.append(([b.copy() for b in self.blocks], self.cur, self.anchor))
        if len(self._undo) > 300:
            self._undo.pop(0)
        self._redo.clear()
        self._last_snap = (kind, now)

    def action_undo(self) -> None:
        if not self._undo or self.read_only:
            return
        if self._last_fix and self._last_fix[1] == self.version:
            speller().ignore(self._last_fix[0])  # you undid it: leave this word alone
            self._spell_spans.clear()
        self._last_fix = None
        self._redo.append(([b.copy() for b in self.blocks], self.cur, self.anchor))
        self.blocks, self.cur, self.anchor = self._undo.pop()
        self._last_snap = ("", 0.0)
        self._changed()

    def action_redo(self) -> None:
        if not self._redo or self.read_only:
            return
        self._undo.append(([b.copy() for b in self.blocks], self.cur, self.anchor))
        self.blocks, self.cur, self.anchor = self._redo.pop()
        self._changed()

    # ------------------------------------------------------------ after changes
    def _clamp(self) -> None:
        if not self.blocks:
            self.blocks = [Block()]
        bi = max(0, min(self.cur[0], len(self.blocks) - 1))
        b = self.blocks[bi]
        ci = max(0, min(self.cur[1], len(b.text) if b.is_text else 0))
        self.cur = (bi, ci)
        if self.anchor is not None:
            abi = max(0, min(self.anchor[0], len(self.blocks) - 1))
            ab = self.blocks[abi]
            self.anchor = (abi, max(0, min(self.anchor[1], len(ab.text) if ab.is_text else 0)))

    def _changed(self) -> None:
        self.version += 1
        self._clamp()
        self.relayout()
        self.scroll_to_cursor()
        self.post_message(self.Changed(self))
        self.post_message(self.CursorMoved(self))

    def _moved(self, keep_pref: bool = False, keep_typing: bool = False) -> None:
        old_active = getattr(self, "_last_active", None)
        self._clamp()
        if not keep_pref:
            self._pref_x = None
        if not keep_typing:
            self.typing_fmt = None
        if old_active != self.cur[0]:
            self.relayout()
        else:
            self.refresh()
        self._last_active = self.cur[0]
        self.scroll_to_cursor()
        self.post_message(self.CursorMoved(self))

    # ------------------------------------------------------------ editing core
    def current_fmt(self) -> Fmt:
        if self.typing_fmt is not None:
            return self.typing_fmt
        sel = self.selection()
        if sel is not None:
            for blk, i in self._iter_selected_chars():
                return blk.fmts[i]
        bi, ci = self.cur
        b = self.blocks[bi]
        if not b.is_text or not b.text:
            return PLAIN
        f = b.fmts[ci - 1] if ci > 0 else b.fmts[0]
        return f

    def _insert_fmt(self) -> Fmt:
        if self.typing_fmt is not None:
            return self.typing_fmt
        f = self.current_fmt()
        bi, ci = self.cur
        b = self.blocks[bi]
        # don't continue a link or code span past its end
        if f.link and (ci >= len(b.text) or b.fmts[ci].link != f.link):
            f = replace(f, link=None)
        if f.code and (ci >= len(b.text) or not b.fmts[ci].code):
            f = replace(f, code=False)
        return f

    def _delete_selection(self) -> bool:
        sel = self.selection()
        if sel is None:
            self.anchor = None
            return False
        self.cur = self._delete_range(*sel)
        self.anchor = None
        return True

    def _delete_range(self, a: Pos, b: Pos) -> Pos:
        (b1, c1), (b2, c2) = a, b
        blk1, blk2 = self.blocks[b1], self.blocks[b2]
        if b1 == b2:
            if blk1.is_text:
                blk1.text = blk1.text[:c1] + blk1.text[c2:]
                blk1.fmts = blk1.fmts[:c1] + blk1.fmts[c2:]
            return a
        tail_t = blk2.text[c2:] if blk2.is_text else ""
        tail_f = blk2.fmts[c2:] if blk2.is_text else []
        if blk1.is_text:
            blk1.text = blk1.text[:c1] + tail_t
            blk1.fmts = blk1.fmts[:c1] + tail_f
            del self.blocks[b1 + 1 : b2 + 1]
            return a
        kind = blk2.kind if blk2.is_text else "text"
        self.blocks[b1 : b2 + 1] = [Block(kind, tail_t, tail_f, indent=blk2.indent)]
        return (b1, 0)

    def insert_text(self, s: str, fmt: Fmt | None = None) -> None:
        if not s:
            return
        self._delete_selection()
        bi, ci = self.cur
        b = self.blocks[bi]
        if not b.is_text:
            self.blocks.insert(bi + 1, Block())
            bi, ci = bi + 1, 0
            b = self.blocks[bi]
        f = fmt or self._insert_fmt()
        if b.kind == "code":
            f = PLAIN
        b.text = b.text[:ci] + s + b.text[ci:]
        b.fmts = b.fmts[:ci] + [f] * len(s) + b.fmts[ci:]
        self.cur = (bi, ci + len(s))

    def _autoformat(self) -> bool:
        """Typing shortcuts: '# ' → heading, '- ' → list, '[] ' → to-do…"""
        bi, ci = self.cur
        b = self.blocks[bi]
        if self.plain or b.kind != "text":
            return False
        if b.text[:ci] == "---" and ci == 3 and len(b.text) == 3:
            b.kind, b.text, b.fmts = "divider", "", []
            self.blocks.insert(bi + 1, Block())
            self.cur = (bi + 1, 0)
            return True
        if ci < 2 or b.text[ci - 1] != " ":
            return False
        key = b.text[: ci - 1]
        kind = AUTOFORMAT.get(key)
        if not kind:
            return False
        b.text, b.fmts = b.text[ci:], b.fmts[ci:]
        b.kind = kind
        if kind in HEADINGS:
            b.indent = 0
        self.cur = (bi, 0)
        return True

    def type_char(self, ch: str) -> None:
        if self.read_only:
            return
        self._snap("type")
        prev_blank = self.cur[1] == 0 or (
            self.blocks[self.cur[0]].is_text and self.blocks[self.cur[0]].text[self.cur[1] - 1] == " ")
        self.insert_text(ch)
        if ch in " -":
            self._autoformat()
        self._changed()
        if ch in WORD_END:
            self._word_finished(self.cur[0], self.cur[1] - 1)
        bi, ci = self.cur
        b = self.blocks[bi]
        if ch == "/" and prev_blank and not self.plain and b.kind != "code":
            self.post_message(self.SlashTyped(self, bi, ci - 1))

    def split_block(self) -> None:
        self._snap()
        self._delete_selection()
        bi, ci = self.cur
        b = self.blocks[bi]
        if not b.is_text:
            self.blocks.insert(bi + 1, Block(indent=b.indent))
            self.cur = (bi + 1, 0)
            return self._changed()
        if not b.text and b.kind in LIST_KINDS + ("quote", "callout"):
            if b.indent > 0:
                b.indent -= 1
            else:
                b.kind, b.checked = "text", False
            return self._changed()
        if b.kind == "code" and not b.text and bi > 0 and self.blocks[bi - 1].kind == "code" and (
                bi + 1 >= len(self.blocks) or self.blocks[bi + 1].kind != "code"):
            b.kind = "text"
            return self._changed()
        keep = b.kind in LIST_KINDS or b.kind == "code"
        new_kind = b.kind if keep else "text"
        if ci == 0 and b.text:
            self.blocks.insert(bi, Block(new_kind, indent=b.indent if b.kind not in HEADINGS else 0))
            self.cur = (bi + 1, 0)
            return self._changed()
        tail_t, tail_f = b.text[ci:], b.fmts[ci:]
        b.text, b.fmts = b.text[:ci], b.fmts[:ci]
        nb = Block(new_kind, tail_t, tail_f, indent=0 if b.kind in HEADINGS else b.indent)
        self.blocks.insert(bi + 1, nb)
        self.cur = (bi + 1, 0)
        self._changed()

    def backspace(self, word: bool = False) -> None:
        self._snap("del")
        if self._delete_selection():
            return self._changed()
        bi, ci = self.cur
        b = self.blocks[bi]
        if not b.is_text:
            del self.blocks[bi]
            if not self.blocks:
                self.blocks = [Block()]
            if bi > 0:
                prev = self.blocks[bi - 1]
                self.cur = (bi - 1, len(prev.text) if prev.is_text else 0)
            else:
                self.cur = (0, 0)
            return self._changed()
        if ci > 0:
            start = ci - 1
            if word:
                m = re.search(r"(\w+\s*|[^\w\s]+\s*|\s+)$", b.text[:ci])
                start = m.start() if m else ci - 1
            b.text = b.text[:start] + b.text[ci:]
            b.fmts = b.fmts[:start] + b.fmts[ci:]
            self.cur = (bi, start)
            return self._changed()
        if b.kind != "text":
            b.kind, b.checked = "text", False
            return self._changed()
        if b.indent > 0:
            b.indent -= 1
            return self._changed()
        if bi == 0:
            return
        prev = self.blocks[bi - 1]
        if not prev.is_text:
            del self.blocks[bi - 1]
            self.cur = (bi - 1, 0)
            return self._changed()
        pos = len(prev.text)
        prev.text += b.text
        prev.fmts += b.fmts
        del self.blocks[bi]
        self.cur = (bi - 1, pos)
        self._changed()

    def delete_forward(self, word: bool = False) -> None:
        self._snap("del")
        if self._delete_selection():
            return self._changed()
        bi, ci = self.cur
        b = self.blocks[bi]
        if not b.is_text:
            del self.blocks[bi]
            return self._changed()
        if ci < len(b.text):
            end = ci + 1
            if word:
                m = re.match(r"(\s*\w+|\s*[^\w\s]+|\s+)", b.text[ci:])
                end = ci + (m.end() if m else 1)
            b.text = b.text[:ci] + b.text[end:]
            b.fmts = b.fmts[:ci] + b.fmts[end:]
            return self._changed()
        if bi + 1 < len(self.blocks):
            nxt = self.blocks[bi + 1]
            if nxt.is_text:
                b.text += nxt.text
                b.fmts += nxt.fmts
            del self.blocks[bi + 1]
            self._changed()

    # ------------------------------------------------------------ block actions
    def set_kind(self, kind: str) -> None:
        if self.read_only or self.plain:
            return
        self._snap()
        targets = [i for i in self.selected_blocks() if self.blocks[i].is_text]
        toggle_off = all(self.blocks[i].kind == kind for i in targets) and kind != "text"
        for i in targets:
            blk = self.blocks[i]
            blk.kind = "text" if toggle_off else kind
            if blk.kind in HEADINGS:
                blk.indent = 0
            if blk.kind != "todo":
                blk.checked = False
            if blk.kind == "code":
                blk.fmts = [PLAIN] * len(blk.text)
        self._changed()

    def action_kind(self, kind: str) -> None:
        self.set_kind(kind)

    def action_toggle_todo(self) -> None:
        if self.read_only or self.plain:
            return
        self._snap()
        for i in self.selected_blocks():
            blk = self.blocks[i]
            if blk.kind == "todo":
                blk.checked = not blk.checked
            elif blk.is_text:
                blk.kind = "todo"
        self._changed()

    def toggle_checked(self, bi: int) -> None:
        self._snap()
        self.blocks[bi].checked = not self.blocks[bi].checked
        self._changed()

    def action_duplicate(self) -> None:
        if self.read_only:
            return
        self._snap()
        rng = self.selected_blocks()
        copies = [self.blocks[i].copy() for i in rng]
        self.blocks[rng.stop:rng.stop] = copies
        self.cur = (self.cur[0] + len(copies), self.cur[1])
        self.anchor = None
        self._changed()

    def action_delete_block(self) -> None:
        if self.read_only:
            return
        self._snap()
        rng = self.selected_blocks()
        del self.blocks[rng.start:rng.stop]
        self.cur = (min(rng.start, len(self.blocks) - 1) if self.blocks else 0, 0)
        self.anchor = None
        self._changed()

    def action_move_block(self, delta: int) -> None:
        if self.read_only:
            return
        rng = self.selected_blocks()
        if (delta < 0 and rng.start == 0) or (delta > 0 and rng.stop >= len(self.blocks)):
            return
        self._snap()
        chunk = self.blocks[rng.start:rng.stop]
        del self.blocks[rng.start:rng.stop]
        at = rng.start + delta
        self.blocks[at:at] = chunk
        self.cur = (self.cur[0] + delta, self.cur[1])
        if self.anchor:
            self.anchor = (self.anchor[0] + delta, self.anchor[1])
        self._changed()

    def indent(self, delta: int) -> None:
        if self.read_only or self.plain:
            return
        self._snap()
        for i in self.selected_blocks():
            blk = self.blocks[i]
            if blk.kind not in HEADINGS:
                blk.indent = max(0, min(8, blk.indent + delta))
        self._changed()

    def insert_blocks_after(self, new: list[Block]) -> None:
        self._snap()
        bi = self.cur[0]
        b = self.blocks[bi]
        if b.is_text and not b.text and b.kind == "text":
            self.blocks[bi:bi + 1] = new
            last = bi + len(new) - 1
        else:
            self.blocks[bi + 1:bi + 1] = new
            last = bi + len(new)
        if last + 1 >= len(self.blocks) or not self.blocks[last + 1].is_text:
            self.blocks.insert(last + 1, Block())
        self.cur = (last + 1, 0)
        self.anchor = None
        self._changed()

    def insert_image(self, src: str, alt: str = "") -> None:
        self.insert_blocks_after([Block("image", alt, [PLAIN] * len(alt), src=src)])

    def insert_divider(self) -> None:
        self.insert_blocks_after([Block("divider")])

    # ------------------------------------------------------------ formatting
    def apply(self, **changes) -> None:
        """Set formatting on the selection (or on what you type next)."""
        if self.read_only:
            return
        if self.plain:
            self.app.notify("Plain .txt files can't keep styles — use Save as… and pick .md.",
                            severity="warning")
            return
        if self.selection() is None:
            self.typing_fmt = replace(self._insert_fmt(), **changes)
            self.refresh()
            self.post_message(self.CursorMoved(self))
            return
        self._snap()
        for blk, i in self._iter_selected_chars():
            if blk.kind != "code":
                blk.fmts[i] = replace(blk.fmts[i], **changes)
        self._changed()

    def action_toggle(self, attr: str) -> None:
        if self.selection() is None:
            on = getattr(self._insert_fmt(), attr)
        else:
            chars = [blk.fmts[i] for blk, i in self._iter_selected_chars() if blk.text[i] != " "]
            on = bool(chars) and all(getattr(f, attr) for f in chars)
        self.apply(**{attr: not on})

    def action_highlight(self) -> None:
        from .doc import HIGHLIGHT
        cur = self.current_fmt()
        self.apply(bg=None if cur.bg else HIGHLIGHT)

    def set_weight(self, weight: str) -> None:
        self.apply(bold=weight == "bold", light=weight == "light")

    def clear_format(self) -> None:
        if self.selection() is None:
            self.typing_fmt = PLAIN
            self.refresh()
            self.post_message(self.CursorMoved(self))
            return
        self._snap()
        for blk, i in self._iter_selected_chars():
            blk.fmts[i] = PLAIN
        self._changed()

    def set_link(self, url: str | None) -> None:
        if self.selection() is None:
            if not url:
                return
            self._snap()
            self.insert_text(url, replace(self._insert_fmt(), link=url))
            self.typing_fmt = None
            return self._changed()
        self.apply(link=url or None)

    def link_at_cursor(self) -> str | None:
        bi, ci = self.cur
        b = self.blocks[bi]
        if b.is_text and b.text:
            for i in (ci, ci - 1):
                if 0 <= i < len(b.text) and b.fmts[i].link:
                    return b.fmts[i].link
        return None

    # ------------------------------------------------------------ clipboard
    def _fragment(self, a: Pos, b: Pos) -> list[Block]:
        (b1, c1), (b2, c2) = a, b
        out = []
        for bi in range(b1, b2 + 1):
            blk = self.blocks[bi].copy()
            if blk.is_text:
                s = c1 if bi == b1 else 0
                e = c2 if bi == b2 else len(blk.text)
                if bi == b2 and bi > b1 and c2 == 0:
                    continue
                blk.text, blk.fmts = blk.text[s:e], blk.fmts[s:e]
            elif bi == b2 and bi > b1:
                continue
            out.append(blk)
        return out

    def action_copy(self) -> None:
        sel = self.selection()
        if sel is None:
            b = self.blocks[self.cur[0]]
            frag = [b.copy()]
        else:
            frag = self._fragment(*sel)
        text = plain_text(frag) if sel else plain_text(frag) + "\n"
        self._clip_plain, self._clip_blocks = text, [x.copy() for x in frag]
        self.app.copy_to_clipboard(text)
        system_copy(text)
        self.app.notify("Copied", timeout=1)

    def action_cut(self) -> None:
        if self.read_only:
            return
        self.action_copy()
        self._snap()
        if self.selection() is None:
            bi = self.cur[0]
            del self.blocks[bi]
            self.cur = (min(bi, len(self.blocks) - 1) if self.blocks else 0, 0)
        else:
            self._delete_selection()
        self._changed()

    def action_paste(self) -> None:
        if self.read_only:
            return
        result = system_paste()
        if result and result[0].startswith("image:"):
            self.post_message(self.ImageData(self, result[1], result[0].split(":")[1]))  # type: ignore[arg-type]
            return
        text = result[1] if result else self.app.clipboard
        self.paste_text(text if isinstance(text, str) else "")

    def paste_text(self, text: str) -> None:
        if not text:
            return
        if paths := image_paths_in(text):
            self.post_message(self.ImageFiles(self, paths))
            return
        self._snap()
        norm = lambda s: s.replace("\r\n", "\n").rstrip("\n")  # noqa: E731
        if self._clip_blocks and norm(text) == norm(self._clip_plain):
            frag = [b.copy() for b in self._clip_blocks]
            if self._clip_plain.endswith("\n") and self.selection() is None:
                # whole block copied without selection → paste as new block below
                bi = self.cur[0]
                self.blocks[bi + 1:bi + 1] = frag
                self.cur = (bi + len(frag), len(frag[-1].text) if frag[-1].is_text else 0)
                return self._changed()
        elif "\n" not in text.strip("\n"):
            self.insert_text(text.strip("\n"))
            return self._changed()
        else:
            frag = parse_doc(text, plain=self.plain)
        self._paste_fragment(frag)
        self._changed()

    def _paste_fragment(self, frag: list[Block]) -> None:
        self._delete_selection()
        if not frag:
            return
        if len(frag) == 1 and frag[0].is_text:
            bi, ci = self.cur
            b = self.blocks[bi]
            if b.is_text and frag[0].text:
                b.text = b.text[:ci] + frag[0].text + b.text[ci:]
                b.fmts = b.fmts[:ci] + frag[0].fmts + b.fmts[ci:]
                self.cur = (bi, ci + len(frag[0].text))
            return
        bi, ci = self.cur
        b = self.blocks[bi]
        if not b.is_text:
            self.blocks[bi + 1:bi + 1] = frag
            last = bi + len(frag)
            lb = self.blocks[last]
            self.cur = (last, len(lb.text) if lb.is_text else 0)
            return
        tail_t, tail_f = b.text[ci:], b.fmts[ci:]
        b.text, b.fmts = b.text[:ci], b.fmts[:ci]
        rest = frag
        if frag[0].is_text:
            b.text += frag[0].text
            b.fmts += frag[0].fmts
            if not b.text[: ci] and b.kind == "text":
                b.kind, b.indent, b.checked = frag[0].kind, frag[0].indent, frag[0].checked
            rest = frag[1:]
        self.blocks[bi + 1:bi + 1] = rest
        last = bi + len(rest)
        lb = self.blocks[last]
        if lb.is_text:
            end = len(lb.text)
            lb.text += tail_t
            lb.fmts += tail_f
            self.cur = (last, end)
        else:
            self.blocks.insert(last + 1, Block("text", tail_t, tail_f))
            self.cur = (last + 1, 0)

    def action_select_all(self) -> None:
        self.anchor = (0, 0)
        lb = self.blocks[-1]
        self.cur = (len(self.blocks) - 1, len(lb.text) if lb.is_text else 0)
        self.refresh()
        self.post_message(self.CursorMoved(self))

    # ------------------------------------------------------------ find
    def _offsets(self):
        for bi, b in enumerate(self.blocks):
            if b.is_text:
                yield bi, b.text.lower()

    def find(self, needle: str) -> bool:
        if not needle:
            return False
        n = needle.lower()
        start = self.selection()[1] if self.selection() else self.cur
        hits = [(bi, i) for bi, t in self._offsets() for i in [m.start() for m in re.finditer(re.escape(n), t)]]
        if not hits:
            return False
        nxt = next((h for h in hits if h >= start), hits[0])
        self.anchor = nxt
        self.cur = (nxt[0], nxt[1] + len(needle))
        self._moved()
        return True

    def replace_selection(self, text: str) -> None:
        sel = self.selection()
        if sel is None or sel[0][0] != sel[1][0]:
            return
        self._snap()
        b = self.blocks[sel[0][0]]
        f = b.fmts[sel[0][1]] if sel[0][1] < len(b.fmts) else PLAIN
        self._delete_selection()
        self.insert_text(text, f)
        self._changed()

    def replace_all(self, needle: str, repl: str) -> int:
        if not needle:
            return 0
        self._snap()
        count = 0
        pat = re.compile(re.escape(needle), re.IGNORECASE)
        for b in self.blocks:
            if not b.is_text:
                continue
            new_t, new_f, pos = "", [], 0
            for m in pat.finditer(b.text):
                new_t += b.text[pos:m.start()] + repl
                new_f += b.fmts[pos:m.start()] + [b.fmts[m.start()]] * len(repl)
                pos = m.end()
                count += 1
            if pos:
                b.text, b.fmts = new_t + b.text[pos:], new_f + b.fmts[pos:]
        self.anchor = None
        self._changed()
        return count

    # ------------------------------------------------------------ navigation
    def _move_to(self, pos: Pos, extend: bool, keep_pref: bool = False) -> None:
        if extend:
            if self.anchor is None:
                self.anchor = self.cur
        else:
            self.anchor = None
        self.cur = pos
        self._moved(keep_pref=keep_pref)

    def _left_of(self, pos: Pos, word: bool = False) -> Pos:
        bi, ci = pos
        b = self.blocks[bi]
        if b.is_text and ci > 0:
            if word:
                m = re.search(r"(\w+\W*|\W+)$", b.text[:ci])
                return (bi, m.start() if m else 0)
            return (bi, ci - 1)
        if bi == 0:
            return pos
        p = self.blocks[bi - 1]
        return (bi - 1, len(p.text) if p.is_text else 0)

    def _right_of(self, pos: Pos, word: bool = False) -> Pos:
        bi, ci = pos
        b = self.blocks[bi]
        if b.is_text and ci < len(b.text):
            if word:
                m = re.match(r"(\W*\w+|\W+)", b.text[ci:])
                return (bi, ci + (m.end() if m else 1))
            return (bi, ci + 1)
        if bi + 1 >= len(self.blocks):
            return pos
        return (bi + 1, 0)

    def _vertical(self, delta: int, extend: bool) -> None:
        if not self._rows:
            return
        r = self._cursor_row()
        x = self._pref_x if self._pref_x is not None else self._cursor_x()
        bi = self.cur[0]
        t = r + delta
        while 0 <= t < len(self._rows) and (self._rows[t].kind == "gap" or (
                self._rows[t].bi == bi and not self.blocks[bi].is_text)):
            t += delta
        if t < 0:
            return self._move_to((0, 0), extend)
        if t >= len(self._rows):
            lb = self.blocks[-1]
            return self._move_to((len(self.blocks) - 1, len(lb.text) if lb.is_text else 0), extend)
        row = self._rows[t]
        if row.kind == "big" and delta < 0:
            row = self._rows[self._first_row[row.bi]]
        pos = (row.bi, self._ci_at(row, x))
        self._pref_x = x
        self._move_to(pos, extend, keep_pref=True)

    def _home_end(self, end: bool, extend: bool) -> None:
        r = self._cursor_row()
        row = self._rows[r] if self._rows else None
        bi = self.cur[0]
        b = self.blocks[bi]
        if row is None or row.kind != "text":
            return self._move_to((bi, len(b.text) if (end and b.is_text) else 0), extend)
        if end:
            ci = row.end if row.last else max(row.start, row.end - 1)
        else:
            ci = row.start
        self._move_to((bi, ci), extend)

    async def _on_key(self, event: events.Key) -> None:
        key = event.key
        handled = True
        shift = key.startswith("shift+") or "+shift+" in key
        base = key.replace("shift+", "")
        if self.read_only:
            nav = {"up": -1, "down": 1, "pageup": -(self.size.height - 2), "pagedown": self.size.height - 2,
                   "space": self.size.height - 2}
            if base in nav:
                self.glide_by(nav[base], duration=0.1 if abs(nav[base]) == 1 else 0.2)
            elif base in ("home", "ctrl+home"):
                self.glide_to(0, duration=0.25)
            elif base in ("end", "ctrl+end"):
                self.glide_to(self.max_scroll_y, duration=0.25)
            else:
                handled = False
        elif base == "left":
            sel = self.selection()
            if sel and not shift:
                self._move_to(sel[0], False)
            else:
                self._move_to(self._left_of(self.cur), shift)
        elif base == "right":
            sel = self.selection()
            if sel and not shift:
                self._move_to(sel[1], False)
            else:
                self._move_to(self._right_of(self.cur), shift)
        elif base == "ctrl+left":
            self._move_to(self._left_of(self.cur, word=True), shift)
        elif base == "ctrl+right":
            self._move_to(self._right_of(self.cur, word=True), shift)
        elif base == "up":
            self._vertical(-1, shift)
        elif base == "down":
            self._vertical(1, shift)
        elif base == "pageup":
            self._vertical(-(self.size.height - 2), shift)
        elif base == "pagedown":
            self._vertical(self.size.height - 2, shift)
        elif base == "home":
            self._home_end(False, shift)
        elif base == "end":
            self._home_end(True, shift)
        elif base == "ctrl+home":
            self._move_to((0, 0), shift)
        elif base == "ctrl+end":
            lb = self.blocks[-1]
            self._move_to((len(self.blocks) - 1, len(lb.text) if lb.is_text else 0), shift)
        elif key in ("enter", "shift+enter"):
            bi, ci = self.cur
            self._word_finished(bi, ci)
            self.split_block()
        elif key == "backspace":
            self.backspace()
        elif key in ("ctrl+backspace", "alt+backspace"):
            self.backspace(word=True)
        elif key == "delete":
            self.delete_forward()
        elif key == "ctrl+delete":
            self.delete_forward(word=True)
        elif key == "tab":
            self.indent(1)
        elif key == "shift+tab":
            self.indent(-1)
        elif key == "escape":
            if self.anchor is not None:
                self.anchor = None
                self.refresh()
            else:
                handled = False
        elif event.is_printable and event.character:
            self.type_char(event.character)
        else:
            handled = False
        if handled:
            event.stop()
            event.prevent_default()

    async def _on_paste(self, event: events.Paste) -> None:
        event.stop()
        event.prevent_default()
        if not self.read_only:
            self.paste_text(event.text)

    # ------------------------------------------------------------ mouse
    def _event_pos(self, event) -> tuple[int, int]:
        return event.y + int(self.scroll_offset.y), event.x

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button == 3 and not self.read_only:
            y, x = self._event_pos(event)
            if 0 <= y < len(self._rows):
                bi, ci = self._pos_at(y, x)
                hit = self.word_at(bi, ci)
                if hit and self.spellcheck and not speller().known(hit[1]):
                    self.post_message(self.SpellMenu(self, bi, hit[0], hit[1], event.screen_offset))
            return
        if event.button != 1:
            return
        self.focus()
        y, x = self._event_pos(event)
        if not self._rows:
            return
        if 0 <= y < len(self._rows):
            row = self._rows[y]
            b = self.blocks[row.bi]
            col0 = self._left + b.indent * 3
            if b.kind == "todo" and row.first and col0 <= x < col0 + 2:
                self.toggle_checked(row.bi)
                return
        pos = self._pos_at(y, x)
        b = self.blocks[pos[0]]
        link = b.fmts[pos[1]].link if b.is_text and pos[1] < len(b.text) else None
        if link and (self.read_only or event.ctrl):
            self.post_message(self.OpenLink(link))
            return
        if self.read_only:
            return
        if event.shift:
            if self.anchor is None:
                self.anchor = self.cur
            self.cur = pos
        else:
            self.anchor = pos
            self.cur = pos
        self._dragging = True
        self.capture_mouse()
        self._moved()

    def on_mouse_move(self, event: events.MouseMove) -> None:
        if not self._dragging:
            return
        y, x = self._event_pos(event)
        pos = self._pos_at(y, x)
        if pos != self.cur:
            self.cur = pos
            self._moved()
            if event.y < 1:
                self.glide_by(-1, duration=0.08)
            elif event.y >= self.size.height - 1:
                self.glide_by(1, duration=0.08)

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if self._dragging:
            self._dragging = False
            self.release_mouse()
            if self.anchor == self.cur:
                self.anchor = None
                self.refresh()

    def on_click(self, event: events.Click) -> None:
        if self.read_only:
            if event.chain >= 2:
                y, x = self._event_pos(event)
                self.cur = self._pos_at(y, x)
                self.post_message(self.EditRequested(self))
            return
        bi, ci = self.cur
        b = self.blocks[bi]
        if not b.is_text:
            return
        if event.chain == 2:
            for m in re.finditer(r"\w+|[^\w\s]+|\s+", b.text):
                if m.start() <= ci <= m.end():
                    self.anchor, self.cur = (bi, m.start()), (bi, m.end())
                    break
            self._moved()
        elif event.chain >= 3:
            self.anchor, self.cur = (bi, 0), (bi, len(b.text))
            self._moved()

    # ------------------------------------------------------------ spelling
    @staticmethod
    def _checkable(b: Block) -> bool:
        return b.is_text and b.kind != "code"

    def word_at(self, bi: int, ci: int) -> tuple[int, str] | None:
        """(start, word) of the word under/just before a position."""
        if not (0 <= bi < len(self.blocks)) or not self.blocks[bi].is_text:
            return None
        for m in WORD_RE.finditer(self.blocks[bi].text):
            if m.start() <= ci <= m.end():
                return m.start(), m.group()
        return None

    def _misspelled_chars(self, bi: int, b: Block, cursor_ci: int) -> set[int]:
        if not self.spellcheck or self.read_only or not self._checkable(b) or not b.text:
            return set()
        sp = speller()
        if not sp.ready:
            return set()
        spans = self._spell_spans.get(b.text)
        if spans is None:
            self._queue_spell(b.text)
            return set()
        out: set[int] = set()
        for a, z in spans:
            if a <= cursor_ci <= z:
                continue  # still typing this word
            if any(b.fmts[i].code or b.fmts[i].link for i in range(a, z)):
                continue
            out.update(range(a, z))
        return out

    def _queue_spell(self, text: str) -> None:
        self._spell_queue.add(text)
        if not self._spell_busy:
            self._spell_busy = True
            self.run_worker(self._spell_worker, thread=True, group="spell", exit_on_error=False)

    def _spell_worker(self) -> None:
        sp = speller()
        try:
            while self._spell_queue:
                batch = list(self._spell_queue)
                self._spell_queue.clear()
                found = {t: sp.misspelled(t) for t in batch}
                self.app.call_from_thread(self._spell_done, found)
        finally:
            self._spell_busy = False

    def _spell_done(self, found: dict) -> None:
        if len(self._spell_spans) > 4000:
            self._spell_spans.clear()
        self._spell_spans.update(found)
        self.refresh()

    def spell_reset(self) -> None:
        self._spell_spans.clear()
        self.refresh()

    def _word_finished(self, bi: int, end: int) -> None:
        """A word ends at (bi, end): fix it if it's an obvious typo."""
        if not self.autocorrect or self.read_only or not speller().ready:
            return
        b = self.blocks[bi]
        if not self._checkable(b) or end <= 0:
            return
        hit = self.word_at(bi, end)
        if hit is None or hit[0] + len(hit[1]) != end:
            return
        start, word = hit
        if any(b.fmts[i].code or b.fmts[i].link for i in range(start, end)):
            return
        if "/" in b.text[max(0, start - 8):start] or "@" in b.text[max(0, start - 1):start]:
            return  # part of a link or an e-mail address
        context = b.text

        def work() -> None:
            fix = speller().correction(word, context)
            if fix:
                self.app.call_from_thread(self.apply_fix, bi, start, word, fix)

        self.run_worker(work, thread=True, group="autocorrect", exit_on_error=False)

    def apply_fix(self, bi: int, start: int, word: str, fix: str, *, auto: bool = True) -> None:
        """Replace `word` at (bi, start) with `fix`, if the text didn't change meanwhile."""
        if not (0 <= bi < len(self.blocks)):
            return
        b = self.blocks[bi]
        end = start + len(word)
        if not b.is_text or b.text[start:end] != word:
            return
        if auto and self.cur[0] == bi and start <= self.cur[1] < end:
            return  # you went back into the word
        self._snap()
        f = b.fmts[start]
        b.text = b.text[:start] + fix + b.text[end:]
        b.fmts = b.fmts[:start] + [f] * len(fix) + b.fmts[end:]
        delta = len(fix) - len(word)

        def shift(p):
            if p is not None and p[0] == bi and p[1] >= end:
                return (bi, p[1] + delta)
            return p

        self.cur = shift(self.cur)
        self.anchor = shift(self.anchor)
        self._changed()
        self._last_fix = (word, self.version) if auto else None

    # ------------------------------------------------------------ info
    @property
    def word_count(self) -> int:
        return sum(len(b.text.split()) for b in self.blocks if b.is_text)

    def cursor_screen_offset_(self) -> Offset:
        r = self._cursor_row()
        y = r - int(self.scroll_offset.y)
        if not self._rows:
            return self.region.offset
        x = self._text_col(self._rows[r]) + self._cursor_x()
        return Offset(self.region.x + x, self.region.y + y)

    def theme_changed(self) -> None:
        self.big.clear()
        self.relayout()

    def today(self) -> str:
        return date.today().strftime("%A, %B %d, %Y")

    def slash_apply(self, choice: str, bi: int, ci: int) -> bool:
        """Apply a slash-menu choice. Returns False for ones the app handles."""
        b = self.blocks[bi]
        if b.is_text and ci < len(b.text) and b.text[ci] == "/":
            b.text, b.fmts = b.text[:ci] + b.text[ci + 1:], b.fmts[:ci] + b.fmts[ci + 1:]
            self.cur = (bi, ci)
        kinds = ("text", "h1", "h2", "h3", "bullet", "number", "todo", "quote", "callout", "code")
        if choice in kinds:
            self.anchor = None
            self.set_kind(choice) if self.blocks[bi].kind != choice else self._changed()
        elif choice == "divider":
            if not self.blocks[bi].text:
                self._snap()
                self.blocks[bi] = Block("divider")
                self.blocks.insert(bi + 1, Block())
                self.cur = (bi + 1, 0)
                self._changed()
            else:
                self.insert_divider()
        elif choice == "date":
            self._snap()
            self.insert_text(self.today())
            self._changed()
        else:
            self._changed()
            return False
        return True


def new_page_blocks() -> list[Block]:
    return [Block("h1"), Block()]


def fresh_text(text: str) -> list[Block]:
    return [text_block(t) for t in text.split("\n")]
