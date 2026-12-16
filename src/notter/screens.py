"""Dialogs: slash/style menus, confirmations, file pickers, shortcuts, settings."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

from rich.table import Table
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Grid, Horizontal, Vertical, VerticalScroll
from textual.geometry import Offset
from textual.screen import ModalScreen
from textual.widgets import (
    Button, DirectoryTree, Input, Label, OptionList, Select, Static, Switch,
)
from textual.widgets.option_list import Option

from .config import IMAGE_EXTS, NOTE_EXTS
from .doc import BACKGROUNDS, COLORS, HEADINGS
from .keys import SHORTCUTS
from .motion import PopIn, SmoothScroll, SmoothVerticalScroll

SLASH_ITEMS = [
    ("text", "¶  Text", "Plain paragraph"),
    ("h1", "H1 Heading 1", "Huge title"),
    ("h2", "H2 Heading 2", "Large title"),
    ("h3", "H3 Heading 3", "Medium title"),
    ("todo", "☐  To-do list", "Track tasks"),
    ("bullet", "•  Bulleted list", "Simple list"),
    ("number", "1. Numbered list", "Ordered list"),
    ("quote", "▌  Quote", "Capture a quote"),
    ("callout", "💡 Callout", "Make text stand out"),
    ("code", "{} Code", "Code snippet"),
    ("divider", "—  Divider", "Separate blocks"),
    ("image", "🖼  Image", "Insert a picture"),
    ("phone", "📱 Photo from phone", "Sent with LocalSend"),
    ("link", "🔗 Link", "Web link"),
    ("style", "Aa Color & style", "Weight, size, color…"),
    ("date", "📅 Today's date", "Insert date"),
]


class CommandMenu(PopIn, ModalScreen[str | None]):
    """A small filterable popup (used for the slash menu and the style menu)."""

    POP_FROM = Offset(0, 1)

    BINDINGS = [Binding("escape", "dismiss(None)", "Close")]

    def __init__(self, title: str, items: list[tuple[str, str, str]], at: Offset | None = None) -> None:
        super().__init__(classes="popup-screen")
        self.title_text = title
        self.items = items
        self.at = at

    def compose(self) -> ComposeResult:
        with Vertical(id="menu"):
            yield Label(self.title_text, classes="menu-title")
            yield Input(placeholder="Type to filter…", id="menu-filter")
            yield OptionList(id="menu-list")

    def on_mount(self) -> None:
        self._fill("")
        menu = self.query_one("#menu")
        if self.at is not None:
            x = min(self.at.x, max(0, self.size.width - 44))
            y = self.at.y + 1
            if y + 20 > self.size.height:
                y = max(0, self.at.y - 20)
            menu.styles.offset = (x, y)
        else:
            menu.styles.offset = (max(0, (self.size.width - 46) // 2), max(0, self.size.height // 5))
        self.query_one(Input).focus()

    def _fill(self, query: str) -> None:
        ol = self.query_one(OptionList)
        ol.clear_options()
        q = query.lower().strip()
        for key, label, hint in self.items:
            if q and q not in label.lower() and q not in key and q not in hint.lower():
                continue
            ol.add_option(Option(f"{label}  [dim]{hint}[/]", id=key))
        if ol.option_count:
            ol.highlighted = 0

    @on(Input.Changed, "#menu-filter")
    def _filter(self, event: Input.Changed) -> None:
        self._fill(event.value)

    @on(Input.Submitted, "#menu-filter")
    def _submit(self) -> None:
        opt = self.query_one(OptionList).highlighted_option
        self.dismiss(opt.id if opt else None)

    @on(OptionList.OptionSelected)
    def _picked(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def on_key(self, event) -> None:
        ol = self.query_one(OptionList)
        if event.key in ("down", "up") and self.focused is not ol:
            event.stop()
            ol.action_cursor_down() if event.key == "down" else ol.action_cursor_up()

    def on_click(self, event) -> None:
        if event.widget is self:  # clicked outside the menu
            self.dismiss(None)


class ConfirmScreen(PopIn, ModalScreen[str]):
    BINDINGS = [Binding("escape", "dismiss('cancel')", "Cancel")]

    def __init__(self, title: str, message: str, buttons: list[tuple[str, str, str]]) -> None:
        super().__init__()
        self.title_text = title
        self.message = message
        self.buttons = buttons

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self.title_text, classes="dialog-title")
            yield Static(self.message, classes="dialog-body")
            with Horizontal(classes="dialog-buttons"):
                for bid, label, variant in self.buttons:
                    yield Button(label, id=bid, variant=variant, compact=True)

    def on_mount(self) -> None:
        self.query(Button).first().focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id or "cancel")


class PromptScreen(PopIn, ModalScreen[str | None]):
    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel")]

    def __init__(self, title: str, value: str = "", help: str = "", ok: str = "OK") -> None:
        super().__init__()
        self.title_text, self.value, self.help, self.ok = title, value, help, ok

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self.title_text, classes="dialog-title")
            if self.help:
                yield Static(self.help, classes="dialog-help")
            yield Input(self.value, id="prompt-input")
            with Horizontal(classes="dialog-buttons"):
                yield Button(self.ok, id="ok", variant="primary", compact=True)
                yield Button("Cancel", id="cancel", compact=True)

    def on_mount(self) -> None:
        inp = self.query_one(Input)
        inp.focus()
        # Select the name part (without extension) like file managers do.
        stem_end = self.value.rfind(".") if "." in Path(self.value).name else len(self.value)
        start = self.value.rfind("/") + 1
        if stem_end > start:
            inp.selection = (start, stem_end)

    @on(Input.Submitted)
    @on(Button.Pressed, "#ok")
    def _ok(self) -> None:
        value = self.query_one(Input).value.strip()
        self.dismiss(value or None)

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.dismiss(None)


class FilteredTree(SmoothScroll, DirectoryTree):
    def __init__(self, path: Path, kinds: str, **kwargs) -> None:
        self.kinds = kinds
        super().__init__(path, **kwargs)

    def filter_paths(self, paths: Iterable[Path]) -> Iterable[Path]:
        out = []
        for p in paths:
            if p.name.startswith("."):
                continue
            try:
                if p.is_dir():
                    out.append(p)
                elif self.kinds == "notes" and (p.suffix.lower() in NOTE_EXTS or not p.suffix):
                    out.append(p)
                elif self.kinds == "any":
                    out.append(p)
                elif self.kinds == "images" and p.suffix.lower() in IMAGE_EXTS:
                    out.append(p)
            except OSError:
                continue
        return out


class PathPicker(PopIn, ModalScreen[Path | None]):
    """Save-as / open / pick-image dialog with a folder tree and a path box."""

    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel")]

    def __init__(self, mode: str, start: Path, name: str = "", root: Path | None = None) -> None:
        super().__init__()
        self.mode = mode  # save | open | image
        self.folder = start
        self.default_name = name
        self.root = root or (start if mode == "save" else Path.home())

    def compose(self) -> ComposeResult:
        titles = {"save": "💾  Save as", "open": "📂  Open file", "image": "🖼   Insert image"}
        helps = {
            "save": "Pick a folder on the left, then type a name. End it in .txt for a plain-text file.",
            "open": "Browse to a .md or .txt file and press Enter (or type/paste its path below).",
            "image": "Pick a picture (png, jpg, gif, webp). A copy is stored with your notes.",
        }
        kinds = {"save": "dirs", "open": "any", "image": "images"}[self.mode]
        with Vertical(classes="dialog wide"):
            yield Label(titles[self.mode], classes="dialog-title")
            yield Static(helps[self.mode], classes="dialog-help")
            with Horizontal(id="picker-body"):
                yield FilteredTree(self.root, kinds, id="picker-tree")
                if self.mode == "image":
                    yield Vertical(Label("[dim]Preview[/]"), id="picker-preview")
            if self.mode == "save":
                yield Label("", id="save-folder")
                yield Input(self.default_name, id="picker-path", select_on_focus=False,
                            placeholder="File name, e.g. Meeting notes.md")
            else:
                yield Input(str(self.folder) + "/", id="picker-path", select_on_focus=False,
                            placeholder="Path to a file")
            with Horizontal(classes="dialog-buttons"):
                if self.mode != "save":
                    yield Button("⬑ Parent folder", id="up", compact=True)
                yield Button({"save": "Save", "open": "Open", "image": "Insert"}[self.mode],
                             id="ok", variant="primary", compact=True)
                yield Button("Cancel", id="cancel", compact=True)

    def on_mount(self) -> None:
        if self.mode == "save":
            self._show_folder()
            inp = self.query_one(Input)
            inp.focus()
            dot = self.default_name.rfind(".")
            if dot > 0:
                self.call_after_refresh(setattr, inp, "selection", (0, dot))
        else:
            self.query_one(FilteredTree).focus()

    def _show_folder(self) -> None:
        try:
            shown = self.folder.relative_to(self.root.parent)
        except ValueError:
            shown = self.folder
        self.query_one("#save-folder", Label).update(
            f"Folder: [b $accent]{shown}[/]   [dim](click a folder to change)[/]"
        )

    @on(Button.Pressed, "#up")
    def _up(self) -> None:
        tree = self.query_one(FilteredTree)
        tree.path = Path(tree.path).parent

    @on(DirectoryTree.DirectorySelected)
    def _dir(self, event: DirectoryTree.DirectorySelected) -> None:
        if self.mode == "save":
            self.folder = Path(event.path)
            self._show_folder()
        else:
            self.query_one(Input).value = str(event.path) + "/"

    @on(DirectoryTree.FileSelected)
    def _file(self, event: DirectoryTree.FileSelected) -> None:
        self.query_one(Input).value = str(event.path)
        if self.mode != "save":
            self._ok()

    @on(DirectoryTree.NodeHighlighted)
    async def _preview(self, event: DirectoryTree.NodeHighlighted) -> None:
        if self.mode != "image" or event.node.data is None:
            return
        path = Path(event.node.data.path)
        box = self.query_one("#picker-preview")
        if not (path.is_file() and path.suffix.lower() in IMAGE_EXTS):
            return
        await box.remove_children()
        try:
            from textual_image.widget import Image
            await box.mount(Image(str(path), classes="preview-image"))
        except Exception:
            pass
        await box.mount(Label(f"[dim]{path.name}[/]"))

    @on(Input.Submitted)
    @on(Button.Pressed, "#ok")
    def _ok(self) -> None:
        raw = self.query_one(Input).value.strip()
        if not raw or raw.endswith("/"):
            self.notify("Type a file name first" if self.mode == "save" else "Pick a file",
                        severity="warning")
            return
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = self.folder / path
        if self.mode != "save" and not path.is_file():
            self.notify(f"File not found: {path}", severity="error")
            return
        if self.mode == "save" and path.suffix.lower() not in NOTE_EXTS:
            path = path.with_name(path.name + ".md")
        self.dismiss(path)

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.dismiss(None)


class ShortcutsScreen(PopIn, ModalScreen[None]):
    BINDINGS = [Binding("escape,f1,q", "dismiss(None)", "Close")]

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog huge"):
            with Horizontal(classes="dialog-head"):
                yield Label("⌨  Keyboard shortcuts", classes="dialog-title")
                yield Input(placeholder="Search a shortcut… (e.g. bold, tab, save)", id="keys-filter", compact=True)
                yield Button("✕ Close", id="close", compact=True)
            yield SmoothVerticalScroll(Grid(id="keys-grid"), id="keys-scroll")
            yield Static("[dim]Tip: everything is also in [b]Ctrl+P[/b] — type what you want to do.[/]",
                         classes="dialog-help")

    def on_mount(self) -> None:
        self._fill("")
        self.query_one(Input).focus()

    def _fill(self, query: str) -> None:
        grid = self.query_one("#keys-grid")
        grid.remove_children()
        q = query.lower().strip()
        for group, items in SHORTCUTS:
            rows = [(k, d) for k, d in items if not q or q in k.lower() or q in d.lower() or q in group.lower()]
            if not rows:
                continue
            table = Table(box=None, show_header=False, padding=(0, 1), expand=True)
            table.add_column(style="bold", ratio=5)
            table.add_column(ratio=6)
            for k, d in rows:
                table.add_row(k, d)
            card = Vertical(Label(group, classes="keys-group"), Static(table), classes="keys-card")
            grid.mount(card)

    @on(Input.Changed)
    def _filter(self, event: Input.Changed) -> None:
        self._fill(event.value)

    @on(Button.Pressed, "#close")
    def _close(self) -> None:
        self.dismiss(None)


class SettingsScreen(PopIn, ModalScreen[None]):
    BINDINGS = [Binding("escape", "dismiss(None)", "Close")]

    def compose(self) -> ComposeResult:
        from .bigtext import font_families, graphics_supported
        from .terminal_theme import kitty_font_family

        s = self.app.settings  # type: ignore[attr-defined]
        themes = [("Terminal — my kitty colors", "terminal")] + [
            (t, t) for t in sorted(self.app.available_themes) if t != "terminal"
        ]
        term_font = kitty_font_family() or "monospace"
        fonts = [(f"Same as terminal ({term_font})", "")] + [(f, f) for f in font_families()]
        with Vertical(classes="dialog settings"):
            yield Label("⚙  Settings", classes="dialog-title")
            with SmoothVerticalScroll():
                yield Label("Look", classes="settings-section")
                with Horizontal(classes="row"):
                    yield Label("Colors", classes="row-label")
                    yield Select(themes, value=s.theme if s.theme in dict((v, k) for k, v in themes) else "terminal",
                                 allow_blank=False, id="theme", compact=True)
                with Horizontal(classes="row"):
                    yield Label("Show headings in a real big font", classes="row-label")
                    yield Switch(s.big_headings, id="big_headings")
                with Horizontal(classes="row"):
                    yield Label("Font for big headings", classes="row-label")
                    yield Select(fonts, value=s.heading_font if s.heading_font in {v for _, v in fonts} else "",
                                 allow_blank=False, id="heading_font", compact=True, type_to_search=True)
                with Horizontal(classes="row"):
                    yield Label("Open notes in", classes="row-label")
                    yield Select([("Edit mode", "edit"), ("Read mode", "read")], value=s.default_view
                                 if s.default_view in ("edit", "read") else "edit",
                                 allow_blank=False, id="default_view", compact=True)
                note = (
                    "[b]Text size[/b] — select text or a line and press [b]Ctrl+T[/b] (or the [b]Aa[/b] button): "
                    "Normal, Medium, Large or Huge. Big sizes are drawn with a real font in kitty"
                    + ("" if graphics_supported() else " [i](not available in this terminal — headings show bold)[/i]")
                    + ". Weight, color and highlight are in the same panel.\n"
                    "[b]Whole window zoom[/b] — kitty: [b]Ctrl+Shift+=[/b] / [b]Ctrl+Shift+-[/b] "
                    "(reset [b]Ctrl+Shift+Backspace[/b])."
                )
                yield Static(note, classes="settings-note")
                with Horizontal(classes="row"):
                    yield Label("Zoom the whole terminal", classes="row-label")
                    yield Button("A−", id="zoom-out", compact=True)
                    yield Button("A+", id="zoom-in", compact=True)
                    yield Button("Reset", id="zoom-reset", compact=True)
                yield Label("Editor", classes="settings-section")
                for key, label in [
                    ("animations", "Smooth animations (scroll, tabs, panels)"),
                    ("full_width", "Full width page (off = centered column)"),
                    ("autosave", "Autosave a second after you stop typing"),
                    ("show_sidebar", "Show the sidebar"),
                    ("spellcheck", "Underline misspelled words (Spanish + English)"),
                    ("autocorrect", "Fix typos automatically as you type (Ctrl+Z undoes a fix)"),
                ]:
                    with Horizontal(classes="row"):
                        yield Label(label, classes="row-label")
                        yield Switch(getattr(s, key), id=key)
                yield Label("Phone", classes="settings-section")
                with Horizontal(classes="row"):
                    yield Label("Receive photos from my phone (shows up in LocalSend as \"Notter\")",
                                classes="row-label")
                    yield Switch(s.phone_photos, id="phone_photos")
                rec = getattr(self.app, "receiver", None)
                if rec is not None and rec.running:
                    from .receiver import local_ipv4s
                    where = ", ".join(f"{ip}:{rec.port}" for ip in local_ipv4s()) or f"port {rec.port}"
                    state = f"[$success]● Ready[/] — listening on {where}"
                elif s.phone_photos:
                    state = "[$warning]● Not running[/] — turn the switch off and on again"
                else:
                    state = "[dim]● Off[/]"
                yield Static(
                    f"{state}\n"
                    "1. Phone and computer on the same Wi-Fi.\n"
                    "2. On your phone open [b]LocalSend[/b] → Send → pick photos → tap [b]Notter[/b].\n"
                    "3. Each photo appears in the open page, where your cursor is.\n"
                    "Only pictures are accepted. [b]Alt+P[/b] re-inserts photos you received earlier.",
                    classes="settings-note")
                yield Label("Storage", classes="settings-section")
                with Horizontal(classes="row"):
                    yield Label("Notes folder", classes="row-label")
                    yield Input(s.notes_dir, id="notes_dir")
            with Horizontal(classes="dialog-buttons"):
                yield Button("Done", id="done", variant="primary", compact=True)

    @on(Select.Changed)
    def _select(self, event: Select.Changed) -> None:
        if event.select.id and event.value is not Select.BLANK:
            self.app.apply_setting(event.select.id, event.value)  # type: ignore[attr-defined]

    @on(Switch.Changed)
    def _switch(self, event: Switch.Changed) -> None:
        if event.switch.id:
            self.app.apply_setting(event.switch.id, event.value)  # type: ignore[attr-defined]

    @on(Input.Submitted, "#notes_dir")
    def _dir(self, event: Input.Submitted) -> None:
        self.app.apply_setting("notes_dir", event.value)  # type: ignore[attr-defined]

    @on(Button.Pressed, "#zoom-in")
    def _zin(self) -> None:
        self.app.zoom("+1")  # type: ignore[attr-defined]

    @on(Button.Pressed, "#zoom-out")
    def _zout(self) -> None:
        self.app.zoom("-1")  # type: ignore[attr-defined]

    @on(Button.Pressed, "#zoom-reset")
    def _zreset(self) -> None:
        self.app.zoom("0")  # type: ignore[attr-defined]

    @on(Button.Pressed, "#done")
    def _done(self) -> None:
        value = self.query_one("#notes_dir", Input).value
        if value != self.app.settings.notes_dir:  # type: ignore[attr-defined]
            self.app.apply_setting("notes_dir", value)  # type: ignore[attr-defined]
        self.dismiss(None)


SIZE_KINDS = [("text", "Normal"), ("h3", "Medium"), ("h2", "Large"), ("h1", "Huge")]


class FormatPanel(PopIn, ModalScreen[None]):
    """Text style panel: style, weight, size, color and highlight. Changes apply live."""

    POP_FROM = Offset(0, 1)

    BINDINGS = [Binding("escape", "dismiss(None)", "Close")]

    def __init__(self, editor, at: Offset | None = None) -> None:
        super().__init__(classes="popup-screen")
        self.editor = editor
        self.at = at

    def compose(self) -> ComposeResult:
        with Vertical(id="fmt"):
            with Horizontal(classes="fmt-head"):
                yield Label("Aa  Text style", classes="fmt-title")
                yield Static("", id="fmt-target", classes="fmt-target")
                yield Button("✕", id="done-x", compact=True)
            yield Label("Style", classes="fmt-label")
            with Horizontal(classes="fmt-row"):
                yield Button("[b]B[/]old", id="t-bold", compact=True)
                yield Button("[i]Italic[/]", id="t-italic", compact=True)
                yield Button("[u]Underline[/]", id="t-underline", compact=True)
                yield Button("[strike]Strike[/]", id="t-strike", compact=True)
                yield Button("<code>", id="t-code", compact=True)
                yield Button("🔗 Link", id="t-link", compact=True)
            yield Label("Weight", classes="fmt-label")
            with Horizontal(classes="fmt-row"):
                yield Button("[dim]Light[/]", id="w-light", compact=True)
                yield Button("Regular", id="w-regular", compact=True)
                yield Button("[b]Bold[/]", id="w-bold", compact=True)
            yield Label("Size  [dim](whole line)[/]", classes="fmt-label")
            with Horizontal(classes="fmt-row"):
                for kind, label in SIZE_KINDS:
                    yield Button(label, id=f"s-{kind}", compact=True)
            yield Label("Text color", classes="fmt-label")
            with Horizontal(classes="fmt-row swatches"):
                yield Button("A", id="c-none", compact=True, tooltip="Default", classes="swatch")
                for i, (name, _) in enumerate(COLORS):
                    yield Button("A", id=f"c-{i}", compact=True, tooltip=name, classes="swatch")
                yield Input(placeholder="#hex", id="c-hex", compact=True, max_length=7)
            yield Label("Highlight", classes="fmt-label")
            with Horizontal(classes="fmt-row swatches"):
                yield Button("∅", id="b-none", compact=True, tooltip="No highlight", classes="swatch")
                for i, (name, _) in enumerate(BACKGROUNDS):
                    yield Button(" ", id=f"b-{i}", compact=True, tooltip=name, classes="swatch")
                yield Input(placeholder="#hex", id="b-hex", compact=True, max_length=7)
            with Horizontal(classes="fmt-row fmt-foot"):
                yield Button("Clear formatting", id="clear", compact=True)
                yield Button("Done", id="done", variant="primary", compact=True)

    def on_mount(self) -> None:
        for i, (_, hexv) in enumerate(COLORS):
            btn = self.query_one(f"#c-{i}", Button)
            btn.styles.color = hexv
            btn.styles.text_style = "bold"
        for i, (_, hexv) in enumerate(BACKGROUNDS):
            self.query_one(f"#b-{i}", Button).styles.background = hexv
        box = self.query_one("#fmt")
        w, h = 64, 22
        if self.at is not None:
            x = max(0, min(self.at.x - 4, self.size.width - w - 1))
            y = self.at.y + 2
            if y + h > self.size.height:
                y = max(0, self.at.y - h - 1)
        else:
            x, y = max(0, (self.size.width - w) // 2), max(0, (self.size.height - h) // 3)
        box.styles.offset = (x, y)
        self._sync()
        self.query_one("#t-bold", Button).focus()

    def _sync(self) -> None:
        ed = self.editor
        f = ed.current_fmt()
        kinds = {ed.blocks[i].kind for i in ed.selected_blocks()}
        for attr in ("bold", "italic", "underline", "strike", "code"):
            self.query_one(f"#t-{attr}", Button).set_class(getattr(f, attr), "-on")
        self.query_one("#t-link", Button).set_class(bool(f.link), "-on")
        weight = "bold" if f.bold else "light" if f.light else "regular"
        for w in ("light", "regular", "bold"):
            self.query_one(f"#w-{w}", Button).set_class(w == weight, "-on")
        for kind, _ in SIZE_KINDS:
            on = kinds == {kind} or (kind == "text" and not (kinds & set(HEADINGS)))
            self.query_one(f"#s-{kind}", Button).set_class(on, "-on")
        for i, (_, hexv) in enumerate(COLORS):
            self.query_one(f"#c-{i}", Button).set_class((f.color or "").lower() == hexv, "-on")
        self.query_one("#c-none", Button).set_class(not f.color, "-on")
        for i, (_, hexv) in enumerate(BACKGROUNDS):
            self.query_one(f"#b-{i}", Button).set_class((f.bg or "").lower() == hexv, "-on")
        self.query_one("#b-none", Button).set_class(not f.bg, "-on")
        target = "selected text" if ed.selection() else "what you type next"
        self.query_one("#fmt-target", Static).update(f"[dim]→ {target}[/]")

    @on(Button.Pressed)
    def _press(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        ed = self.editor
        if bid in ("done", "done-x"):
            self.dismiss(None)
            return
        if bid.startswith("t-"):
            attr = bid[2:]
            if attr == "link":
                cur = ed.current_fmt().link or "https://"

                def done(url: str | None) -> None:
                    if url is not None:
                        ed.set_link(None if url in ("", "https://") else url)
                        self._sync()

                self.app.push_screen(PromptScreen("Link", cur, "Paste a web address. Leave empty to remove the link.",
                                                  ok="Apply"), done)
                return
            ed.action_toggle(attr)
        elif bid.startswith("w-"):
            ed.set_weight(bid[2:])
        elif bid.startswith("s-"):
            kind = bid[2:]
            if kind == "text":
                for i in ed.selected_blocks():
                    if ed.blocks[i].kind in HEADINGS:
                        ed.set_kind("text")
                        break
            elif {ed.blocks[i].kind for i in ed.selected_blocks()} != {kind}:
                ed.set_kind(kind)
        elif bid == "c-none":
            ed.apply(color=None)
        elif bid.startswith("c-"):
            ed.apply(color=COLORS[int(bid[2:])][1])
        elif bid == "b-none":
            ed.apply(bg=None)
        elif bid.startswith("b-"):
            ed.apply(bg=BACKGROUNDS[int(bid[2:])][1])
        elif bid == "clear":
            ed.clear_format()
        self._sync()

    @on(Input.Submitted)
    def _hex(self, event: Input.Submitted) -> None:
        import re as _re
        value = event.value.strip()
        if not _re.fullmatch(r"#?[0-9a-fA-F]{6}|#?[0-9a-fA-F]{3}", value):
            self.notify("Use a hex color like #ff8800", severity="warning")
            return
        value = "#" + value.lstrip("#").lower()
        if len(value) == 4:
            value = "#" + "".join(c * 2 for c in value[1:])
        if event.input.id == "c-hex":
            self.editor.apply(color=value)
        else:
            self.editor.apply(bg=value)
        self._sync()

    def on_click(self, event) -> None:
        if event.widget is self:
            self.dismiss(None)


class ContextMenu(PopIn, ModalScreen[str | None]):
    """Right-click menu for the sidebar."""

    POP_FROM = Offset(0, 1)

    BINDINGS = [Binding("escape", "dismiss(None)", "Close")]

    def __init__(self, items: list[tuple[str, str]], at: Offset) -> None:
        super().__init__(classes="popup-screen")
        self.items, self.at = items, at

    def compose(self) -> ComposeResult:
        yield OptionList(*[Option(label, id=key) for key, label in self.items], id="ctx")

    def on_mount(self) -> None:
        ctx = self.query_one("#ctx")
        ctx.styles.offset = (min(self.at.x, self.size.width - 30), min(self.at.y, self.size.height - 12))
        ctx.focus()

    @on(OptionList.OptionSelected)
    def _picked(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def on_click(self, event) -> None:
        if event.widget is self:
            self.dismiss(None)
