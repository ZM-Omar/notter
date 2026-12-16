"""Real big text and pictures inside the editor.

In kitty, headings are drawn as crisp images with a real font at a bigger size
(kitty graphics protocol with Unicode placeholders, so they scroll like text).
Other terminals get bold text and half-block pictures instead.
"""

from __future__ import annotations

import functools
import re
import subprocess
from collections import OrderedDict
from pathlib import Path

from rich.console import Console
from rich.segment import Segment

from .doc import Fmt

# rows tall, font size (in cell heights)
SIZES = {"h1": (3, 2.3), "h2": (2, 1.65), "h3": (2, 1.3)}


def graphics_supported() -> bool:
    try:
        from textual_image.renderable import Image, TGPImage
        return Image is TGPImage
    except Exception:
        return False


def cell_size() -> tuple[int, int]:
    try:
        from textual_image._terminal import get_cell_size
        size = get_cell_size()
        if size.width > 0 and size.height > 0:
            return size.width, size.height
    except Exception:
        pass
    return 10, 20


@functools.lru_cache(maxsize=64)
def font_file(family: str, bold: bool, italic: bool, light: bool) -> str | None:
    style = []
    if light and not bold:
        style.append("Light")
    if bold:
        style.append("Bold")
    if italic:
        style.append("Italic")
    pattern = f"{family}:style={' '.join(style) or 'Regular'}"
    try:
        path = subprocess.run(["fc-match", "-f", "%{file}", pattern],
                              capture_output=True, text=True, timeout=2).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return path if path and Path(path).exists() else None


@functools.lru_cache(maxsize=128)
def _font(path: str | None, px: int):
    from PIL import ImageFont
    if path:
        try:
            return ImageFont.truetype(path, px)
        except OSError:
            pass
    return ImageFont.load_default(px)


