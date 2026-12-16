"""Build a Textual theme from the terminal's own colors (kitty config), so Notter
looks like the rest of your terminal and keeps its transparency."""

from __future__ import annotations

import glob
import os
import re
import subprocess
from pathlib import Path

from textual.color import Color
from textual.theme import Theme

KITTY_DIR = Path(os.environ.get("KITTY_CONFIG_DIRECTORY", Path.home() / ".config" / "kitty"))
THEME_NAME = "terminal"


def _read_conf(path: Path, seen: set[Path], out: dict[str, str]) -> None:
    try:
        path = path.resolve()
        if path in seen or not path.is_file():
            return
        seen.add(path)
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        key = parts[0]
        value = parts[1].strip() if len(parts) > 1 else ""
        if key in ("include", "globinclude"):
            pattern = os.path.expandvars(os.path.expanduser(value))
            if not os.path.isabs(pattern):
                pattern = str(path.parent / pattern)
            for match in sorted(glob.glob(pattern)):
                _read_conf(Path(match), seen, out)
        else:
            out[key] = value


def kitty_settings() -> dict[str, str]:
    out: dict[str, str] = {}
    _read_conf(KITTY_DIR / "kitty.conf", set(), out)
    return out


def theme_files() -> list[Path]:
    """Files whose changes should refresh the theme (live wallpaper themes)."""
    return [p for p in KITTY_DIR.glob("*.conf") if p.is_file()]


def kitty_font_family() -> str | None:
    fam = kitty_settings().get("font_family", "").strip()
    if not fam or fam == "monospace":
        try:
            fam = subprocess.run(["fc-match", "-f", "%{family[0]}", "monospace"],
                                 capture_output=True, text=True, timeout=2).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return None
    fam = re.sub(r"^family=", "", fam).strip("\"'")
    return fam or None


def _color(value: str | None) -> Color | None:
    if not value:
        return None
    try:
        return Color.parse(value)
    except Exception:
        return None


def build_theme() -> Theme | None:
    s = kitty_settings()
    bg = _color(s.get("background"))
    fg = _color(s.get("foreground"))
    if bg is None or fg is None:
        return None
    pal = {i: _color(s.get(f"color{i}")) for i in range(16)}

    def pick(*idx: int, fallback: Color) -> str:
        for i in idx:
            c = pal.get(i)
            # skip colors that are (almost) the background
            if c is not None and abs(c.brightness - bg.brightness) > 0.12:
                return c.hex
        return fallback.hex

    dark = bg.brightness < 0.5
    lift = 0.07 if dark else -0.06
    surface = bg.lighten(lift) if dark else bg.darken(-lift)
    panel = bg.lighten(lift * 2) if dark else bg.darken(-lift * 2)
    selection = _color(s.get("selection_background")) or panel
    return Theme(
        name=THEME_NAME,
        primary=pick(4, 12, 6, fallback=fg),
        secondary=pick(6, 14, 4, fallback=fg),
        accent=pick(5, 13, 3, fallback=fg),
        warning=pick(3, 11, fallback=fg),
        error=pick(1, 9, fallback=fg),
        success=pick(2, 10, fallback=fg),
        foreground=fg.hex,
        background=bg.hex,
        surface=surface.hex,
        panel=panel.hex,
        dark=dark,
        variables={
            "block-cursor-background": (_color(s.get("cursor")) or fg).hex,
            "block-cursor-foreground": (_color(s.get("cursor_text_color")) or bg).hex,
            "input-selection-background": selection.hex + " 50%",
            "screen-selection-background": selection.hex + " 50%",
        },
    )


def is_transparent() -> bool:
    try:
        return float(kitty_settings().get("background_opacity", "1")) < 1
    except ValueError:
        return False
