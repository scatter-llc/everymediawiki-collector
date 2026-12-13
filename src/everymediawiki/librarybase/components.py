"""Which Librarybase item an extension or skin is.

Wikis report a component by name, which varies ("Page Forms", "PageForms"),
and often by a URL. A component is identified by its mediawiki.org page when
the URL names one, else by its name folded to lowercase without spaces,
underscores or dashes. ``lb_component`` maps both kinds of key to items.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from urllib.parse import unquote, urlsplit

from sqlalchemy import Engine
from sqlalchemy.dialects.postgresql import insert

from ..schema import lb_component

_MWO = re.compile(r"^(www\.)?mediawiki\.org$")
_FOLD = re.compile(r"[\s_\-]+")
KINDS = ("extension", "skin")


def page_title(url: str | None) -> str | None:
    """The ``Extension:`` or ``Skin:`` page a URL points at on mediawiki.org.

    >>> page_title("https://www.mediawiki.org/wiki/Special:MyLanguage/Extension:Page_Forms/de")
    'Extension:Page Forms'
    >>> page_title("https://github.com/x/y") is None
    True
    """
    if not url:
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    path = unquote(parts.path)
    if not _MWO.match(parts.netloc.lower()) or not path.startswith("/wiki/"):
        return None
    title = path[len("/wiki/"):].replace("_", " ").strip().removeprefix("Special:MyLanguage/")
    ns, sep, rest = title.partition(":")
    rest = rest.split("/")[0].strip()
    if not sep or ns not in ("Extension", "Skin") or not rest:
        return None
    return f"{ns}:{rest[0].upper()}{rest[1:]}"


def fold(name: str) -> str:
    """
    >>> fold("Page Forms") == fold("page_forms") == fold("PageForms")
    True
    """
    return _FOLD.sub("", name).lower()


def keys(kind: str, name: str, url: str | None) -> list[str]:
    """Keys to look a component up by, best first."""
    out = []
    if page := page_title(url):
        out.append(f"page:{page}")
    out.append(f"name:{kind}:{fold(name)}")
    return out


def resolve(mapping: Mapping[str, str], kind: str, name: str, url: str | None) -> str | None:
    for key in keys(kind, name, url):
        if key in mapping:
            return mapping[key]
    return None


def import_map(engine: Engine, entries: Iterable[Mapping]) -> int:
    """Store component items. Each entry has ``qid``, ``kind``, and ``page`` (or None) and
    ``names`` (the names wikis report it by). Existing keys are kept; returns keys added."""
    rows = {}
    for e in entries:
        kind, qid = e["kind"], e["qid"]
        if kind not in KINDS:
            raise ValueError(f"unknown component kind {kind!r}")
        if e.get("page"):
            rows.setdefault(f"page:{e['page']}", (qid, kind))
        for name in e.get("names") or ():
            rows.setdefault(f"name:{kind}:{fold(name)}", (qid, kind))
    if not rows:
        return 0
    with engine.begin() as conn:
        result = conn.execute(
            insert(lb_component).on_conflict_do_nothing(index_elements=["key"]).returning(lb_component.c.key),
            [{"key": k, "qid": q, "kind": kind} for k, (q, kind) in rows.items()],
        )
        return len(result.fetchall())


def load_map(engine: Engine) -> dict[str, str]:
    with engine.connect() as conn:
        return {k: q for k, q in conn.execute(lb_component.select().with_only_columns(
            lb_component.c.key, lb_component.c.qid))}


def read_entries(path: Path) -> list[dict]:
    return json.loads(path.read_text())