def font_families() -> list[str]:
    try:
        out = subprocess.run(["fc-list", ":", "family"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    fams = {line.split(",")[0].strip() for line in out.splitlines() if line.strip()}
    return sorted(fams, key=str.lower)


def _hex_to_rgba(value: str | None, fallback: tuple, alpha: int = 255) -> tuple:
    if not value:
        return fallback
    v = value.lstrip("#")
    if len(v) == 3:
        v = "".join(c * 2 for c in v)
    try:
        return (int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16), alpha)
    except ValueError:
        return fallback


class BigText:
    """Caches rendered heading lines and pictures as Segment rows."""

    def __init__(self) -> None:
        self.cache: OrderedDict[tuple, tuple[list[list[Segment]], list[object]]] = OrderedDict()
        self.console = Console(width=400, height=200, force_terminal=True, color_system="truecolor")

    def clear(self) -> None:
        for _, (__, objs) in self.cache.items():
            for o in objs:
                try:
                    o.cleanup()  # type: ignore[attr-defined]
                except Exception:
                    pass
        self.cache.clear()

    def _remember(self, key: tuple, value: tuple) -> tuple:
        self.cache[key] = value
        self.cache.move_to_end(key)
        while len(self.cache) > 80:
            _, (__, objs) = self.cache.popitem(last=False)
            for o in objs:
                try:
                    o.cleanup()  # type: ignore[attr-defined]
                except Exception:
                    pass
        return value

    # ------------------------------------------------------------ headings
    def heading(self, text: str, fmts: list[Fmt], kind: str, max_cols: int, family: str,
                fg: str, accent: str) -> list[list[Segment]] | None:
        """Rows of segments for a big heading, or None if graphics are unavailable."""
        if not graphics_supported() or not text.strip():
            return None
        key = ("h", text, tuple(fmts), kind, max_cols, family, fg, accent)
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key][0]
        from PIL import Image, ImageDraw
        from textual_image.renderable import TGPImage

        cw, ch = cell_size()
        rows, em = SIZES[kind]
        px = max(8, int(em * ch))
        height = rows * ch
        fg_rgba = _hex_to_rgba(fg, (220, 220, 220, 255))
        accent_rgba = _hex_to_rgba(accent, fg_rgba)

        def font_for(f: Fmt):
            return _font(font_file(family, f.bold or not f.light, f.italic, f.light and not f.bold), px)

        # word-wrap by measured pixel width
        max_px = max_cols * cw
        tokens = [(m.start(), m.end()) for m in re.finditer(r"\S+\s*|\s+", text)]
        lines: list[tuple[int, int]] = []
        start, width = 0, 0.0
        for a, b in tokens:
            w = sum(font_for(fmts[i]).getlength(text[i]) for i in range(a, b))
            w_trim = sum(font_for(fmts[i]).getlength(text[i]) for i in range(a, a + len(text[a:b].rstrip())))
            if width + w_trim > max_px and a > start:
                lines.append((start, a))
                start, width = a, 0.0
            width += w
        lines.append((start, len(text)))

        out_rows: list[list[Segment]] = []
        objs: list[object] = []
        for a, b in lines:
            seg = text[a:b].rstrip()
            if not seg:
                continue
            total = sum(font_for(fmts[i]).getlength(text[i]) for i in range(a, a + len(seg)))
            cols = max(1, min(max_cols, int(-(-total // cw)) + 1))
            img = Image.new("RGBA", (cols * cw, height), (0, 0, 0, 0))
            draw = ImageDraw.Draw(img)
            x = 0.0
            base_font = font_for(Fmt())
            ascent, descent = base_font.getmetrics()
            y = (height - (ascent + descent)) // 2
            i = a
            while i < a + len(seg):
                j = i
                while j < a + len(seg) and fmts[j] == fmts[i]:
                    j += 1
                f = fmts[i]
                font = font_for(f)
                run = text[i:j]
                w = font.getlength(run)
                color = _hex_to_rgba(f.color, accent_rgba if f.link or f.code else fg_rgba,
                                     150 if f.light else 255)
                if f.light and not f.color:
                    color = (*fg_rgba[:3], 150)
                if f.bg:
                    draw.rectangle([x, y - 2, x + w, y + ascent + descent + 2],
                                   fill=_hex_to_rgba(f.bg, (0, 0, 0, 0)))
                draw.text((x, y), run, font=font, fill=color)
                thick = max(1, px // 14)
                if f.underline or f.link:
                    uy = y + ascent + max(2, descent // 3)
                    draw.rectangle([x, uy, x + w, uy + thick], fill=color)
                if f.strike:
                    sy = y + int(ascent * 0.62)
                    draw.rectangle([x, sy, x + w, sy + thick], fill=color)
                x += w
                i = j
            tgp = TGPImage(img, width=cols, height=rows)
            opts = self.console.options.update(width=cols, height=rows)
            objs.append(tgp)
            out_rows.extend(self._split(tgp.__rich_console__(self.console, opts)))
        return self._remember(key, (out_rows, objs))[0]

    # ------------------------------------------------------------ pictures
    def picture(self, path: Path, max_cols: int, max_rows: int = 24) -> list[list[Segment]] | None:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return None
        key = ("img", str(path), mtime, max_cols, max_rows)
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key][0]
        try:
            from PIL import Image as PILImage
            with PILImage.open(path) as im:
                w, h = im.size
        except Exception:
            return None
        cw, ch = cell_size()
        cols = max(4, min(max_cols, int(w / cw) or 1))
        rows = max(2, round(cols * cw * h / (w * ch)))
        if rows > max_rows:
            rows = max_rows
            cols = max(4, min(max_cols, round(rows * ch * w / (h * cw))))
        try:
            if graphics_supported():
                from textual_image.renderable import TGPImage as R
            else:
                from textual_image.renderable import HalfcellImage as R
            obj = R(str(path), width=cols, height=rows)
            opts = self.console.options.update(width=cols, height=rows)
            rows_out = self._split(obj.__rich_console__(self.console, opts))
        except Exception:
            return None
        return self._remember(key, (rows_out, [obj]))[0]

    @staticmethod
    def _split(segments) -> list[list[Segment]]:
        rows: list[list[Segment]] = [[]]
        for seg in segments:
            if not isinstance(seg, Segment):
                continue
            parts = seg.text.split("\n")
            for k, part in enumerate(parts):
                if k:
                    rows.append([])
                if part:
                    rows[-1].append(Segment(part, seg.style))
        while rows and not rows[-1]:
            rows.pop()
        return rows
