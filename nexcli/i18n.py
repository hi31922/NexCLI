"""Interface language selection and message lookup."""

import json
import os
from pathlib import Path


LANGUAGE_NAMES = {"en": "English", "tr": "Türkçe", "fr": "Français", "ru": "Русский"}
LANGUAGES = ("system", *LANGUAGE_NAMES)
_catalog = {}


def set_language(preference="system"):
    global _catalog
    if preference not in LANGUAGES[1:]:
        configured = os.environ.get("LANGUAGE") or next(
            (os.environ[key] for key in ("LC_ALL", "LC_MESSAGES", "LANG") if os.environ.get(key)),
            "en",
        )
        candidates = (item.partition(".")[0].replace("-", "_").split("_")[0].lower()
                      for item in configured.split(":"))
        preference = next((item for item in candidates if item in LANGUAGES[1:]), "en")
    if preference != "en":
        path = Path(__file__).resolve().parent / "locale" / f"{preference}.json"
        with path.open(encoding="utf-8") as file:
            _catalog = json.load(file)
    else:
        _catalog = {}


def tr(message, **values):
    translated = _catalog.get(message, message)
    return translated.format(**values) if values else translated
