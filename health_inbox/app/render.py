"""Tiny HTML templating on `string.Template`.

Templates live in `templates/` and use `$name` placeholders. Every value is
HTML-escaped on substitution unless it is already `Safe`, which is what
`render()` returns, so nested templates compose without double escaping.
"""

from __future__ import annotations

import html
import os
from functools import lru_cache
from string import Template
from typing import Iterable

_TEMPLATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")


class Safe(str):
    """Markup that is already escaped."""


def esc(value) -> Safe:
    if isinstance(value, Safe):
        return value
    if value is None:
        return Safe("")
    return Safe(html.escape(str(value), quote=True))


def join(parts: Iterable, separator: str = "") -> Safe:
    return Safe(separator.join(esc(part) for part in parts))


@lru_cache(maxsize=None)
def _template(name: str) -> Template:
    with open(os.path.join(_TEMPLATE_DIR, name), encoding="utf-8") as fh:
        return Template(fh.read())


def render(template: str, /, **context) -> Safe:
    """Fill the named template. `template` is positional-only so that a
    placeholder may itself be called `template` or `name`."""
    values = {key: esc(value) for key, value in context.items()}
    return Safe(_template(template).substitute(values))


def options(choices: Iterable[tuple[str, str]], selected: str | None = None) -> Safe:
    """<option> elements for (value, label) pairs."""
    return join(
        Safe(
            f'<option value="{esc(value)}"{" selected" if str(value) == str(selected) else ""}>'
            f"{esc(label)}</option>"
        )
        for value, label in choices
    )
