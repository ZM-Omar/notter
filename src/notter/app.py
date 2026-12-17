"""Notter — a visual notebook for the terminal."""

from __future__ import annotations

import dataclasses
import hashlib
import secrets
import os
import re
import shutil
import subprocess
import webbrowser
from functools import partial
from pathlib import Path
from typing import Iterable

from textual import on, work
from textual.app import App, ComposeResult, SystemCommand
from textual.binding import Binding
from textual.command import DiscoveryHit, Hit, Hits, Provider
from textual.containers import Center, Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual.theme import BUILTIN_THEMES
from textual.timer import Timer
from textual.widgets import Button, DirectoryTree, Input, Label, OptionList, Static, TabbedContent, TabPane
from textual.widgets.option_list import Option

from .config import IMAGE_EXTS, NOTE_EXTS, Settings
from .doc import COLORS, Block, parse_doc, write_doc
from .editor import RichEditor, new_page_blocks
from .phone import localsend_folder, recent_pictures, to_jpeg_if_heic
from .receiver import Receiver, local_ipv4s
from .spell import speller
from .motion import SmoothScroll, enabled as motion_on, resize_width, slide_in
from .screens import (
    SLASH_ITEMS, CommandMenu, ConfirmScreen, ContextMenu, FormatPanel, PathPicker, PromptScreen,
    SettingsScreen, ShortcutsScreen,
)
from .terminal_theme import THEME_NAME, build_theme, kitty_font_family, theme_files

RICH_EXTS = {".md", ".markdown"}

WELCOME_NOTE = """# Welcome to Notter
No codes, no Markdown. What you see is what you get. ✨
## Quick start
- [ ] Press **Ctrl+N** for a new page
- [ ] Type **/** to add headings, to-dos, lists, quotes, images…
- [ ] Select some text and press **Ctrl+T** to change its <span style="color:#62a8ea">color</span>, <span style="font-weight:300">weight</span> or size
- [ ] Press **F1** (or click **? Keys** at the top) to see every shortcut
> 💡 Forgot a shortcut? Press **Ctrl+P** and just type what you want to do.
## Text styles
**Bold**, *italic*, <u>underline</u>, ~~strikethrough~~, <span style="background-color:#5a4b1c">highlight</span>, `code` and <span style="color:#ff7369">any</span> <span style="color:#6fcf97">color</span> <span style="color:#bb87fc">you</span> <span style="color:#f2994a">like</span>.
### Sizes
Headings come in three sizes. In kitty they are drawn with a real, bigger font.
---
Paste a screenshot with **Ctrl+V**, drop an image file into the window, or press **Alt+M**.
"""


def human_name(path: Path | None) -> str:
    if path is None:
        return "Untitled"
    return path.stem if path.suffix.lower() in RICH_EXTS else path.name


class NotesTree(SmoothScroll, DirectoryTree):
    """Sidebar tree: folders + notes. Hidden files are skipped, '.md' is not shown."""

    BINDINGS = [
        Binding("f2", "app.rename", "Rename", show=False),
        Binding("delete", "app.delete", "Delete", show=False),
        Binding("escape", "app.focus_editor", "Editor", show=False),
    ]

    def filter_paths(self, paths: Iterable[Path]) -> Iterable[Path]:
        out = []
        for p in paths:
            if p.name.startswith(".") or p.name == "__pycache__":
                continue
            try:
                if p.is_dir() or p.suffix.lower() in NOTE_EXTS:
                    out.append(p)
            except OSError:
                pass
        return out

    def render_label(self, node, base_style, style):
        label = super().render_label(node, base_style, style)
        if node.data is not None and not node.allow_expand and label.plain.lower().endswith(".md"):
            label.right_crop(3)
        return label

    def on_tree_node_expanded(self, event) -> None:
        self.app.remember_session()  # type: ignore[attr-defined]

    def on_tree_node_collapsed(self, event) -> None:
        self.app.remember_session()  # type: ignore[attr-defined]

    def node_for(self, path: Path):
        """The visible (loaded) node for a path, or None."""
        def walk(node):
            for child in node.children:
                if child.data is None:
                    continue
                cp = Path(child.data.path)
                if cp == path:
                    return child
                if child.allow_expand and cp in path.parents:
                    return walk(child)
            return None
        return walk(self.root)

    async def restore_expanded(self, dirs: list[str]) -> None:
        """Re-open the folders that were open last time, parents first."""
        await self._add_to_load_queue(self.root)
        for d in sorted(dirs, key=lambda x: (x.count(os.sep), x)):
            path = Path(d)
            if not path.is_dir():
                continue
            node = self.node_for(path)
            if node is None:
                continue
            if not node.is_expanded:
                node.expand()
            await self._add_to_load_queue(node)

    def expanded_dirs(self) -> list[str]:
        out = []
        def walk(node):
            for child in node.children:
                if child.data is not None and child.allow_expand and child.is_expanded:
                    out.append(str(child.data.path))
                    walk(child)
        walk(self.root)
        return out

    def on_click(self, event) -> None:
        if event.button == 3:
            line = event.y + int(self.scroll_offset.y)
            node = self.get_node_at_line(line)
            if node is not None:
                self.move_cursor(node)
            self.app.open_context_menu(event.screen_offset)  # type: ignore[attr-defined]


