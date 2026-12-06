"""An HTML page is linked to the scripts and stylesheets it loads (channel round 355).

In a site of static pages, `<script src>` and `<link rel="stylesheet" href>` are
the only place "which pages load this file" is written. They made no edge, so
`impact` on a browser script answered "none found" for every one of them.

A reference that names exactly one file of the repository is an `imports` edge
from the page to that file. One that could be local but names no single file
makes no edge and is kept by name on the page's node, so an answer about a file
of that name says the absence is not proof.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from graphite.answer_contract import (
    UNRESOLVED_ASSET_CODE,
    build_answer_block,
    empty_marker,
    unresolved_asset_touches,
)
from graphite.cache import Cache
from graphite.config import Config
from graphite.context import _reverse_impact
from graphite.extract.ast import _plain_file_node_id, extract_all
from graphite.graph import build_graph
from graphite.ingest import collect_files


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _extract(root: Path, cache: Cache | None = None):
    cfg = Config(workers=1, cache_dir=root / ".cache" / "graphite")
    return extract_all(collect_files(root, cfg), cfg, cache)


def _loads(result, page: str) -> set[str]:
    """Files `page` imports, as repository paths."""
    by_id = {n["id"]: n.get("source_file") for n in result.nodes if n["kind"] == "file"}
    source = _plain_file_node_id(page)
    return {
        by_id.get(e["target"], f"<unbound {e['target']}>")
        for e in result.edges
        if e["relation"] == "imports" and e["source"] == source
    }


def _unresolved(result, page: str) -> list[str]:
    node = next(n for n in result.nodes if n["id"] == _plain_file_node_id(page))
    return list(node.get("unresolved_assets", ()))


def _page(*tags: str) -> str:
    return "<!doctype html>\n<html>\n<head>\n" + "\n".join(tags) + "\n</head>\n<body></body>\n</html>\n"


def test_a_relative_script_is_an_edge_from_the_page(tmp_path: Path) -> None:
    _write(tmp_path / "site" / "index.html", _page('<script src="js/app.js"></script>'))
    _write(tmp_path / "site" / "js" / "app.js", "function go() {}\n")

    result = _extract(tmp_path)

    assert _loads(result, "site/index.html") == {"site/js/app.js"}
    assert _unresolved(result, "site/index.html") == []
    edge = next(e for e in result.edges if e["relation"] == "imports" and e["source_file"] == "site/index.html")
    assert (edge["confidence"], edge["source_location"]) == ("EXACT_IMPORT", "L4")


def test_the_reported_page_is_linked_to_its_root_absolute_script(tmp_path: Path) -> None:
    """Round 355's own fixture: the tag carries other attributes, and `/widget.js`
    is served from the folder the page sits in."""
    _write(
        tmp_path / "bytes-website" / "public" / "404.html",
        _page('<script data-cfasync="false" src="/widget.js" data-client-id="default"></script>'),
    )
    _write(tmp_path / "bytes-website" / "public" / "widget.js", "function chat() {}\n")

    result = _extract(tmp_path)

    assert _loads(result, "bytes-website/public/404.html") == {"bytes-website/public/widget.js"}
    g = build_graph(result.nodes, result.edges)
    impact = _reverse_impact(g, [_plain_file_node_id("bytes-website/public/widget.js")], depth=2)
    assert impact["impacted_files"] == ["bytes-website/public/404.html"]


def test_a_stylesheet_link_is_an_edge_and_other_links_are_not(tmp_path: Path) -> None:
    _write(
        tmp_path / "index.html",
        _page(
            '<link rel="stylesheet" href="css/site.css">',
            '<link REL="alternate StyleSheet" HREF="css/print.css">',
            '<link rel="icon" href="css/icon.css">',
            '<link href="css/norel.css">',
        ),
    )
    for name in ("site", "print", "icon", "norel"):
        _write(tmp_path / "css" / f"{name}.css", "body {}\n")

    result = _extract(tmp_path)

    assert _loads(result, "index.html") == {"css/site.css", "css/print.css"}
    assert _unresolved(result, "index.html") == []


def test_a_query_or_fragment_or_escape_does_not_hide_the_file(tmp_path: Path) -> None:
    _write(
        tmp_path / "index.html",
        _page(
            '<script src="app.js?v=3"></script>',
            '<script src="./lib/util.js#top"></script>',
            '<script src="my%20file.js"></script>',
        ),
    )
    _write(tmp_path / "app.js", "var a;\n")
    _write(tmp_path / "lib" / "util.js", "var b;\n")
    _write(tmp_path / "my file.js", "var c;\n")

    assert _loads(_extract(tmp_path), "index.html") == {"app.js", "lib/util.js", "my file.js"}


@pytest.mark.parametrize(
    "src",
    [
        "https://cdn.example/app.js",
        "//cdn.example/app.js",
        "data:text/javascript,alert(1)",
        "{{ static('app.js') }}",
        "{% static 'app.js' %}",
        "<%= asset %>/app.js",
        "${base}/app.js",
        "../../outside/app.js",
        "",
    ],
)
def test_a_reference_that_cannot_name_a_repository_file_is_neither_edge_nor_miss(tmp_path: Path, src: str) -> None:
    """Another origin, a template expression or a path above the repository is
    not a local file the graph failed to find, so it must not hedge any answer."""
    _write(tmp_path / "site" / "index.html", _page(f'<script src="{src}"></script>'))
    _write(tmp_path / "site" / "app.js", "var a;\n")

    result = _extract(tmp_path)

    assert _loads(result, "site/index.html") == set()
    assert _unresolved(result, "site/index.html") == []


def test_a_root_absolute_path_two_folders_answer_to_is_refused(tmp_path: Path) -> None:
    """Nothing in the page says which folder is the site root. Both `site/` and
    `site/docs/` hold an `app.js`, so `/app.js` names no single file."""
    _write(tmp_path / "site" / "docs" / "page.html", _page('<script src="/app.js"></script>'))
    _write(tmp_path / "site" / "docs" / "app.js", "var a;\n")
    _write(tmp_path / "site" / "app.js", "var b;\n")

    result = _extract(tmp_path)

    assert _loads(result, "site/docs/page.html") == set()
    assert _unresolved(result, "site/docs/page.html") == ["app.js"]


def test_a_local_reference_to_no_file_is_kept_by_name(tmp_path: Path) -> None:
    _write(
        tmp_path / "index.html",
        _page('<script src="js/gone.js"></script>', '<script src="/built/app.js"></script>', '<script src="js/gone.js"></script>'),
    )

    result = _extract(tmp_path)

    assert _loads(result, "index.html") == set()
    assert _unresolved(result, "index.html") == ["app.js", "gone.js"]


def test_a_page_without_such_tags_is_what_it_was(tmp_path: Path) -> None:
    _write(tmp_path / "index.html", _page("<script>var inline = 1;</script>", "<title>t</title>"))

    result = _extract(tmp_path)

    node = next(n for n in result.nodes if n["id"] == _plain_file_node_id("index.html"))
    assert node == {"id": node["id"], "kind": "file", "name": "index.html", "source_file": "index.html"}
    assert not [e for e in result.edges if e["source_file"] == "index.html"]


def test_malformed_markup_does_not_fail_the_file(tmp_path: Path) -> None:
    _write(tmp_path / "index.html", '<script src="app.js"\n<<<< </scr <link rel=stylesheet href=>')
    _write(tmp_path / "app.js", "var a;\n")

    result = _extract(tmp_path)

    assert not result.error
    assert any(n["id"] == _plain_file_node_id("index.html") for n in result.nodes)


def test_a_parser_failure_is_reported_as_a_parse_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Like every other language: recorded against the file, never swallowed."""
    import graphite.extract.ast as ast_module

    def boom(source: bytes):
        raise ValueError("no markup today")

    monkeypatch.setattr(ast_module, "asset_references", boom)
    _write(tmp_path / "index.html", _page('<script src="app.js"></script>'))

    result = _extract(tmp_path)

    assert [(e["subject"], "no markup today" in str(e)) for e in result.errors] == [("index.html", True)]


