#!/usr/bin/env bash
# Notter installer for Arch Linux (and Arch-based distros).
#
#   ./install.sh              install or update (from this folder, or from GitHub)
#   ./install.sh --uninstall  remove Notter (your notes in ~/Notes are kept)
#
# One-line install:
#   curl -fsSL https://raw.githubusercontent.com/ZM-Omar/notter/main/install.sh | bash
set -euo pipefail

REPO="https://github.com/ZM-Omar/notter"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"

say()  { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m==>\033[0m %s\n' "$*"; }

if [[ "${1:-}" == "--uninstall" ]]; then
  say "Removing Notter…"
  uv tool uninstall notter 2>/dev/null || true
  rm -f "$APPS/notter.desktop"
  say "Done. Your notes in ~/Notes and settings in ~/.config/notter were left alone."
  exit 0
fi

if ! command -v pacman >/dev/null; then
  warn "This installer is made for Arch Linux. It will still try, using uv."
fi

# 1. Tools we need: uv (installs Notter in its own environment), fontconfig, iproute2.
need=()
command -v uv       >/dev/null || need+=(uv)
command -v fc-match >/dev/null || need+=(fontconfig)
command -v ip       >/dev/null || need+=(iproute2)
if ((${#need[@]})); then
  if command -v pacman >/dev/null; then
    say "Installing ${need[*]} (needs your password)…"
    sudo pacman -S --needed --noconfirm "${need[@]}"
  else
    warn "Please install: ${need[*]}"; exit 1
  fi
fi

# 2. Install Notter: from this checkout if we're in one, otherwise from GitHub.
#    (Piped through curl there is no script file, so it always comes from GitHub.)
here=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi
if [[ -n "$here" && -f "$here/pyproject.toml" ]] && grep -q 'name = "notter"' "$here/pyproject.toml"; then
  src="$here"
else
  src="git+$REPO"
fi
say "Installing Notter from $src…"
uv tool install --force --reinstall "$src"

# 3. Make sure ~/.local/bin is on PATH, and add a launcher entry.
uv tool update-shell >/dev/null 2>&1 || true
mkdir -p "$APPS"
if [[ "$src" == "$here" && -f "$here/packaging/notter.desktop" ]]; then
  cp "$here/packaging/notter.desktop" "$APPS/notter.desktop"
else
  curl -fsSL "https://raw.githubusercontent.com/ZM-Omar/notter/main/packaging/notter.desktop" \
    -o "$APPS/notter.desktop" 2>/dev/null || true
fi

# 4. Nice extras (optional).
missing=()
command -v kitty    >/dev/null || missing+=("kitty (big headings & pictures)")
command -v wl-copy  >/dev/null || command -v xclip >/dev/null || missing+=("wl-clipboard or xclip (clipboard)")
command -v localsend >/dev/null || missing+=("localsend (photos from your phone — optional on the computer)")
if ((${#missing[@]})); then
  warn "Optional, for the full experience:"
  for m in "${missing[@]}"; do echo "     - $m"; done
fi

say "Done! Run:  notter"
command -v notter >/dev/null || warn "Open a new terminal first so 'notter' is on your PATH."
