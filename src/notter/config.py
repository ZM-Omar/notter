"""Settings that persist between runs (~/.config/notter/config.json)."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "notter"
CONFIG_FILE = CONFIG_DIR / "config.json"

NOTE_EXTS = {".md", ".markdown", ".txt"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".heic", ".heif"}


@dataclass
class Settings:
    notes_dir: str = str(Path.home() / "Notes")
    theme: str = "terminal"
    full_width: bool = False
    autosave: bool = False
    default_view: str = "edit"  # edit | read
    big_headings: bool = True
    heading_font: str = ""  # "" = same as the terminal
    show_sidebar: bool = True
    animations: bool = True
    spellcheck: bool = True   # underline unknown words (Spanish + English)
    autocorrect: bool = True  # fix obvious typos when a word is finished
    phone_photos: bool = True  # appear in LocalSend as "Notter" and put received photos in the page
    device_id: str = ""
    open_tabs: list[str] = field(default_factory=list)
    active_tab: str = ""
    expanded_dirs: list[str] = field(default_factory=list)  # folders open in the sidebar
    recent_files: list[str] = field(default_factory=list)   # newest first
    cursors: dict[str, list[int]] = field(default_factory=dict)  # file -> [block, char, scroll]

    @classmethod
    def load(cls) -> "Settings":
        try:
            data = json.loads(CONFIG_FILE.read_text())
        except (OSError, ValueError):
            return cls()
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})

    def save(self) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(json.dumps(asdict(self), indent=2))

    @property
    def notes_path(self) -> Path:
        return Path(self.notes_dir).expanduser()
