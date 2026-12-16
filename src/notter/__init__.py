"""Notter — a visual notebook for the terminal."""

import sys
from pathlib import Path

__version__ = "0.1.0"

USAGE = """Notter — a visual notebook for the terminal

usage: notter [FILE_OR_FOLDER ...]

  notter                 open your notes (~/Notes by default)
  notter todo.txt        open a file in a tab
  notter ~/Documents     browse another folder in the sidebar

Inside the app press F1 to see every shortcut.
"""


def main() -> None:
    args = sys.argv[1:]
    if any(a in ("-h", "--help") for a in args):
        print(USAGE)
        return
    if any(a in ("-V", "--version") for a in args):
        print(f"notter {__version__}")
        return
    # Ask the terminal about image support *before* the UI takes over the screen.
    try:
        import textual_image.widget  # noqa: F401
    except Exception:
        pass
    from .app import run

    run([Path(a).expanduser().resolve() for a in args])
