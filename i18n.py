"""Translations for the PC app (tray flyout, notifications, the /qr page).

Texts are looked up by their English wording, so anything without a translation simply
shows in English. The tables live in lang/pc.json (and lang/phone.json for the phone pages):
    {"de": {"Server is off": "Server ist aus", "{n} device": ["{n} Gerät", "{n} Geräte"]}, ...}
A list holds plural forms, in the order plural_index() returns for that language.
"""

import ctypes
import json
import locale
from pathlib import Path

HERE = Path(__file__).resolve().parent
LANGS = {                       # code -> name in that language (for the Settings dropdown)
    "en": "English",
    "de": "Deutsch",
    "fr": "Français",
    "es": "Español",
    "nl": "Nederlands",
    "ru": "Русский",
    "uk": "Українська",
}

_tables = {}
_lang = "en"


def _load():
    global _tables
    try:
        _tables = json.loads((HERE / "lang" / "pc.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _tables = {}


def windows_language():
    """The Windows display language, as one of LANGS (English if it isn't one of them)."""
    try:
        langid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
        code = (locale.windows_locale.get(langid) or "en").split("_")[0].lower()
    except Exception:
        code = "en"
    return code if code in LANGS else "en"


def set_language(code):
    """code: one of LANGS, or "" for the Windows language."""
    global _lang
    if not _tables:
        _load()
    _lang = code if code in LANGS else windows_language()


def current():
    return _lang


def plural_index(lang, n):
    n = abs(int(n))
    if lang in ("ru", "uk"):     # one / few / many
        if n % 10 == 1 and n % 100 != 11:
            return 0
        if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
            return 1
        return 2
    if lang == "fr":             # 0 and 1 are singular in French
        return 0 if n <= 1 else 1
    return 0 if n == 1 else 1


def _(text, **args):
    """Translate an English text and fill in {placeholders}."""
    found = _tables.get(_lang, {}).get(text)
    out = found if isinstance(found, str) and found else text
    return out.format(**args) if args else out


def _n(singular, plural, n, **args):
    """Plural-aware: _n("{n} device", "{n} devices", 3)."""
    forms = _tables.get(_lang, {}).get(singular)
    if isinstance(forms, list) and forms:
        out = forms[min(plural_index(_lang, n), len(forms) - 1)]
    else:
        out = singular if n == 1 else plural
    return out.format(n=n, **args)


set_language("")
