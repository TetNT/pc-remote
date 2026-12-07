"""Turn pc_texts.py and phone_texts.py into pc.json and phone.json (what the app reads).

    python lang/build.py

Checks that every translation keeps the {placeholders} of its English text and that
plurals have the right number of forms (ru/uk: 3, the others: 2).
"""

import importlib
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
FORMS = {"ru": 3, "uk": 3}


def build(name):
    mod = importlib.import_module(name + "_texts")
    out = {lang: {} for lang in mod.COLUMNS}
    problems = []
    names = lambda s: set(re.findall(r"\{(\w+)\}", s))
    for row in mod.ROWS:
        plural = isinstance(row[0], tuple)
        key = row[0][0] if plural else row[0]
        if len(row) != len(mod.COLUMNS) + 1:
            problems.append(f"{key!r}: {len(row) - 1} translations")
        for lang, text in zip(mod.COLUMNS, row[1:]):
            if not text:
                continue
            for form in (text if plural else [text]):
                want = names(key) | (names(row[0][1]) if plural else set())
                if names(form) - want or (not plural and names(form) != want):
                    problems.append(f"{lang} {key!r}: placeholders differ in {form!r}")
            if plural and len(text) != FORMS.get(lang, 2):
                problems.append(f"{lang} {key!r}: {len(text)} plural forms")
            out[lang][key] = text
    if problems:
        print("\n".join(problems))
        sys.exit(1)
    (HERE / f"{name}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{name}.json: {len(mod.ROWS)} texts")


if __name__ == "__main__":
    build("pc")
    build("phone")