def test_adding_the_script_later_rebinds_the_unchanged_page(tmp_path: Path) -> None:
    """What a page's tags bind to depends on which files exist, so a cached
    extraction of the page must not outlive a change to the file set."""
    cfg = Config(workers=1, cache_dir=tmp_path / ".cache" / "graphite")
    cache = Cache(cfg.cache_dir, cfg.cache_version, engine="test-engine")
    _write(tmp_path / "index.html", _page('<script src="app.js"></script>'))

    before = _extract(tmp_path, cache)
    _write(tmp_path / "app.js", "var a;\n")
    after = _extract(tmp_path, cache)

    assert (_loads(before, "index.html"), _unresolved(before, "index.html")) == (set(), ["app.js"])
    assert (_loads(after, "index.html"), _unresolved(after, "index.html")) == ({"app.js"}, [])


def _answer(root: Path, target: str):
    result = _extract(root)
    g = build_graph(result.nodes, result.edges)
    node = _plain_file_node_id(target)
    impact = _reverse_impact(g, [node], depth=2)
    return build_answer_block(
        g,
        relations=("calls", "imports"),
        languages=["javascript"],
        total=len(impact["impacted_files"]),
        targets=[node],
    )


def _site_with_calls(root: Path) -> None:
    """Enough bound JavaScript that the answer's cells are measured and healthy."""
    _write(root / "site" / "lib.js", "export function helper() { return 1; }\n")
    _write(root / "site" / "main.js", "import { helper } from './lib.js';\nexport function run() { return helper(); }\n")


