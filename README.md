# Notter

Notter is a notebook that runs in your terminal. You write on a real page: bold looks bold,
headings are big, to-dos are checkboxes. There is no markup to type or read.

![Notter](screenshots/notter.png)

## What it does

- **Pages, folders and tabs** — keep your notes in folders shown in a sidebar and open
  several pages at once in tabs.
- **Blocks** — type `/` to add headings, to-dos, lists, quotes, callouts, code, dividers,
  images and links. Quick starts while typing: `# `, `- `, `[] `, `1. `, `> `, `---`.
- **Text style** — `Ctrl+T` (or the **Aa Style** button) changes weight, size, text color and
  highlight, plus bold, italic, underline, strikethrough, code and links.
- **Spelling in Spanish and English** — obvious typos are fixed as you finish each word
  (`tambien` → `también`, `teh` → `the`), in either language, even mixed in the same page.
  `Ctrl+Z` undoes a fix. Words Notter doesn't know are underlined in red; right-click one
  for suggestions, to add it to your dictionary or to ignore it.
- **Big headings** — in kitty, headings are drawn with a real font at a larger size.
  Pick the font in Settings. Other terminals show bold headings.
- **Your terminal's colors** — Notter uses your terminal colors and keeps its background,
  opacity and blur. It follows along when you change your theme.
- **Pictures** — paste a screenshot (`Ctrl+V`), drop an image file, or press `Alt+M`.
- **Photos from your phone** — while Notter is open, it shows up as a device called
  **Notter** in the LocalSend app on your phone (same Wi-Fi). Send a photo and it appears
  in the open page, where your cursor is. Only pictures are accepted.
- **Picks up where you left off** — open tabs, the cursor in each page and the folders you
  had open come back every time. Recent pages are listed in the sidebar and on the start screen.
- **Everyday shortcuts** — `Ctrl+S` save, `Ctrl+Shift+S` save as, `Ctrl+C/X/V`, `Ctrl+Z/Y`,
  `Ctrl+F` find & replace, `Ctrl+P` search all notes, `Ctrl+R` read mode.
  Press **F1** (or **? Keys**) any time to see them all.
- **Smooth motion** — scrolling, tabs, the sidebar and dialogs animate. You can turn it off
  in Settings.

## How it works

- Your notes live in `~/Notes`. Each page is a `.md` file (with a little inline HTML for
  colors and underline), so it stays readable in any text editor.
- `.txt` files open and save as plain text.
- Pictures are copied into `~/Notes/.assets/`, next to your pages.
- Spelling uses Hunspell dictionaries for Latin American Spanish (es_MX) and US English,
  included with Notter. Words you add are saved in `~/.config/notter/words.txt`.
  Turn underlining or autocorrect off in Settings → Editor.
- Settings live in `~/.config/notter/config.json`, or change them from the ⚙ button.
- Photos from the phone are received over your local network using the LocalSend protocol.
  You can turn this off in Settings → Phone.

```bash
notter                 # your notes (~/Notes)
notter idea.txt        # open a file
notter ~/Work/notes    # show another folder in the sidebar
```

## Install

On Arch Linux, run:

```bash
curl -fsSL https://raw.githubusercontent.com/ZM-Omar/notter/main/install.sh | bash
```

Or from a copy of this repository:

```bash
git clone https://github.com/ZM-Omar/notter
cd notter
./install.sh
```

Then open a new terminal and run `notter`. It also appears in your app launcher.

Optional extras: `kitty` (big headings and inline pictures), `wl-clipboard` or `xclip`
(clipboard), and the LocalSend app on your phone.

To uninstall: `./install.sh --uninstall`. Your notes in `~/Notes` are kept.

## License

MIT. The spelling dictionaries in `src/notter/dicts/` keep their own licenses: the Spanish
dictionary from the RLA-ES project (GPL 3, LGPL 3 or MPL 1.1, your choice) and the English
dictionary from SCOWL (BSD-style). See the license files next to them.
