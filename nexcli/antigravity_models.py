"""Model and thinking choices from Antigravity's documented CLI list."""

import re

from .antigravity import EFFORTS, MODEL_SLUG, resolve_antigravity
from .usage import cli_read


MODEL_ROW = re.compile(r"(\S+)(?:\t+| {2,})(.+)")


def parse_models(output):
    catalog = {}
    for line in output.splitlines():
        match = MODEL_ROW.fullmatch(line.strip())
        if not match:
            continue
        slug, caption = match.groups()
        if not MODEL_SLUG.fullmatch(slug):
            continue
        caption = caption.strip()
        model, _, effort = slug.rpartition("-")
        suffix = f" ({effort})"
        if model and effort in EFFORTS and caption.lower().endswith(suffix):
            entry = catalog.setdefault(model, {"displayName": caption[:-len(suffix)], "variants": {}})
            entry["variants"][effort] = slug
        else:
            entry = catalog.setdefault(slug, {"displayName": caption, "variants": {}})
            entry["nativeModel"] = slug
    for entry in catalog.values():
        variants = entry["variants"]
        if variants:
            entry.setdefault("nativeModel", next(iter(variants.values())))
        entry["supportedReasoningEfforts"] = [
            {"reasoningEffort": effort} for effort in EFFORTS if effort in variants
        ]
    return catalog


def list_models(executable=None):
    command = resolve_antigravity(executable)
    if not command:
        return {}
    return parse_models(cli_read([command, "models"]))