def test_an_answer_about_a_file_an_unresolved_tag_may_name_is_not_decision_grade(tmp_path: Path) -> None:
    _site_with_calls(tmp_path)
    _write(tmp_path / "site" / "docs" / "page.html", _page('<script src="/widget.js"></script>'))
    _write(tmp_path / "site" / "docs" / "widget.js", "var a;\n")
    _write(tmp_path / "site" / "widget.js", "var b;\n")

    block = _answer(tmp_path, "site/widget.js")

    assert block is not None and block["grade"] == "advisory", block
    assert UNRESOLVED_ASSET_CODE in [c["code"] for c in block["caveats"]]
    assert "HTML" in empty_marker(block) and "UNVERIFIED" in empty_marker(block)


def _graph_with_an_unresolved_tag(target_source_file: object):
    import networkx as nx

    g = nx.DiGraph()
    g.add_node("page", kind="file", source_file="site/page.html", unresolved_assets=["widget.js"])
    g.add_node("target", kind="file", source_file=target_source_file)
    return g


def test_a_target_the_graph_does_not_hold_is_not_touched() -> None:
    """A target id absent from the graph names no file, so nothing can load it."""
    g = _graph_with_an_unresolved_tag("site/widget.js")

    assert unresolved_asset_touches(g, ["absent", None]) is False
    assert unresolved_asset_touches(g, ["absent", "target"]) is True


@pytest.mark.parametrize("source_file", [None, "", 7, ["site/widget.js"]])
def test_a_target_without_a_file_path_is_not_touched(source_file: object) -> None:
    """A node read from a hand-edited or damaged graph.json may carry anything
    as its file; only a non-empty string names one."""
    g = _graph_with_an_unresolved_tag(source_file)

    assert unresolved_asset_touches(g, ["target"]) is False


def test_an_answer_about_any_other_file_carries_no_such_caveat(tmp_path: Path) -> None:
    """A conditional caveat is absent where it does not apply, so its presence means something."""
    _site_with_calls(tmp_path)
    _write(tmp_path / "site" / "page.html", _page('<script src="js/gone.js"></script>', '<script src="widget.js"></script>'))
    _write(tmp_path / "site" / "widget.js", "var a;\n")

    for target in ("site/widget.js", "site/lib.js"):
        block = _answer(tmp_path, target)
        assert block is not None
        assert UNRESOLVED_ASSET_CODE not in [c["code"] for c in block["caveats"]], target
