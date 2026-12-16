"""Spell checking and autocorrect in Spanish (Latin American) and English.

Uses Hunspell dictionaries (es_MX and en_US from LibreOffice) through spylls,
a pure-Python Hunspell. A word is fine if either language knows it, so you can
mix both in the same page. Words you add live in ~/.config/notter/words.txt.

Loading takes about a second and suggestions can take a moment, so callers
run `load()`, `correction()` and `suggestions()` in a worker thread.
"""
from __future__ import annotations

import re
import threading
import unicodedata
from functools import lru_cache
from pathlib import Path

from .config import CONFIG_DIR

DICTS = Path(__file__).parent / "dicts"
USER_WORDS = CONFIG_DIR / "words.txt"
LANGS = ("es", "en")
FILES = {"es": "es_MX", "en": "en_US"}

# A word: letters (accents included), with inner apostrophes ("don't").
WORD_RE = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)*")


def strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


def distance(a: str, b: str) -> int:
    """Damerau–Levenshtein distance (swapped letters count as one edit)."""
    a, b = a.lower(), b.lower()
    d = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) + 1):
        d[i][0] = i
    for j in range(len(b) + 1):
        d[0][j] = j
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[len(a)][len(b)]


def match_case(model: str, word: str) -> str:
    if model.isupper() and len(model) > 1:
        return word.upper()
    if model[:1].isupper():
        return word[:1].upper() + word[1:]
    return word


