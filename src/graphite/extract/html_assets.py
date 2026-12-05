"""The scripts and stylesheets an HTML page loads by tag (channel round 355).

`<script src>` and `<link rel="stylesheet" href>` are where a static page says
which files it loads. This module reads those tags and decides, for each, which
file of the repository it names -- if exactly one.

Read with the standard library's `html.parser`, which accepts malformed markup
without raising; nothing here runs or fetches anything.
"""
from __future__ import annotations

import posixpath
import re
from html.parser import HTMLParser
from typing import Collection
from urllib.parse import unquote

#: A URL scheme (`https:`, `data:`, a drive letter) or a protocol-relative
#: `//host`: another origin, never a path into this repository.
_NOT_A_PATH = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:|//")

#: A template expression. The path is whatever the template makes it at render
#: time, so the text names no file and is not a local reference that was missed.
_TEMPLATE_MARKERS = ("{{", "{%", "<%", "${")


class _AssetTags(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.refs: list[tuple[str, int]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # The first of a repeated attribute is the one a browser keeps.
        values = {name: value for name, value in reversed(attrs) if value is not None}
        if tag == "script":
            url = values.get("src")
        elif tag == "link" and "stylesheet" in values.get("rel", "").lower().split():
            url = values.get("href")
        else:
            return
        if url and url.strip():
            self.refs.append((url, self.getpos()[0]))


def asset_references(source: bytes) -> list[tuple[str, int]]:
    """`(url, line)` for each script and stylesheet tag, in document order."""
    parser = _AssetTags()
    parser.feed(source.decode("utf-8", errors="replace"))
    parser.close()
    return parser.refs


def resolve_asset(rel_path: str, url: str, rel_paths: Collection[str]) -> tuple[str | None, str | None]:
    """Which file of the repository `url`, written in the page `rel_path`, names.

    * `(file, None)`: exactly one file.
    * `(None, name)`: a local path that names no single file; `name` is its
      last segment, which is all that can be said about what it meant.
    * `(None, None)`: not a path into this repository at all (another origin, a
      template expression, a path above the repository root, a folder).

    A relative path is read from the page's own folder. A root-absolute path
    (`/app.js`) is read from the site's root, and nothing in the page says
    which folder that is: every folder the page sits under is tried, and the
    path is bound only when exactly one of them holds it. Two answers is no
    answer; guessing the nearest would be a confident wrong edge.
    """
    text = url.strip()
    if not text or _NOT_A_PATH.match(text) or any(marker in text for marker in _TEMPLATE_MARKERS):
        return None, None
    text = unquote(re.split(r"[?#]", text, maxsplit=1)[0])
    name = posixpath.basename(text)
    if not name:
        return None, None
    page_dir = posixpath.dirname(rel_path)
    if text.startswith("/"):
        tail = text.lstrip("/")
        folders = [page_dir]
        while folders[-1]:
            folders.append(posixpath.dirname(folders[-1]))
        hits = sorted(
            {
                candidate
                for folder in folders
                if (candidate := posixpath.normpath(posixpath.join(folder, tail))) in rel_paths
            }
        )
        return (hits[0], None) if len(hits) == 1 else (None, name)
    path = posixpath.normpath(posixpath.join(page_dir, text))
    if path == ".." or path.startswith("../"):
        return None, None
    return (path, None) if path in rel_paths else (None, name)