class NoteView(Vertical):
    """One tab: the page editor plus a find bar."""

    def __init__(self, path: Path | None, blocks: list[Block], settings: Settings, saved: str | None) -> None:
        super().__init__(classes="note")
        self.path = path
        self.settings = settings
        self._blocks = blocks
        self.saved_text = saved
        self.mode = settings.default_view if settings.default_view in ("edit", "read") else "edit"
        self._save_timer: Timer | None = None
        self._dirty_cache: tuple[int, bool] = (-1, False)

    @property
    def is_rich(self) -> bool:
        return self.path is None or self.path.suffix.lower() in RICH_EXTS

    @property
    def base_dir(self) -> Path:
        return self.path.parent if self.path else self.settings.notes_path

    def serialize(self) -> str:
        return write_doc(self.editor.blocks, plain=not self.is_rich)

    @property
    def dirty(self) -> bool:
        found = self.query(RichEditor)
        if not found:
            return False
        ed = found.first()
        if self._dirty_cache[0] != ed.version:
            self._dirty_cache = (ed.version, self.serialize() != self.saved_text)
        return self._dirty_cache[1]

    def mark_saved(self, text: str) -> None:
        self.saved_text = text
        self._dirty_cache = (-1, False)

    def compose(self) -> ComposeResult:
        yield RichEditor(self._blocks, plain=not self.is_rich, base_dir=self.base_dir, classes="editor")
        with Horizontal(classes="findbar"):
            yield Input(placeholder="Find…", classes="find-input", compact=True)
            yield Input(placeholder="Replace with…", classes="replace-input", compact=True)
            yield Button("Next", classes="find-next", compact=True)
            yield Button("Replace", classes="replace-one", compact=True)
            yield Button("All", classes="replace-all", compact=True)
            yield Button("✕", classes="find-close", compact=True)

    @property
    def editor(self) -> RichEditor:
        return self.query_one(RichEditor)

    def on_mount(self) -> None:
        self.apply_settings()
        self.set_mode(self.mode)

    def apply_settings(self) -> None:
        ed = self.editor
        ed.narrow = not self.settings.full_width
        ed.big_headings = self.settings.big_headings
        ed.heading_font = self.settings.heading_font or kitty_font_family() or "monospace"
        if ed.spellcheck != self.settings.spellcheck:
            ed.spell_reset()
        ed.spellcheck = self.settings.spellcheck
        ed.autocorrect = self.settings.autocorrect
        ed.theme_changed()

    def set_mode(self, mode: str) -> None:
        self.mode = mode
        ed = self.editor
        ed.read_only = mode == "read"
        ed.anchor = None if mode == "read" else ed.anchor
        self.set_class(mode == "read", "reading")
        ed.relayout()
        ed.focus()

    @on(RichEditor.Changed)
    def _changed(self) -> None:
        if self.settings.autosave and self.path is not None:
            if self._save_timer:
                self._save_timer.stop()
            self._save_timer = self.set_timer(1.0, lambda: self.app.save_view(self, quiet=True))  # type: ignore[attr-defined]

    @on(RichEditor.EditRequested)
    def _edit_req(self) -> None:
        self.set_mode("edit")
        self.app.refresh_status()  # type: ignore[attr-defined]

    # ------------------------------------------------------------- find
    def open_find(self, replace: bool) -> None:
        if self.mode == "read":
            self.set_mode("edit")
        self.add_class("finding")
        self.set_class(replace, "replacing")
        inp = self.query_one(".find-input", Input)
        sel = self.editor.selected_text()
        if sel and "\n" not in sel:
            inp.value = sel
        inp.focus()

    def close_find(self) -> None:
        self.remove_class("finding")
        self.editor.focus()

    def find_next(self) -> None:
        needle = self.query_one(".find-input", Input).value
        if needle and not self.editor.find(needle):
            self.app.notify(f"“{needle}” not found", severity="warning", timeout=2)

    @on(Input.Submitted, ".find-input")
    @on(Button.Pressed, ".find-next")
    def _next(self) -> None:
        self.find_next()

    @on(Button.Pressed, ".replace-one")
    @on(Input.Submitted, ".replace-input")
    def _replace_one(self) -> None:
        needle = self.query_one(".find-input", Input).value
        ed = self.editor
        if needle and ed.selected_text().lower() == needle.lower():
            ed.replace_selection(self.query_one(".replace-input", Input).value)
        self.find_next()

    @on(Button.Pressed, ".replace-all")
    def _replace_all(self) -> None:
        needle = self.query_one(".find-input", Input).value
        count = self.editor.replace_all(needle, self.query_one(".replace-input", Input).value)
        self.app.notify(f"Replaced {count} match{'es' if count != 1 else ''}", timeout=2)

    @on(Button.Pressed, ".find-close")
    def _close_find(self) -> None:
        self.close_find()

    def on_key(self, event) -> None:
        if event.key == "escape" and self.has_class("finding"):
            event.stop()
            self.close_find()
        elif event.key == "f3":
            event.stop()
            self.find_next()


class NotesProvider(Provider):
    """Ctrl+P: search note names and the words inside them."""

    async def discover(self) -> Hits:
        app: Notter = self.app  # type: ignore[assignment]
        for path in app.all_notes()[:12]:
            yield DiscoveryHit(f"📄 {app.rel(path)}", partial(app.open_path, path), help="Open page")

    async def search(self, query: str) -> Hits:
        app: Notter = self.app  # type: ignore[assignment]
        matcher = self.matcher(query)
        q = query.lower().strip()
        content_hits = 0
        for path in app.all_notes():
            rel = app.rel(path)
            score = matcher.match(rel)
            if score > 0:
                yield Hit(score, matcher.highlight(f"📄 {rel}"), partial(app.open_path, path), help="Open page")
            elif len(q) >= 3 and content_hits < 25:
                try:
                    blocks = parse_doc(path.read_text(errors="replace"), plain=path.suffix.lower() not in RICH_EXTS)
                except OSError:
                    continue
                for i, b in enumerate(blocks):
                    if q in b.text.lower():
                        content_hits += 1
                        yield Hit(0.4, f"🔎 {rel}: {b.text.strip()[:70]}", partial(app.open_path, path, i),
                                  help="Found inside the page")
                        break


