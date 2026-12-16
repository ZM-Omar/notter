"""Helpers for pictures from the phone: LocalSend's folder, recent pictures, HEIC → JPEG.

The live receiving itself (Notter showing up as a LocalSend device) is in receiver.py.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

PHONE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".heic", ".heif"}
HEIC_EXTS = {".heic", ".heif"}

LOCALSEND_PREFS = [
    Path.home() / ".local/share/org.localsend.localsend_app/shared_preferences.json",
    Path.home() / ".var/app/org.localsend.localsend_app/data/org.localsend.localsend_app/shared_preferences.json",
]


def _downloads() -> Path:
    try:
        out = subprocess.run(["xdg-user-dir", "DOWNLOAD"], capture_output=True, text=True, timeout=2).stdout.strip()
        if out and Path(out).is_dir() and Path(out) != Path.home():
            return Path(out)
    except (OSError, subprocess.SubprocessError):
        pass
    return Path.home() / "Downloads"


def localsend_installed() -> bool:
    from shutil import which
    return bool(which("localsend") or which("localsend_app") or any(p.exists() for p in LOCALSEND_PREFS))


def localsend_prefs() -> dict:
    for p in LOCALSEND_PREFS:
        try:
            return json.loads(p.read_text())
        except (OSError, ValueError):
            continue
    return {}


def localsend_folder() -> Path:
    """Where LocalSend saves received files."""
    dest = localsend_prefs().get("flutter.ls_destination")
    if isinstance(dest, str) and dest and Path(dest).expanduser().is_dir():
        return Path(dest).expanduser()
    return _downloads()


def quick_save_on() -> bool:
    """LocalSend's 'Quick Save' accepts files without clicking Accept on the computer."""
    return bool(localsend_prefs().get("flutter.ls_quick_save"))


def recent_pictures(folder: Path, limit: int = 30) -> list[Path]:
    found = []
    try:
        with os.scandir(folder) as it:
            for e in it:
                if e.is_file() and Path(e.name).suffix.lower() in PHONE_EXTS and not e.name.startswith("."):
                    found.append((e.stat().st_mtime, Path(e.path)))
    except OSError:
        return []
    found.sort(reverse=True)
    return [p for _, p in found[:limit]]


def to_jpeg_if_heic(src: Path) -> tuple[bytes, str]:
    """Bytes and extension to store. iPhone HEIC photos become JPEG so every viewer shows them."""
    if src.suffix.lower() not in HEIC_EXTS:
        return src.read_bytes(), src.suffix.lstrip(".").lower()
    import io

    from PIL import Image
    import pillow_heif

    pillow_heif.register_heif_opener()
    with Image.open(src) as im:
        im = im.convert("RGB")
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=90)
    return buf.getvalue(), "jpg"