class Speller:
    def __init__(self) -> None:
        self._dicts: dict = {}
        self._lock = threading.Lock()
        self._user: set[str] = set()
        self.ignored: set[str] = set()   # this session only ("Ignore", undone autocorrects)
        self.error = ""
        self._load_user()

    # ------------------------------------------------------------ loading
    @property
    def ready(self) -> bool:
        return len(self._dicts) == len(LANGS)

    def load(self) -> None:
        """Load both dictionaries (blocking, ~1 s). Safe to call more than once."""
        with self._lock:
            if self.ready:
                return
            try:
                from spylls.hunspell import Dictionary
                for lang in LANGS:
                    self._dicts[lang] = Dictionary.from_files(str(DICTS / FILES[lang]))
            except Exception as e:  # missing files, broken install…
                self.error = str(e)
                self._dicts.clear()

    def _load_user(self) -> None:
        try:
            self._user = {w.strip().lower() for w in USER_WORDS.read_text("utf-8").splitlines() if w.strip()}
        except OSError:
            self._user = set()

    def add_word(self, word: str) -> None:
        w = word.strip().lower()
        if not w or w in self._user:
            return
        self._user.add(w)
        USER_WORDS.parent.mkdir(parents=True, exist_ok=True)
        with USER_WORDS.open("a", encoding="utf-8") as f:
            f.write(w + "\n")
        self.known.cache_clear()

    def ignore(self, word: str) -> None:
        self.ignored.add(word.lower())
        self.known.cache_clear()

    # ------------------------------------------------------------ checking
    @staticmethod
    def skip(word: str) -> bool:
        """Words we never check: very short, acronyms, mixed case like iPhone."""
        if len(word) < 2:
            return True
        if word.isupper() and len(word) > 1:
            return True
        if any(c.isupper() for c in word[1:]):
            return True
        return False

    def known_in(self, word: str, lang: str) -> bool:
        d = self._dicts.get(lang)
        if d is None:
            return True
        w = word.replace("’", "'")
        return bool(d.lookup(w) or d.lookup(w.lower()))

    @lru_cache(maxsize=20000)
    def known(self, word: str) -> bool:
        if not self.ready or self.skip(word):
            return True
        if word.lower() in self._user or word.lower() in self.ignored:
            return True
        return any(self.known_in(word, lang) for lang in LANGS)

    def misspelled(self, text: str) -> list[tuple[int, int]]:
        """Spans (start, end) of unknown words in a piece of text."""
        if not self.ready:
            return []
        out = []
        for m in WORD_RE.finditer(text):
            if not self.known(m.group()):
                out.append((m.start(), m.end()))
        return out

    def language_of(self, text: str) -> str:
        """Which language most of the known words in this text belong to ("" = can't tell)."""
        score = {lang: 0 for lang in LANGS}
        for m in WORD_RE.finditer(text):
            w = m.group()
            if self.skip(w):
                continue
            for lang in LANGS:
                if self.known_in(w, lang):
                    score[lang] += 1
        if score["es"] == score["en"]:
            return ""
        return max(LANGS, key=lambda lang: score[lang])

    # ------------------------------------------------------------ suggestions
    @lru_cache(maxsize=4000)
    def _suggest(self, word: str, lang: str) -> tuple[str, ...]:
        d = self._dicts.get(lang)
        if d is None:
            return ()
        out = []
        for s in d.suggest(word):
            out.append(s)
            if len(out) >= 6:
                break
        return tuple(out)

    def suggestions(self, word: str, context: str = "") -> list[str]:
        """Suggestions for a word, the language of the context first."""
        if not self.ready:
            return []
        first = self.language_of(context) or "es"
        langs = [first] + [lang for lang in LANGS if lang != first]
        seen, out = set(), []
        for lang in langs:
            for s in self._suggest(word, lang):
                if s.lower() not in seen:
                    seen.add(s.lower())
                    out.append(match_case(word, s) if s.islower() else s)
        return out[:8]

    def _accent_fix(self, word: str) -> str | None:
        """Spanish words missing an accent or ñ: despues → después, ano → año."""
        swaps = {"a": "á", "e": "é", "i": "í", "o": "ó", "u": "úü", "n": "ñ"}
        found = set()
        low = word.lower()
        for i, ch in enumerate(low):
            for alt in swaps.get(ch, ""):
                cand = low[:i] + alt + low[i + 1:]
                if self.known_in(cand, "es") and self._dicts.get("es") is not None:
                    found.add(cand)
        if len(found) == 1:
            return match_case(word, found.pop())
        return None

    @staticmethod
    def _sure_fix(word: str, sugg: list[str]) -> str | None:
        """Pick a fix only when one candidate clearly wins."""
        if len(word) < 3:
            return None
        near = [x for x in sugg if distance(word, x) == 1]
        if len(near) == 1 and len(word) >= 4:
            return near[0]
        swaps = [x for x in near if sorted(x.lower()) == sorted(word.lower())]
        if len(swaps) == 1:
            return swaps[0]  # swapped letters: teh → the, recieve → receive
        if not near and len(word) >= 5:
            two = [x for x in sugg if distance(word, x) == 2]
            if len(two) == 1:
                return two[0]  # nesecito → necesito
        return None

    def correction(self, word: str, context: str = "") -> str | None:
        """The fix to apply automatically, or None when we're not sure enough."""
        if "'" in word or "’" in word or not self.ready:
            return None
        if self.known(word):
            # Known only in English inside a Spanish paragraph: manana → mañana.
            low = word.lower()
            if (context and not self.skip(word) and low not in self._user and low not in self.ignored
                    and not self.known_in(word, "es") and self.language_of(context) == "es"):
                return self._accent_fix(word)
            return None
        accented = self._accent_fix(word)
        if accented:
            return accented
        lang = self.language_of(context)
        if lang:
            sugg = list(self._suggest(word, lang))
        else:  # can't tell yet: let both languages compete
            es, en = self._suggest(word, "es"), self._suggest(word, "en")
            sugg = list(dict.fromkeys(x for pair in zip(es, en) for x in pair))
            sugg += [x for x in es + en if x not in sugg]
        if not sugg:
            return None
        plain = strip_accents(word.lower())
        same_letters = [x for x in sugg if " " not in x and strip_accents(x.lower()) == plain]
        if same_letters:
            fix = same_letters[0]  # only accents or capitals change: cancion → canción
        elif word[:1].isupper():
            return None  # probably a name: never guess
        else:
            fix = self._sure_fix(word, [x for x in sugg if " " not in x and "-" not in x])
            if fix is None:
                return None
        fix = match_case(word, fix) if fix.islower() else fix
        return fix if fix != word else None


_speller: Speller | None = None


def speller() -> Speller:
    global _speller
    if _speller is None:
        _speller = Speller()
    return _speller