class Notter(App):
    CSS_PATH = "app.tcss"
    TITLE = "Notter"
    ESCAPE_TO_MINIMIZE = False
    COMMANDS = App.COMMANDS | {NotesProvider}
    COMMAND_PALETTE_BINDING = "ctrl+p"

    BINDINGS = [
        Binding("ctrl+n", "new_note", "New page", priority=True),
        Binding("ctrl+o", "open_file", "Open", priority=True),
        Binding("ctrl+s", "save", "Save", priority=True),
        Binding("ctrl+shift+s,f12", "save_as", "Save as", priority=True),
        Binding("ctrl+w", "close_tab", "Close tab", priority=True),
        Binding("ctrl+shift+t", "reopen_tab", "Reopen tab", priority=True),
        Binding("alt+n", "new_folder", "New folder", priority=True),
        Binding("ctrl+q", "quit_app", "Quit", priority=True),
        Binding("ctrl+r", "toggle_mode", "Read/Edit", priority=True),
        Binding("ctrl+backslash", "toggle_sidebar", "Sidebar", priority=True),
        Binding("ctrl+f", "find(False)", "Find", priority=True),
        Binding("ctrl+h", "find(True)", "Replace", priority=True),
        Binding("ctrl+t", "style_menu", "Styles", priority=True),
        Binding("ctrl+k", "link", "Link", priority=True),
        Binding("alt+m,ctrl+shift+i", "insert_image", "Image", priority=True),
        Binding("alt+p", "phone_photo", "Photo from phone", priority=True),
        Binding("ctrl+comma,f10", "settings", "Settings", priority=True),
        Binding("f1", "shortcuts", "Shortcuts", priority=True),
        Binding("ctrl+shift+e,alt+e", "focus_sidebar", "Sidebar", priority=True),
        Binding("ctrl+tab,ctrl+pagedown", "next_tab(1)", "Next tab", priority=True),
        Binding("ctrl+shift+tab,ctrl+pageup", "next_tab(-1)", "Prev tab", priority=True),
        *[Binding(f"alt+{i}", f"goto_tab({i})", show=False, priority=True) for i in range(1, 10)],
    ]

    APP_ACTIONS = {
        "new_note", "open_file", "save", "save_as", "close_tab", "reopen_tab", "new_folder",
        "toggle_mode", "toggle_sidebar", "find", "style_menu", "link", "insert_image", "phone_photo", "settings",
        "shortcuts", "focus_sidebar", "next_tab", "goto_tab", "quit_app",
    }

    def __init__(self, paths: list[Path] | None = None) -> None:
        super().__init__()
        self.settings = Settings.load()
        self._last_tab: str | None = None
        self.cli_paths = paths or []
        self._tab_counter = 0
        self.closed: list[Path] = []
        self._theme_stamp: tuple = ()
        self._switching_theme = False

    # ------------------------------------------------------------ layout
    def compose(self) -> ComposeResult:
        with Horizontal(id="topbar"):
            yield Button("☰", id="btn-sidebar", compact=True, tooltip="Show/hide sidebar (Ctrl+\\)")
            yield Label("✎ Notter", id="brand")
            yield Label("", id="crumb")
            yield Button("+ New", id="btn-new", compact=True, tooltip="New page (Ctrl+N)")
            yield Button("Save", id="btn-save", compact=True, tooltip="Save (Ctrl+S)")
            yield Button("Aa Style", id="btn-style", compact=True, tooltip="Weight, size, color (Ctrl+T)")
            yield Button("Read", id="btn-mode", compact=True, tooltip="Switch Edit / Read (Ctrl+R)")
            yield Button("Search", id="btn-search", compact=True, tooltip="Search (Ctrl+P)")
            yield Button("⚙", id="btn-settings", compact=True, tooltip="Settings (Ctrl+,)")
            yield Button("? Keys", id="btn-keys", compact=True, tooltip="All shortcuts (F1)")
        with Horizontal(id="body"):
            with Vertical(id="sidebar"):
                yield Label("RECENT", id="recent-title", classes="side-title")
                yield OptionList(id="recent")
                with Horizontal(id="sidebar-head"):
                    yield Label("PAGES", id="sidebar-title")
                    yield Button("+", id="btn-side-note", compact=True, tooltip="New page here")
                    yield Button("⊞", id="btn-side-folder", compact=True, tooltip="New folder (Alt+N)")
                    yield Button("⟳", id="btn-side-refresh", compact=True, tooltip="Refresh")
                yield NotesTree(self.settings.notes_path, id="tree")
            with Vertical(id="main"):
                yield TabbedContent(id="tabs")
                with Center(id="empty"):
                    with Vertical(id="empty-box"):
                        yield Static(
                            "[b $accent]✎  Notter[/]\n\n"
                            "[b]Ctrl+N[/]  New page\n"
                            "[b]Ctrl+O[/]  Open a file\n"
                            "[b]Ctrl+P[/]  Search\n"
                            "[b]F1[/]      All shortcuts",
                            id="empty-text",
                        )
                        yield Label("Recent", id="empty-recent-title")
                        yield OptionList(id="empty-recent")
        yield Static("", id="status")

    def on_mount(self) -> None:
        if not self.settings.animations:
            self.animation_level = "none"
        self._sidebar_open = self.settings.show_sidebar
        self._install_terminal_theme()
        wanted = self.settings.theme if self.settings.theme in self.available_themes else THEME_NAME
        self._apply_theme(wanted)
        notes = self.settings.notes_path
        first_run = not notes.exists()
        notes.mkdir(parents=True, exist_ok=True)
        if first_run:
            (notes / "Welcome.md").write_text(WELCOME_NOTE)
            (notes / "Ideas").mkdir(exist_ok=True)
        self.query_one("#sidebar").display = self.settings.show_sidebar
        self.query_one(NotesTree).path = notes
        self._theme_stamp = self._stamp()
        self.set_interval(3, self._watch_terminal_theme)
        self.receiver: Receiver | None = None
        self.run_worker(self._start_receiver(), exclusive=False)
        self.run_worker(self._load_speller, thread=True, exit_on_error=False)
        self.call_after_refresh(self._restore)

    # ------------------------------------------------------------ terminal theme
    def _install_terminal_theme(self) -> None:
        theme = build_theme() or dataclasses.replace(BUILTIN_THEMES["ansi-dark"], name=THEME_NAME)
        self.register_theme(theme)

    def _stamp(self) -> tuple:
        out = []
        for p in theme_files():
            try:
                out.append((str(p), p.stat().st_mtime))
            except OSError:
                pass
        return tuple(sorted(out))

    def _watch_terminal_theme(self) -> None:
        stamp = self._stamp()
        if stamp == self._theme_stamp:
            return
        self._theme_stamp = stamp
        self._install_terminal_theme()
        if self.theme == THEME_NAME:
            # re-apply the (changed) terminal colors live
            self._switching_theme = True
            self.theme = "textual-dark"
            self.theme = THEME_NAME
            self._switching_theme = False

    def _apply_theme(self, name: str) -> None:
        self.theme = name

    def watch_theme(self, theme: str) -> None:
        self.ansi_color = theme == THEME_NAME
        if not self._switching_theme and hasattr(self, "settings") and self.settings.theme != theme:
            self.settings.theme = theme
            self.settings.save()
        self.call_after_refresh(self._theme_to_editors)

    def _theme_to_editors(self) -> None:
        for _, view in self.views():
            view.editor.theme_changed()

    async def _restore(self) -> None:
        self._restoring = True  # don't reshuffle "recent" or save half-restored state
        paths = self.cli_paths or [Path(p) for p in self.settings.open_tabs]
        if not paths and (self.settings.notes_path / "Welcome.md").exists() and not self.settings.open_tabs:
            paths = [self.settings.notes_path / "Welcome.md"]
        for p in paths:
            if p.is_dir():
                self.query_one(NotesTree).path = p
            elif p.exists() or self.cli_paths:
                await self.open_path(p)
        if self.settings.active_tab and not self.cli_paths:
            for pid, view in self.views():
                if view.path and str(view.path) == self.settings.active_tab:
                    self.query_one(TabbedContent).active = pid
        self.update_empty()
        self.refresh_recent()
        self.refresh_status()
        tree = self.query_one(NotesTree)
        try:
            await tree.restore_expanded(self.settings.expanded_dirs)
        finally:
            self._restoring = False
        self._reveal_in_tree()

    # ------------------------------------------------------------ session memory
    def remember_session(self, delay: float = 0.5) -> None:
        """Save open tabs, open folders and cursor positions soon (debounced)."""
        if getattr(self, "_restoring", False):
            return
        timer = getattr(self, "_session_timer", None)
        if timer is not None:
            timer.stop()
        self._session_timer = self.set_timer(delay, self.save_session)

    def save_session(self) -> None:
        if getattr(self, "_restoring", False):
            return
        s = self.settings
        views = self.views()
        s.open_tabs = [str(v.path) for _, v in views if v.path and v.path.exists()]
        cur = self.current
        s.active_tab = str(cur.path) if cur and cur.path else ""
        try:
            tree = self.query_one(NotesTree)
            if tree.root.is_expanded:
                s.expanded_dirs = tree.expanded_dirs()
        except Exception:
            pass
        for _, v in views:
            if v.path:
                ed = v.editor
                s.cursors[str(v.path)] = [ed.cur[0], ed.cur[1], int(ed.scroll_y)]
        if len(s.cursors) > 300:
            keep = set(s.recent_files) | set(s.open_tabs)
            s.cursors = {k: c for k, c in s.cursors.items() if k in keep}
        s.save()

    def add_recent(self, path: Path) -> None:
        p = str(path)
        rec = [p] + [x for x in self.settings.recent_files if x != p]
        self.settings.recent_files = rec[:30]
        self.refresh_recent()
        self.remember_session()

    def refresh_recent(self) -> None:
        rec = [p for p in self.settings.recent_files if Path(p).exists()]
        if len(rec) != len(self.settings.recent_files):
            self.settings.recent_files = rec
        open_paths = {str(v.path) for _, v in self.views() if v.path}

        def option(p: str) -> Option:
            path = Path(p)
            icon = "📝" if path.suffix.lower() in RICH_EXTS else "📄"
            folder = self.rel(path.parent) if path.parent != self.settings.notes_path else ""
            mark = " [$accent]•[/]" if p in open_paths else ""
            where = f"  [dim]{folder}[/]" if folder else ""
            return Option(f"{icon} {human_name(path)}{mark}{where}", id=p)

        side = self.query_one("#recent", OptionList)
        side.clear_options()
        side.add_options([option(p) for p in rec[:6]])
        has = bool(rec)
        side.display = has
        self.query_one("#recent-title").display = has
        start = self.query_one("#empty-recent", OptionList)
        start.clear_options()
        start.add_options([option(p) for p in rec[:10]])
        start.display = has
        self.query_one("#empty-recent-title").display = has

    @on(OptionList.OptionSelected, "#recent, #empty-recent")
    async def _open_recent(self, event: OptionList.OptionSelected) -> None:
        if event.option.id:
            await self.open_path(Path(event.option.id))

    def _reveal_in_tree(self) -> None:
        """Highlight the current page in the sidebar if its folder is open."""
        view = self.current
        if view is None or view.path is None:
            return
        tree = self.query_one(NotesTree)
        node = tree.node_for(view.path)
        if node is not None and (node.parent is None or node.parent.is_expanded):
            tree.move_cursor(node, animate=False)

    # ------------------------------------------------------------ helpers
    def views(self) -> list[tuple[str, NoteView]]:
        tabs = self.query_one(TabbedContent)
        out = []
        for pane in tabs.query(TabPane):
            views = pane.query(NoteView)
            if views and pane.id:
                out.append((pane.id, views.first()))
        return out

    @property
    def current(self) -> NoteView | None:
        pane = self.query_one(TabbedContent).active_pane
        if pane is None:
            return None
        found = pane.query(NoteView)
        return found.first() if found else None

    def rel(self, path: Path) -> str:
        try:
            r = str(path.relative_to(self.settings.notes_path))
        except ValueError:
            r = str(path).replace(str(Path.home()), "~", 1)
        return r[:-3] if r.lower().endswith(".md") else r

    def all_notes(self) -> list[Path]:
        root = self.settings.notes_path
        found: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for f in filenames:
                p = Path(dirpath) / f
                if p.suffix.lower() in NOTE_EXTS and not f.startswith("."):
                    found.append(p)
        found.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
        return found

    def target_folder(self) -> Path:
        node = self.query_one(NotesTree).cursor_node
        if node is not None and node.data is not None:
            p = Path(node.data.path)
            return p if p.is_dir() else p.parent
        return self.settings.notes_path

    def tab_label(self, view: NoteView) -> str:
        icon = "📝" if view.is_rich else "📄"
        return f"{icon} {human_name(view.path)}{' ●' if view.dirty else ''}  [$text-muted]✕[/]"

    def _tab_at(self, x: int, y: int) -> tuple[str, NoteView, object] | None:
        """The tab header at a screen position: (pane id, view, tab widget)."""
        tabs = self.query_one(TabbedContent)
        for pid, view in self.views():
            try:
                tab = tabs.get_tab(pid)
            except Exception:
                continue
            if tab.region.contains(x, y):
                return pid, view, tab
        return None

    async def on_click(self, event) -> None:
        """Click the ✕ on a tab (or middle-click the tab) to close it."""
        if self.screen is not self.screen_stack[0]:
            return
        hit = self._tab_at(event.screen_x, event.screen_y)
        if hit is None:
            return
        pid, view, tab = hit
        if event.screen_x >= tab.region.right - 3 or event.button == 2:
            event.stop()
            hit = (pid, view)
            self.run_worker(self._close(*hit), exclusive=False)

    def update_tab(self, view: NoteView) -> None:
        for pid, v in self.views():
            if v is view:
                self.query_one(TabbedContent).get_tab(pid).label = self.tab_label(view)

    def update_empty(self) -> None:
        has_tabs = bool(self.views())
        self.query_one("#tabs").display = has_tabs
        self.query_one("#empty").display = not has_tabs

    def refresh_status(self) -> None:
        status = self.query_one("#status", Static)
        crumb = self.query_one("#crumb", Label)
        view = self.current
        if view is None:
            status.update(" [dim]Ctrl+N new page · F1 shortcuts[/]")
            crumb.update("")
            return
        ed = view.editor
        kind_names = {
            "text": "Text", "h1": "Huge", "h2": "Large", "h3": "Medium", "bullet": "List",
            "number": "Numbers", "todo": "To-do", "quote": "Quote", "callout": "Callout",
            "code": "Code", "divider": "Divider", "image": "Image",
        }
        if view.path is None:
            state = "[$warning]● Not saved yet[/]"
        elif view.dirty:
            state = "[$warning]● Unsaved[/]"
        else:
            state = "[$success]✓ Saved[/]"
        mode = "👁 READ" if view.mode == "read" else "✎ EDIT"
        style = ""
        if view.is_rich and view.mode == "edit":
            f = ed.current_fmt()
            flags = [n for n, on in (("[b]B[/b]", f.bold), ("[i]I[/i]", f.italic), ("[u]U[/u]", f.underline),
                                     ("[strike]S[/strike]", f.strike), ("Light", f.light), ("Code", f.code),
                                     ("Link", bool(f.link))) if on]
            if f.color:
                name = next((n for n, h in COLORS if h == f.color.lower()), f.color)
                flags.append(f"[{f.color}]■ {name}[/]")
            if f.bg:
                flags.append(f"[on {f.bg}] bg [/]")
            kind = kind_names.get(ed.blocks[ed.cur[0]].kind, "")
            style = f"   {kind}" + (f" · {' '.join(flags)}" if flags else "")
        auto = " · autosave" if self.settings.autosave else ""
        kind_file = "Page" if view.is_rich else "Plain text"
        status.update(
            f" [b reverse $accent] {mode} [/]  {state}{auto}{style}   {ed.word_count} words   {kind_file}"
            f"   [dim]/ blocks · Ctrl+T style · F1 keys[/]"
        )
        crumb.update(" / ".join(self.rel(view.path).split(os.sep)) if view.path else "Untitled")
        self.query_one("#btn-mode", Button).label = "Edit" if view.mode == "read" else "Read"

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        # While a dialog is open, app shortcuts must not act on the page behind it.
        if isinstance(self.screen, ModalScreen) and action in self.APP_ACTIONS:
            return False
        return True

    # ------------------------------------------------------------ open / new
    async def open_path(self, path: Path, block: int | None = None) -> None:
        path = path.expanduser().resolve()
        for pid, view in self.views():
            if view.path == path:
                self.query_one(TabbedContent).active = pid
                if block is not None:
                    self._goto_block(view, block)
                return
        rich = path.suffix.lower() in RICH_EXTS
        if path.exists():
            if path.suffix.lower() in IMAGE_EXTS:
                self.notify("That is a picture — open a page and press Alt+M to insert it.", severity="warning")
                return
            try:
                data = path.read_bytes()
            except OSError as e:
                self.notify(f"Can't open {path.name}: {e}", severity="error")
                return
            if b"\x00" in data[:4096]:
                self.notify(f"{path.name} doesn't look like a text file.", severity="error")
                return
            blocks = parse_doc(data.decode("utf-8", errors="replace"), plain=not rich)
            saved = write_doc(blocks, plain=not rich)
        else:
            blocks = new_page_blocks() if rich else [Block()]
            saved = None
        view = NoteView(path, blocks, self.settings, saved)
        await self._add_tab(view)
        if block is not None:
            self._goto_block(view, block)

    def _goto_block(self, view: NoteView, block: int) -> None:
        view.set_mode("edit")
        ed = view.editor
        ed.cur = (min(block, len(ed.blocks) - 1), 0)
        ed.anchor = None
        ed._moved()

    async def _add_tab(self, view: NoteView) -> None:
        self._tab_counter += 1
        pid = f"tab-{self._tab_counter}"
        tabs = self.query_one(TabbedContent)
        await tabs.add_pane(TabPane(self.tab_label(view), view, id=pid))
        tabs.active = pid
        self.update_empty()
        if view.path is not None:
            saved = self.settings.cursors.get(str(view.path))
            if saved and len(saved) == 3:
                self.call_after_refresh(self._restore_cursor, view, saved)
            if not getattr(self, "_restoring", False) or self.cli_paths:
                self.add_recent(view.path)
        self.call_after_refresh(self._focus_view, view)
        self.remember_session()

    def _restore_cursor(self, view: NoteView, saved: list[int]) -> None:
        ed = view.editor
        bi = min(max(0, saved[0]), len(ed.blocks) - 1)
        ed.cur, ed.anchor = (bi, max(0, saved[1])), None
        ed._clamp()
        ed.relayout()
        ed.scroll_to(y=saved[2], animate=False, force=True)
        ed._moved()

    def _focus_view(self, view: NoteView) -> None:
        view.editor.focus()
        self.refresh_status()

    async def action_new_note(self) -> None:
        blocks = new_page_blocks()
        view = NoteView(None, blocks, self.settings, write_doc(blocks))
        view.mode = "edit"
        await self._add_tab(view)

    @work
    async def action_open_file(self) -> None:
        start = self.current.base_dir if self.current else self.settings.notes_path
        path = await self.push_screen_wait(PathPicker("open", start, root=Path.home()))
        if path:
            await self.open_path(path)

    # ------------------------------------------------------------ save
    def save_view(self, view: NoteView, quiet: bool = False) -> bool:
        if view.path is None:
            return False
        text = view.serialize()
        try:
            view.path.parent.mkdir(parents=True, exist_ok=True)
            view.path.write_text(text)
        except OSError as e:
            self.notify(f"Could not save: {e}", severity="error")
            return False
        view.mark_saved(text)
        self.update_tab(view)
        self.refresh_status()
        if not quiet:
            self.notify(f"Saved {human_name(view.path)}", timeout=1.5)
        return True

    @work
    async def action_save(self) -> None:
        view = self.current
        if view is None:
            return
        if view.path is None:
            await self._save_as(view)
        else:
            new = not view.path.exists()
            self.save_view(view)
            if new:
                await self.query_one(NotesTree).reload()

    @work
    async def action_save_as(self) -> None:
        if self.current:
            await self._save_as(self.current)

    def _suggest_name(self, view: NoteView) -> str:
        if view.path:
            return view.path.name
        for b in view.editor.blocks:
            title = re.sub(r"[*_`~=<>/\\:|?\"]", "", b.text).strip()
            if title:
                return title[:60] + ".md"
        return "Untitled.md"

    async def _save_as(self, view: NoteView) -> bool:
        folder = view.path.parent if view.path else self.target_folder()
        path = await self.push_screen_wait(
            PathPicker("save", folder, self._suggest_name(view), root=self.settings.notes_path)
        )
        if path is None:
            return False
        if path.exists() and path != view.path:
            answer = await self.push_screen_wait(ConfirmScreen(
                "Replace file?", f"{path.name} already exists. Replace it?",
                [("yes", "Replace", "error"), ("cancel", "Cancel", "default")],
            ))
            if answer != "yes":
                return False
        will_be_rich = path.suffix.lower() in RICH_EXTS
        if view.is_rich and not will_be_rich:
            answer = await self.push_screen_wait(ConfirmScreen(
                "Save as plain text?",
                "A .txt file keeps only the words — colors, sizes, checkboxes and images are lost.\n"
                "Keep the name ending in .md to keep your styles.",
                [("yes", "Save as .txt", "error"), ("cancel", "Cancel", "default")],
            ))
            if answer != "yes":
                return False
        view.path = path
        ed = view.editor
        ed.plain = not will_be_rich
        ed.base_dir = path.parent
        self._fix_image_links(view)
        ok = self.save_view(view)
        ed.relayout()
        await self.query_one(NotesTree).reload()
        return ok

    def _fix_image_links(self, view: NoteView) -> None:
        """Once a page has a home, store its picture paths relative to it."""
        if view.path is None:
            return
        for b in view.editor.blocks:
            if b.kind == "image" and os.path.isabs(b.src) and Path(b.src).exists():
                b.src = os.path.relpath(b.src, view.path.parent)

    # ------------------------------------------------------------ close / quit
    @work
    async def action_close_tab(self) -> None:
        view = self.current
        tabs = self.query_one(TabbedContent)
        if view is None or tabs.active is None:
            return
        await self._close(tabs.active, view)

    async def _close(self, pid: str, view: NoteView) -> bool:
        has_words = any(b.text.strip() or not b.is_text for b in view.editor.blocks)
        if view.dirty and has_words:
            answer = await self.push_screen_wait(ConfirmScreen(
                "Unsaved changes",
                f"Save changes to [b]{human_name(view.path)}[/b] before closing?",
                [("save", "Save", "primary"), ("discard", "Don't save", "error"), ("cancel", "Cancel", "default")],
            ))
            if answer == "cancel":
                return False
            if answer == "save":
                ok = self.save_view(view) if view.path else await self._save_as(view)
                if not ok:
                    return False
        if view.path:
            self.closed.append(view.path)
        view.editor.big.clear()
        self.save_session()  # keeps this page's cursor before the tab goes away
        await self.query_one(TabbedContent).remove_pane(pid)
        self.update_empty()
        self.refresh_recent()
        self.remember_session()
        self.refresh_status()
        if self.current:
            self._focus_view(self.current)
        return True

    async def action_reopen_tab(self) -> None:
        while self.closed:
            path = self.closed.pop()
            if path.exists():
                await self.open_path(path)
                return
        self.notify("No closed tabs to reopen", timeout=1.5)

    @work
    async def action_quit_app(self) -> None:
        for pid, view in self.views():
            has_words = any(b.text.strip() or not b.is_text for b in view.editor.blocks)
            if view.dirty and has_words:
                self.query_one(TabbedContent).active = pid
                answer = await self.push_screen_wait(ConfirmScreen(
                    "Unsaved changes",
                    f"Save changes to [b]{human_name(view.path)}[/b] before quitting?",
                    [("save", "Save", "primary"), ("discard", "Don't save", "error"),
                     ("cancel", "Cancel", "default")],
                ))
                if answer == "cancel":
                    return
                if answer == "save":
                    ok = self.save_view(view) if view.path else await self._save_as(view)
                    if not ok:
                        return
        self.save_session()
        for _, v in self.views():
            v.editor.big.clear()
        await self._stop_receiver()
        self.exit()

    async def action_quit(self) -> None:
        self.action_quit_app()

    # ------------------------------------------------------------ view
    def action_toggle_mode(self) -> None:
        view = self.current
        if view is None:
            return
        view.set_mode("edit" if view.mode == "read" else "read")
        self.refresh_status()

    SIDEBAR_WIDTH = 32

    def show_sidebar(self, show: bool) -> None:
        """Slide the sidebar open or closed."""
        sb = self.query_one("#sidebar")
        self._sidebar_open = show
        if show:
            if not sb.display:
                sb.styles.width = 0
                sb.display = True
            resize_width(sb, self.SIDEBAR_WIDTH)
        elif sb.display:
            def hide() -> None:
                if not self._sidebar_open:
                    sb.display = False
            resize_width(sb, 0, duration=0.16, on_done=hide)

    def action_toggle_sidebar(self) -> None:
        sb = self.query_one("#sidebar")
        show = not (sb.display and getattr(self, "_sidebar_open", True))
        self.show_sidebar(show)
        self.settings.show_sidebar = show
        self.settings.save()

    def action_focus_sidebar(self) -> None:
        self.show_sidebar(True)
        self.query_one(NotesTree).focus()

    def action_focus_editor(self) -> None:
        if self.current:
            self._focus_view(self.current)

    def action_find(self, replace: bool) -> None:
        if self.current:
            self.current.open_find(replace)

    def action_next_tab(self, delta: int) -> None:
        ids = [pid for pid, _ in self.views()]
        tabs = self.query_one(TabbedContent)
        if ids and tabs.active in ids:
            tabs.active = ids[(ids.index(tabs.active) + delta) % len(ids)]

    def action_goto_tab(self, n: int) -> None:
        ids = [pid for pid, _ in self.views()]
        if 0 < n <= len(ids):
            self.query_one(TabbedContent).active = ids[n - 1]

    def action_shortcuts(self) -> None:
        self.push_screen(ShortcutsScreen())

    def action_settings(self) -> None:
        self.push_screen(SettingsScreen())

    def open_link(self, url: str) -> None:
        if not re.match(r"^[a-z]+://|^mailto:", url):
            url = "https://" + url
        webbrowser.open(url)
        self.notify(f"Opening {url}", timeout=1.5)

    @on(RichEditor.OpenLink)
    def _open_link(self, event: RichEditor.OpenLink) -> None:
        self.open_link(event.url)

    def zoom(self, amount: str) -> None:
        sock = os.environ.get("KITTY_LISTEN_ON")
        if sock and shutil.which("kitty"):
            try:
                subprocess.run(["kitty", "@", "--to", sock, "set-font-size", "--", amount],
                               timeout=2, capture_output=True, check=True)
                return
            except (OSError, subprocess.SubprocessError):
                pass
        keys = {"+1": "Ctrl+Shift+=", "-1": "Ctrl+Shift+-", "0": "Ctrl+Shift+Backspace"}[amount]
        self.notify(
            f"Press [b]{keys}[/b] — kitty zooms the whole window.\n"
            "[dim]To let these buttons do it, add 'allow_remote_control socket-only' and "
            "'listen_on unix:@kitty' to kitty.conf.[/]",
            title="Zoom", timeout=6,
        )

    def apply_setting(self, key: str, value) -> None:
        setattr(self.settings, key, value)
        self.settings.save()
        if key == "theme":
            self.theme = value
        elif key == "show_sidebar":
            self.show_sidebar(value)
        elif key == "phone_photos":
            self.run_worker(self._start_receiver() if value else self._stop_receiver())
        elif key == "animations":
            self.animation_level = "full" if value else "none"
        elif key == "notes_dir":
            path = Path(value).expanduser()
            path.mkdir(parents=True, exist_ok=True)
            self.query_one(NotesTree).path = path
        for _, view in self.views():
            view.apply_settings()
        self.refresh_status()

    # ------------------------------------------------------------ styles, links, blocks
    def _editing(self) -> RichEditor | None:
        view = self.current
        if view is None:
            return None
        if view.mode == "read":
            view.set_mode("edit")
            self.refresh_status()
        return view.editor

    def action_style_menu(self) -> None:
        ed = self._editing()
        if ed is None:
            return
        if ed.plain:
            self.notify("Plain .txt files can't keep styles — use Save as… with a name ending in .md.",
                        severity="warning")
            return
        self.push_screen(FormatPanel(ed, ed.cursor_screen_offset_()), lambda _: self._after_panel(ed))

    def _after_panel(self, ed: RichEditor) -> None:
        ed.focus()
        self.refresh_status()

    @work
    async def action_link(self) -> None:
        ed = self._editing()
        if ed is None or ed.plain:
            return
        cur = ed.link_at_cursor() or "https://"
        url = await self.push_screen_wait(PromptScreen(
            "Link", cur, "Paste a web address. Leave it empty to remove the link.", ok="Apply"))
        ed.focus()
        if url is None:
            return
        ed.set_link(None if url in ("", "https://") else url)

    @on(RichEditor.SlashTyped)
    @work
    async def _slash(self, event: RichEditor.SlashTyped) -> None:
        ed = event.editor
        choice = await self.push_screen_wait(CommandMenu("Add a block", SLASH_ITEMS, ed.cursor_screen_offset_()))
        ed.focus()
        if not choice:
            return
        if ed.slash_apply(choice, event.bi, event.ci):
            return
        if choice == "image":
            await self._pick_image(ed)
        elif choice == "link":
            self.action_link()
        elif choice == "phone":
            self.action_phone_photo()
        elif choice == "style":
            self.action_style_menu()

    @work
    async def action_insert_image(self) -> None:
        ed = self._editing()
        if ed is not None:
            if ed.plain:
                self.notify("Pictures need a page (.md), not a plain .txt file.", severity="warning")
                return
            await self._pick_image(ed)

    async def _pick_image(self, ed: RichEditor) -> None:
        start = Path.home() / "Pictures"
        if not start.exists():
            start = Path.home()
        path = await self.push_screen_wait(PathPicker("image", start, root=start))
        ed.focus()
        if path:
            self.insert_images(ed, [path])

    def _store_image(self, src: Path | None, data: bytes | None = None, ext: str = "png") -> Path:
        assets = self.settings.notes_path / ".assets"
        assets.mkdir(parents=True, exist_ok=True)
        if src is not None:
            if assets in src.resolve().parents:
                return src.resolve()
            data, ext = to_jpeg_if_heic(src)
            stem = src.stem
        else:
            stem = "pasted"
        digest = hashlib.sha1(data or b"").hexdigest()[:8]
        safe = re.sub(r"[^\w.-]+", "-", stem)[:40]
        dest = assets / f"{safe}-{digest}.{ext}"
        if not dest.exists():
            dest.write_bytes(data or b"")
        return dest

    def _view_of(self, ed: RichEditor) -> NoteView | None:
        for _, view in self.views():
            if view.editor is ed:
                return view
        return None

    def insert_images(self, ed: RichEditor, paths: list[Path], data: bytes | None = None, ext: str = "png",
                      message: str = "Picture added") -> None:
        view = self._view_of(ed)
        if view is None:
            return
        if not view.is_rich:
            self.notify("Pictures need a page (.md), not a plain .txt file.", severity="warning")
            return
        items = [(p, None) for p in paths] or [(None, data)]
        for src, blob in items:
            try:
                stored = self._store_image(src, blob, ext)
            except Exception as e:  # unreadable/unsupported picture
                self.notify(f"Could not add the picture: {e}", severity="error")
                continue
            link = os.path.relpath(stored, view.path.parent) if view.path else str(stored)
            ed.insert_image(link, src.stem if src else "")
        self.notify(message, timeout=2.5)

    # ------------------------------------------------------------ photos from the phone (LocalSend)
    @property
    def phone_inbox(self) -> Path:
        return self.settings.notes_path / ".assets" / "phone"

    async def _start_receiver(self) -> None:
        if not self.settings.phone_photos or self.receiver is not None:
            return
        if not self.settings.device_id:
            self.settings.device_id = secrets.token_hex(16)
            self.settings.save()
        rec = Receiver(self.phone_inbox, "Notter", self.settings.device_id,
                       on_file=lambda path, alias: self.call_later(self._phone_file, path, alias),
                       on_event=lambda kind, alias, n: self.call_later(self._phone_event, kind, alias, n))
        self.receiver = rec
        try:
            await rec.start()
        except OSError as e:
            rec.error = str(e)
        if not rec.running:
            self.receiver = None
            self.notify(f"Phone photos are off: {rec.error or 'could not start'}", severity="warning", timeout=6)

    async def _stop_receiver(self) -> None:
        rec, self.receiver = self.receiver, None
        if rec is not None:
            await rec.stop()

    def _phone_event(self, kind: str, alias: str, n: int) -> None:
        what = "a photo" if n == 1 else f"{n} photos"
        if kind == "start":
            target = self.current
            where = (f"into [b]{human_name(target.path)}[/b]" if target and target.is_rich
                     else "— open a page to place them")
            self.notify(f"📱 Receiving {what} from {alias} {where}…", title="LocalSend", timeout=4)
        elif kind == "rejected":
            self.notify(f"📱 {alias} tried to send files that aren't pictures — refused.",
                        title="LocalSend", severity="warning", timeout=6)
        elif kind == "cancel":
            self.notify(f"📱 {alias} cancelled the transfer.", title="LocalSend", timeout=3)

    def _phone_file(self, path: Path, alias: str) -> None:
        """A picture arrived from the phone: put it in the page right now."""
        try:
            if path.suffix.lower() in (".heic", ".heif"):
                data, _ = to_jpeg_if_heic(path)
                jpg = path.with_suffix(".jpg")
                jpg.write_bytes(data)
                path.unlink(missing_ok=True)
                path = jpg
        except Exception as e:
            self.notify(f"Could not read the photo from {alias}: {e}", severity="error")
            return
        view = self.current
        if view is None or not view.is_rich:
            self.notify(f"📱 Photo from {alias} saved.\nOpen a page and press [b]Alt+P[/b] to add it.",
                        title="LocalSend", timeout=8)
            return
        if view.mode == "read":
            view.set_mode("edit")
        self.insert_images(view.editor, [path], message=f"📱 Photo from {alias} added")

    def action_phone_photo(self) -> None:
        ed = self._editing()
        if ed is None:
            self.notify("Open a page first, then press Alt+P.", severity="warning")
            return
        if ed.plain:
            self.notify("Pictures need a page (.md), not a plain .txt file.", severity="warning")
            return
        pics = recent_pictures(self.phone_inbox, limit=25)
        pics += [p for p in recent_pictures(localsend_folder(), limit=10) if p not in pics]
        if not pics:
            self.notify("Nothing received yet. On your phone open LocalSend, pick a photo and send it to "
                        "[b]Notter[/b].", title="Photo from phone", timeout=8)
            return
        import time as _time

        def ago(p: Path) -> str:
            secs = max(0, _time.time() - p.stat().st_mtime)
            for unit, size in (("d", 86400), ("h", 3600), ("min", 60)):
                if secs >= size:
                    return f"{int(secs // size)} {unit} ago"
            return "just now"

        items = [(str(p), f"{'📱' if self.phone_inbox in p.parents else '⬇'}  {p.name[:34]}", ago(p))
                 for p in pics]

        def done(choice: str | None) -> None:
            ed.focus()
            if choice:
                self.insert_images(ed, [Path(choice)], message="📱 Photo added")

        self.push_screen(CommandMenu("Photo from phone  (newest first)", items), done)

    @on(RichEditor.ImageFiles)
    def _image_files(self, event: RichEditor.ImageFiles) -> None:
        self.insert_images(event.editor, event.paths)

    @on(RichEditor.ImageData)
    def _image_data(self, event: RichEditor.ImageData) -> None:
        self.insert_images(event.editor, [], event.data, "jpg" if event.ext == "jpeg" else event.ext)

    # ------------------------------------------------------------ sidebar ops
    @on(DirectoryTree.FileSelected, "#tree")
    async def _tree_open(self, event: DirectoryTree.FileSelected) -> None:
        await self.open_path(Path(event.path))

    # ------------------------------------------------------------ spelling
    def _load_speller(self) -> None:
        sp = speller()
        sp.load()
        if sp.error:
            self.call_from_thread(self.notify, f"Spell check is off: {sp.error}", severity="warning")
            return
        def redraw() -> None:
            for _, view in self.views():
                view.editor.refresh()
        self.call_from_thread(redraw)

    @on(RichEditor.SpellMenu)
    def _spell_menu(self, event: RichEditor.SpellMenu) -> None:
        ed, bi, start, word = event.editor, event.bi, event.start, event.word
        context = ed.blocks[bi].text if bi < len(ed.blocks) else ""

        def find() -> None:
            sugg = speller().suggestions(word, context)
            self.call_from_thread(show, sugg)

        def show(sugg: list[str]) -> None:
            items = [(f"fix:{s}", f"   {s}") for s in sugg[:7]]
            if not items:
                items = [("none", "   (no suggestions)")]
            items += [("add", f"＋ Add “{word}” to dictionary"), ("ignore", "⊘  Ignore")]

            def done(choice: str | None) -> None:
                if not choice:
                    return
                if choice.startswith("fix:"):
                    ed.apply_fix(bi, start, word, choice[4:], auto=False)
                elif choice == "add":
                    speller().add_word(word)
                elif choice == "ignore":
                    speller().ignore(word)
                if choice in ("add", "ignore"):
                    for _, view in self.views():
                        view.editor.spell_reset()
                ed.focus()

            self.push_screen(ContextMenu(items, event.at), done)

        self.run_worker(find, thread=True, exit_on_error=False)

    def open_context_menu(self, at) -> None:
        node = self.query_one(NotesTree).cursor_node
        has_node = node is not None and node.data is not None
        is_file = has_node and Path(node.data.path).is_file()
        items = [("new_note", "+  New page here"), ("new_folder", "▣  New folder here")]
        if has_node and Path(node.data.path) != self.settings.notes_path:
            if is_file:
                items.insert(0, ("open", "↗  Open"))
            items += [("rename", "✎  Rename / move"), ("delete", "✕  Move to trash")]
        items.append(("reveal", "⇱  Show in file manager"))

        def done(choice: str | None) -> None:
            if choice == "open":
                self.run_worker(self.open_path(Path(node.data.path)))
            elif choice == "new_note":
                self.action_new_note_in_folder()
            elif choice == "new_folder":
                self.action_new_folder()
            elif choice == "rename":
                self.action_rename()
            elif choice == "delete":
                self.action_delete()
            elif choice == "reveal" and shutil.which("xdg-open"):
                subprocess.Popen(["xdg-open", str(self.target_folder())],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        self.push_screen(ContextMenu(items, at), done)

    @work
    async def action_new_note_in_folder(self) -> None:
        folder = self.target_folder()
        name = await self.push_screen_wait(PromptScreen(
            "New page", "New page", f"Will be created in {self.rel(folder) or 'Notes'}/", ok="Create"))
        if not name:
            return
        path = folder / name
        if path.suffix.lower() not in NOTE_EXTS:
            path = path.with_name(path.name + ".md")
        if path.exists():
            self.notify(f"{path.name} already exists", severity="warning")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"# {path.stem}\n\n" if path.suffix.lower() in RICH_EXTS else "")
            await self.query_one(NotesTree).reload()
        await self.open_path(path)
        if self.current:
            ed = self.current.editor
            ed.cur = (len(ed.blocks) - 1, 0)
            ed._moved()

    @work
    async def action_new_folder(self) -> None:
        folder = self.target_folder()
        name = await self.push_screen_wait(PromptScreen(
            "New folder", "New folder", f"Inside {self.rel(folder) or 'Notes'}/", ok="Create"))
        if not name:
            return
        (folder / name).mkdir(parents=True, exist_ok=True)
        await self.query_one(NotesTree).reload()
        self.notify(f"Folder “{name}” created", timeout=1.5)

    @work
    async def action_rename(self) -> None:
        tree = self.query_one(NotesTree)
        node = tree.cursor_node
        if node is None or node.data is None:
            return
        old = Path(node.data.path)
        if old == self.settings.notes_path:
            return
        try:
            shown = str(old.relative_to(self.settings.notes_path))
        except ValueError:
            shown = str(old)
        value = await self.push_screen_wait(PromptScreen(
            "Rename / move", shown,
            "Change the name — or the folder part (e.g. Work/idea.md) to move it.", ok="Rename"))
        if not value:
            return
        new = Path(value).expanduser()
        if not new.is_absolute():
            new = self.settings.notes_path / new
        if old.is_file() and old.suffix and not new.suffix:
            new = new.with_name(new.name + old.suffix)
        if new.exists():
            self.notify(f"{new.name} already exists", severity="error")
            return
        new.parent.mkdir(parents=True, exist_ok=True)
        try:
            old.rename(new)
        except OSError as e:
            self.notify(f"Rename failed: {e}", severity="error")
            return
        for _, view in self.views():
            if view.path and (view.path == old or old in view.path.parents):
                view.path = new if view.path == old else new / view.path.relative_to(old)
                view.editor.base_dir = view.path.parent
                self.update_tab(view)
        await tree.reload()
        self.refresh_status()

    @work
    async def action_delete(self) -> None:
        tree = self.query_one(NotesTree)
        node = tree.cursor_node
        if node is None or node.data is None:
            return
        path = Path(node.data.path)
        if path == self.settings.notes_path:
            return
        kind = "folder and everything in it" if path.is_dir() else "page"
        answer = await self.push_screen_wait(ConfirmScreen(
            "Move to trash?", f"Move the {kind} [b]{human_name(path)}[/b] to the trash?",
            [("yes", "Move to trash", "error"), ("cancel", "Cancel", "default")],
        ))
        if answer != "yes":
            return
        try:
            if shutil.which("gio"):
                subprocess.run(["gio", "trash", str(path)], check=True, capture_output=True, timeout=10)
            else:
                trash = self.settings.notes_path / ".trash"
                trash.mkdir(exist_ok=True)
                shutil.move(str(path), trash / path.name)
        except (OSError, subprocess.SubprocessError) as e:
            self.notify(f"Could not delete: {e}", severity="error")
            return
        for pid, view in self.views():
            if view.path and (view.path == path or path in view.path.parents):
                await self.query_one(TabbedContent).remove_pane(pid)
        self.update_empty()
        await tree.reload()
        self.notify(f"{human_name(path)} moved to trash", timeout=2)

    # ------------------------------------------------------------ buttons & events
    @on(Button.Pressed, "#topbar Button, #sidebar-head Button")
    def _buttons(self, event: Button.Pressed) -> None:
        actions = {
            "btn-sidebar": self.action_toggle_sidebar,
            "btn-new": lambda: self.run_worker(self.action_new_note()),
            "btn-save": self.action_save,
            "btn-mode": self.action_toggle_mode,
            "btn-style": self.action_style_menu,
            "btn-search": self.action_command_palette,
            "btn-settings": self.action_settings,
            "btn-keys": self.action_shortcuts,
            "btn-side-note": self.action_new_note_in_folder,
            "btn-side-folder": self.action_new_folder,
            "btn-side-refresh": lambda: self.query_one(NotesTree).reload(),
        }
        if fn := actions.get(event.button.id or ""):
            fn()

    @on(TabbedContent.TabActivated)
    def _tab_changed(self, event: TabbedContent.TabActivated) -> None:
        ids = [pid for pid, _ in self.views()]
        new = self.query_one(TabbedContent).active
        old, self._last_tab = self._last_tab, new
        view = self.current
        if view is not None and old is not None and old != new and motion_on(self):
            # slide the page in from the side of the tab you came from
            direction = 1 if (old not in ids or new not in ids or ids.index(new) > ids.index(old)) else -1
            slide_in(view, dx=6 * direction, duration=0.18)
        if view:
            self.call_after_refresh(self._focus_view, view)
            self.call_after_refresh(self._reveal_in_tree)
            if view.path and not getattr(self, "_restoring", False):
                self.add_recent(view.path)
        self.refresh_status()
        self.remember_session()

    @on(RichEditor.Changed)
    def _edited(self, event: RichEditor.Changed) -> None:
        view = self._view_of(event.editor)
        if view:
            self.update_tab(view)
        self.refresh_status()

    @on(RichEditor.CursorMoved)
    def _moved(self) -> None:
        self.refresh_status()
        self.remember_session(delay=2.0)

    def get_system_commands(self, screen: Screen) -> Iterable[SystemCommand]:
        cmds = [
            ("New page", "Create a new page (Ctrl+N)", self.action_new_note),
            ("New folder", "Create a folder in the sidebar (Alt+N)", self.action_new_folder),
            ("Open file…", "Open any .txt or .md file (Ctrl+O)", self.action_open_file),
            ("Save", "Save the current page (Ctrl+S)", self.action_save),
            ("Save as…", "Save with a new name or folder (Ctrl+Shift+S)", self.action_save_as),
            ("Close tab", "Close the current tab (Ctrl+W)", self.action_close_tab),
            ("Reopen closed tab", "Bring back the last closed tab (Ctrl+Shift+T)", self.action_reopen_tab),
            ("Text style: weight, size, color…", "Open the style panel (Ctrl+T)", self.action_style_menu),
            ("Add a link", "Link the selected text (Ctrl+K)", self.action_link),
            ("Switch Edit / Read", "Ctrl+R", self.action_toggle_mode),
            ("Toggle sidebar", "Ctrl+\\", self.action_toggle_sidebar),
            ("Find", "Search inside the page (Ctrl+F)", partial(self.action_find, False)),
            ("Find and replace", "Ctrl+H", partial(self.action_find, True)),
            ("Insert image", "Add a picture (Alt+M)", self.action_insert_image),
            ("Insert photo from phone", "Pick a photo your phone sent with LocalSend (Alt+P)", self.action_phone_photo),
            ("Settings", "Colors, heading font, autosave… (Ctrl+,)", self.action_settings),
            ("Keyboard shortcuts", "Show every shortcut (F1)", self.action_shortcuts),
            ("Rename / move page", "Rename the item selected in the sidebar (F2)", self.action_rename),
            ("Quit", "Close Notter (Ctrl+Q)", self.action_quit_app),
        ]
        for title, help_, cb in cmds:
            yield SystemCommand(title, help_, cb)
        for cmd in super().get_system_commands(screen):
            if cmd.title.lower().startswith(("theme", "change theme")):
                yield cmd


def run(paths: list[Path]) -> None:
    Notter(paths).run()
