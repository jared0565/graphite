"""A Python function passed as a VALUE is a `references` edge (channel rounds 303, 362).

`functools.partial(generate, p)`, `threading.Timer(5, watchdog)` and
`_run(cmd_x, repo)` made no edge at all, so `callers` listed only the direct
calls and graded the short list `decision_grade`: a non-empty answer reads as
a complete one. The value use is now an edge, bound through the same lexical
resolver a call of that spelling is bound through, and kept only where it ends
at a function.

Spec: docs/superpowers/specs/2026-10-04-python-value-references-design.md.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from graphite import query as query_module
from graphite.answer_contract import CAVEAT_REGISTRY
from graphite.config import Config
from graphite.debt import debt_report
from graphite.extract.ast import ExtractionResult, _merge, extract_all
from graphite.graph import build_graph
from graphite.health import resolution_health
from graphite.ingest import collect_files
from graphite.query import build_plan, execute_plan, query

TAG = "PY_VALUE_REFERENCE"
CODE = "python-value-reference"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _extract(tmp_path: Path) -> ExtractionResult:
    cfg = Config(workers=1, cache_dir=tmp_path / ".cache" / "graphite")
    return extract_all(collect_files(tmp_path, cfg), cfg)


def _names(result: ExtractionResult) -> dict[str, str]:
    """node id -> qualname for a function, the file's path for a file."""
    return {
        n["id"]: n.get("qualname") or n.get("source_file") or n["id"]
        for n in result.nodes
    }


def _references(result: ExtractionResult) -> set[tuple[str, str]]:
    """(source, target) of every value reference, each end by its readable name."""
    names = _names(result)
    return {
        (names.get(e["source"], e["source"]), names.get(e["target"], e["target"]))
        for e in result.edges
        if e.get("relation") == "references"
    }


def _one_file(tmp_path: Path, text: str) -> ExtractionResult:
    _write(tmp_path / "mod.py", text)
    return _extract(tmp_path)


# --- every value position ------------------------------------------------------

HEAD = "def handler():\n    pass\n\ndef register(*a, **k):\n    pass\n\n"

POSITIONS = {
    "positional argument": "    register(handler)\n",
    "keyword argument": "    register(cb=handler)\n",
    "assignment": "    x = handler\n",
    "annotated assignment": "    x: object = handler\n",
    "walrus": "    if (y := handler):\n        pass\n",
    "return": "    return handler\n",
    "yield": "    yield handler\n",
    "list element": "    return [handler]\n",
    "tuple element": "    return (handler, 1)\n",
    "set element": "    return {handler}\n",
    "bare tuple": "    return handler, 1\n",
    "dict value": "    return {'k': handler}\n",
    "lambda body": "    return lambda: handler\n",
    "conditional, taken": "    return handler if c else None\n",
    "conditional, else": "    return None if c else handler\n",
    "boolean operand": "    return c or handler\n",
    "comprehension body": "    return [handler for _ in range(3)]\n",
    "in parentheses": "    register((handler))\n",
    "nested container": "    return {'k': [handler]}\n",
}


@pytest.mark.parametrize("body", POSITIONS.values(), ids=POSITIONS.keys())
def test_a_function_in_a_value_position_is_a_reference(tmp_path: Path, body: str) -> None:
    result = _one_file(tmp_path, f"{HEAD}def user(c=None):\n{body}")
    assert ("user", "handler") in _references(result)


def test_the_edge_says_where_and_how(tmp_path: Path) -> None:
    result = _one_file(tmp_path, f"{HEAD}def user():\n    register(handler)\n")
    (edge,) = [e for e in result.edges if e.get("relation") == "references"]
    assert edge["confidence"] == TAG
    assert edge["source_file"] == "mod.py"
    assert edge["source_location"] == "L8"


NOT_VALUES = {
    "a call": "    handler()\n",
    "an attribute of it": "    return handler.__name__\n",
    "augmented assignment": "    x = 0\n    x += handler\n",
    "a comparison": "    return handler is None\n",
    "a dict key": "    return {handler: 1}\n",
    "a condition": "    return 1 if handler else 2\n",
    "a splat": "    register(*handler)\n",
    "a subscript": "    return handler[0]\n",
}


@pytest.mark.parametrize("body", NOT_VALUES.values(), ids=NOT_VALUES.keys())
def test_a_use_that_is_not_a_value_position_is_no_reference(tmp_path: Path, body: str) -> None:
    result = _one_file(tmp_path, f"{HEAD}def user():\n{body}")
    assert _references(result) == set()


# --- what the name denotes -----------------------------------------------------

def test_a_parameter_of_the_name_is_a_local_value(tmp_path: Path) -> None:
    result = _one_file(tmp_path, f"{HEAD}def user(handler):\n    register(handler)\n")
    assert _references(result) == set()


def test_a_local_assignment_of_the_name_is_a_local_value(tmp_path: Path) -> None:
    result = _one_file(
        tmp_path, f"{HEAD}def user():\n    handler = make()\n    register(handler)\n"
    )
    assert _references(result) == set()


def test_a_name_the_module_binds_twice_is_refused(tmp_path: Path) -> None:
    result = _one_file(
        tmp_path,
        f"{HEAD}handler = register(handler)\n\ndef user():\n    register(handler)\n",
    )
    assert _references(result) == set()


def test_a_class_passed_as_a_value_is_no_reference(tmp_path: Path) -> None:
    result = _one_file(tmp_path, f"{HEAD}class K:\n    pass\n\ndef user():\n    register(K)\n")
    assert _references(result) == set()


def test_a_method_named_bare_in_its_class_body_is_no_reference(tmp_path: Path) -> None:
    result = _one_file(
        tmp_path,
        "class C:\n    def on_tick(self):\n        pass\n    signals = {'tick': on_tick}\n",
    )
    assert _references(result) == set()


def test_a_method_value_on_self_is_no_reference(tmp_path: Path) -> None:
    result = _one_file(
        tmp_path,
        f"{HEAD}class C:\n    def run(self):\n        pass\n"
        "    def go(self):\n        register(self.run)\n",
    )
    assert _references(result) == set()


def test_an_external_name_and_a_builtin_make_no_edge_and_no_node(tmp_path: Path) -> None:
    without = _one_file(tmp_path, f"{HEAD}from os import getcwd\n\ndef user():\n    pass\n")
    result = _one_file(
        tmp_path,
        f"{HEAD}from os import getcwd\n\ndef user():\n    register(getcwd)\n    register(len)\n",
    )
    assert _references(result) == set()
    g, bare = build_graph(result.nodes, result.edges), build_graph(without.nodes, without.edges)
    assert set(g.nodes) == set(bare.nodes)


def test_a_nested_definition_is_referenced_by_the_function_it_is_in(tmp_path: Path) -> None:
    result = _one_file(
        tmp_path, f"{HEAD}def outer():\n    def cb():\n        pass\n    register(cb)\n"
    )
    assert _references(result) == {("outer", "outer.cb")}


def test_a_module_level_use_is_referenced_by_the_file(tmp_path: Path) -> None:
    result = _one_file(tmp_path, f"{HEAD}HANDLERS = {{'a': handler}}\n")
    assert _references(result) == {("mod.py", "handler")}


def test_a_default_is_resolved_where_the_def_is_written(tmp_path: Path) -> None:
    # The parameter is named like the function: inside `user` the name is the
    # parameter, but a default is evaluated outside it.
    result = _one_file(tmp_path, f"{HEAD}def user(handler=handler):\n    pass\n")
    assert _references(result) == {("user", "handler")}


def test_a_decorator_argument_is_resolved_where_the_def_is_written(tmp_path: Path) -> None:
    result = _one_file(
        tmp_path,
        f"{HEAD}def outer():\n    @register(handler)\n    def inner(handler):\n        pass\n",
    )
    assert _references(result) == {("outer", "handler")}


def test_a_name_assigned_from_the_function_denotes_it(tmp_path: Path) -> None:
    # As a call of `g` is a call of `handler` (#90).
    result = _one_file(tmp_path, f"{HEAD}g = handler\n\ndef user():\n    register(g)\n")
    assert ("user", "handler") in _references(result)


# --- across files --------------------------------------------------------------

def _package(tmp_path: Path, routes: str) -> ExtractionResult:
    _write(tmp_path / "app" / "__init__.py", "")
    _write(
        tmp_path / "app" / "llm.py",
        "class Model:\n    pass\n\ndef generate(p):\n    return p\n\n"
        "def warm():\n    generate('x')\n",
    )
    _write(tmp_path / "app" / "routes.py", routes)
    return _extract(tmp_path)


def test_an_imported_function_is_referenced(tmp_path: Path) -> None:
    result = _package(
        tmp_path,
        "import functools\nfrom app.llm import generate\n\n"
        "def route_a():\n    return functools.partial(generate, 1)\n",
    )
    assert _references(result) == {("route_a", "generate")}


def test_a_function_local_import_is_resolved_like_a_module_level_one(tmp_path: Path) -> None:
    # Round 362: every MCP handler of the reporting repository has this shape.
    result = _package(
        tmp_path,
        "def _run(fn, *a):\n    return fn(*a)\n\n"
        "def handler(repo):\n    from app.llm import generate\n    return _run(generate, repo)\n",
    )
    assert _references(result) == {("handler", "generate")}


def test_an_attribute_of_an_imported_module_is_referenced(tmp_path: Path) -> None:
    result = _package(
        tmp_path,
        "import functools\nfrom app import llm\n\n"
        "def route_a():\n    return functools.partial(llm.generate, 1)\n",
    )
    assert _references(result) == {("route_a", "generate")}


def test_a_name_assigned_from_a_module_attribute_denotes_it(tmp_path: Path) -> None:
    # As a call of `job` is the call `llm.generate()` makes (#90).
    result = _package(
        tmp_path,
        "from app import llm\n\njob = llm.generate\n\n"
        "def route_a(register):\n    register(job)\n",
    )
    assert ("route_a", "generate") in _references(result)


def test_an_imported_class_or_a_missing_name_is_dropped_with_no_node(tmp_path: Path) -> None:
    result = _package(
        tmp_path,
        "from app import llm\nfrom app.llm import Model\n\n"
        "def route_a(register):\n    register(Model)\n    register(llm.Model)\n    register(llm.missing)\n",
    )
    assert _references(result) == set()
    assert not any("missing" in n["id"] for n in result.nodes)
    g = build_graph(result.nodes, result.edges)
    assert not any("missing" in n for n in g.nodes)


#: Django's `libgeos.py`: the module keeps the name, and gives it another value.
_REBOUND = (
    "def wrap(f):\n    return f\n\n"
    "def notice(fmt):\n    return fmt\n\n"
    "notice = wrap(notice)\n\n"
    "def plain(fmt):\n    return fmt\n"
)


def test_a_name_its_module_binds_again_is_not_referenced_through_an_import(tmp_path: Path) -> None:
    # In `lib` itself `notice` is a value, bound twice. An importer gets that
    # value, whatever it is, and not the function the `def` made.
    _write(tmp_path / "app" / "__init__.py", "")
    _write(tmp_path / "app" / "lib.py", _REBOUND)
    _write(
        tmp_path / "app" / "user.py",
        "from app import lib\nfrom app.lib import notice, plain\n\n"
        "def use(register):\n"
        "    register(notice)\n    register(lib.notice)\n    register(plain)\n",
    )
    result = _extract(tmp_path)
    assert _references(result) == {("use", "plain")}
    # The mark the extractor leaves for the post-pass does not reach the graph.
    assert not any("_rebound" in n for n in result.nodes)


# --- the post-pass, alone ------------------------------------------------------

def _node(node_id: str, kind: str, **extra: object) -> dict[str, object]:
    return {"id": node_id, "kind": kind, "name": node_id, "source_file": "a.py", **extra}


def _reference(target: str, confidence: str = TAG) -> dict[str, object]:
    return {
        "source": "user", "target": target, "relation": "references",
        "source_file": "a.py", "confidence": confidence, "weight": 1.0,
    }


def test_merge_keeps_a_value_reference_only_where_it_ends_at_a_function() -> None:
    result = ExtractionResult()
    result.nodes = [
        _node("user", "function"), _node("fn", "function"), _node("klass", "class"),
        _node("method", "function", is_method=True),
    ]
    result.edges = [_reference(t) for t in ("fn", "klass", "method", "nowhere")]
    kept = {e["target"] for e in _merge([result]).edges}
    assert kept == {"fn"}


def test_merge_leaves_another_languages_references_alone() -> None:
    # TypeScript's are file to file, and tagged otherwise.
    result = ExtractionResult()
    result.nodes = [_node("user", "file"), _node("other", "file")]
    result.edges = [_reference("other", "EXTRACTED"), _reference("nowhere", "EXTRACTED")]
    assert {e["target"] for e in _merge([result]).edges} == {"other", "nowhere"}


# --- answers -------------------------------------------------------------------

ROUTES = (
    "import atexit\nimport functools\nimport threading\nfrom app.llm import generate\n\n"
    "def watchdog():\n    pass\n\n"
    "def route_a(loop):\n    return loop.run_in_executor(None, functools.partial(generate, 1))\n\n"
    "def route_b(loop):\n    job = functools.partial(generate, 2)\n    return job\n\n"
    "def route_c(generate):\n    return functools.partial(generate, 3)\n\n"
    "def route_d():\n    generate(4)\n    return functools.partial(generate, 4)\n\n"
    "def start():\n    threading.Timer(5, watchdog).start()\n"
    "    threading.Thread(target=watchdog)\n    atexit.register(watchdog)\n"
)


@pytest.fixture()
def graph(tmp_path: Path):
    result = _package(tmp_path, ROUTES)
    return build_graph(result.nodes, result.edges)


def _rows(answer: dict, key: str) -> dict[str, list[str]]:
    return {row["name"]: row["via"] for row in answer[key]}


def test_callers_lists_the_functions_that_pass_it_and_how_each_reaches_it(graph) -> None:
    answer = query(graph, "callers generate")
    assert _rows(answer, "callers") == {
        "warm": ["calls"],
        "route_a": ["references"],
        "route_b": ["references"],
        "route_d": ["calls", "references"],
    }


def test_callers_of_a_registered_callback_is_not_empty(graph) -> None:
    assert _rows(query(graph, "callers watchdog"), "callers") == {"start": ["references"]}


def test_calls_lists_what_a_function_passes(graph) -> None:
    answer = query(graph, "calls route_a")
    assert _rows(answer, "calls")["generate"] == ["references"]
    assert CODE in {c["code"] for c in answer["answer"]["caveats"]}


def _row_named(answer: dict, key: str, name: str) -> dict:
    (row,) = [row for row in answer[key] if row["name"] == name]
    return row


def test_a_row_reached_both_ways_lists_both_kinds_of_site(graph) -> None:
    row = _row_named(query(graph, "callers generate"), "callers", "route_d")
    assert row["sites"] == {"calls": [20], "references": [21]}
    assert "sites_total" not in row


def test_a_registered_callback_lists_every_registration(graph) -> None:
    row = _row_named(query(graph, "callers watchdog"), "callers", "start")
    assert row["sites"] == {"references": [24, 25, 26]}


def test_a_capped_site_list_says_how_many_there_are() -> None:
    g = build_graph(
        [
            {"id": "user", "kind": "function", "name": "user", "source_file": "a.py"},
            {"id": "fn", "kind": "function", "name": "fn", "source_file": "a.py"},
        ],
        [{
            "source": "user", "target": "fn", "relation": "references", "source_file": "a.py",
            "confidence": TAG, "sites": list(range(1, 21)), "sites_total": 57,
        }],
    )
    row = query(g, "callers fn")["callers"][0]
    assert row["sites"] == {"references": list(range(1, 21))}
    assert row["sites_total"] == {"references": 57}


def test_a_graph_from_an_older_build_lists_no_sites() -> None:
    # A graph written by 1.10.0 has no `sites`; the row says none, and does not fail.
    g = build_graph(
        [
            {"id": "user", "kind": "function", "name": "user", "source_file": "a.py"},
            {"id": "fn", "kind": "function", "name": "fn", "source_file": "a.py"},
        ],
        [{"source": "user", "target": "fn", "relation": "calls", "source_file": "a.py"}],
    )
    row = query(g, "callers fn")["callers"][0]
    assert row["sites"] == {"calls": []}
    assert "sites_total" not in row


@pytest.mark.parametrize("question", ["callers generate", "calls route_a", "reaches route_a -> generate"])
def test_answer_relations_name_references_and_the_grade_is_unchanged(graph, question: str) -> None:
    block = query(graph, question)["answer"]
    assert block["relations"] == ["calls", "references"]
    # `references` has no health cell, so it cannot move the grade.
    assert block["grade"] == "decision_grade"
    assert "references" not in block["health"]


def test_a_reaches_hop_says_how_it_is_reached(graph) -> None:
    out = query(graph, "reaches route_a -> generate")
    assert [hop.get("via") for hop in out["path"]] == [None, ["references"]]
    assert CODE in {c["code"] for c in out["answer"]["caveats"]}
    assert out["answer"]["value_references"] == 1


def test_a_reaches_path_of_calls_only_carries_no_disclosure(graph) -> None:
    out = query(graph, "reaches warm -> generate")
    assert [hop.get("via") for hop in out["path"]] == [None, ["calls"]]
    assert CODE not in {c["code"] for c in out["answer"]["caveats"]}
    assert out["answer"]["value_references"] == 0


def test_a_reaches_hop_both_called_and_passed_is_not_counted(graph) -> None:
    # route_d calls `generate` AND passes it: the hop is a call, so it is not
    # reached ONLY through `references`.
    out = query(graph, "reaches route_d -> generate")
    assert out["path"][1]["via"] == ["calls", "references"]
    assert out["answer"]["value_references"] == 0


def test_an_answer_with_value_references_says_so_and_keeps_its_grade(graph) -> None:
    block = query(graph, "callers generate")["answer"]
    assert CODE in {c["code"] for c in block["caveats"]}
    assert block["value_references"] == 3
    assert block["grade"] == "decision_grade"


def test_an_answer_without_value_references_does_not_say_so(graph) -> None:
    block = query(graph, "callers warm")["answer"]
    assert CODE not in {c["code"] for c in block["caveats"]}
    assert block["value_references"] == 0
    block = query(graph, "calls warm")["answer"]
    assert CODE not in {c["code"] for c in block["caveats"]}
    assert block["value_references"] == 0


def test_the_count_is_of_every_row_and_not_of_the_ones_shown(graph) -> None:
    plan = build_plan("callers generate")
    plan["options"]["max_results"] = 1
    answer = execute_plan(graph, plan)
    assert answer["count"] == 1 and answer["total"] == 4
    assert answer["answer"]["value_references"] == 3


def test_a_count_that_fails_keeps_the_block_and_over_discloses(graph, monkeypatch) -> None:
    expected = query(graph, "callers warm")["answer"]

    def boom(*_a: object, **_k: object) -> int:
        raise RuntimeError("count failed")

    monkeypatch.setattr(query_module, "_value_reference_count", boom)
    block = query(graph, "callers warm")["answer"]
    assert block["grade"] == expected["grade"]
    assert block["value_references"] is None
    codes = [c["code"] for c in block["caveats"]]
    assert CODE in codes
    assert [c for c in codes if c != CODE] == [c["code"] for c in expected["caveats"]]


def test_a_verb_that_lists_no_calls_carries_no_count(graph) -> None:
    assert "value_references" not in query(graph, "imported-by app/llm.py")["answer"]


def test_an_answer_in_another_language_carries_no_count() -> None:
    # Only Python's value uses are modelled: a 0 there would read as "none".
    g = build_graph(
        [
            {"id": "a_main", "kind": "function", "name": "main", "source_file": "a.ts"},
            {"id": "b_helper", "kind": "function", "name": "helper", "source_file": "b.ts"},
        ],
        [{"source": "a_main", "target": "b_helper", "relation": "calls", "source_file": "a.ts"}],
    )
    answer = query(g, "callers helper")
    assert answer["callers"][0]["via"] == ["calls"]
    assert "value_references" not in answer["answer"]


def test_value_references_do_not_enter_resolution_health(tmp_path: Path) -> None:
    result = _package(tmp_path, ROUTES)
    assert any(e.get("confidence") == TAG for e in result.edges)
    without = [e for e in result.edges if e.get("confidence") != TAG]
    with_refs = resolution_health(build_graph(result.nodes, result.edges))
    assert with_refs == resolution_health(build_graph(result.nodes, without))


# --- the registry --------------------------------------------------------------

def test_the_caveat_is_a_disclosure_and_not_open_debt() -> None:
    (entry,) = [e for e in CAVEAT_REGISTRY if e["code"] == CODE]
    assert entry["kind"] == "disclosure"
    report = debt_report(as_of=date(2027, 1, 1))
    assert CODE not in {item["code"] for item in report["open"]}


# --- evidence: invocations graphite does not model ------------------------------

EVIDENCE = "unmodelled_invocation"


def _evidence(result: ExtractionResult, qualname: str) -> list[str] | None:
    (node,) = [n for n in result.nodes if n.get("qualname") == qualname]
    return node.get(EVIDENCE)


DECORATED = (
    "import atexit, contextlib, functools, typing\n"
    "import pytest\n"
    "from functools import lru_cache\n"
    "from web import app, receiver, router, sig, x\n\n"
    "{decorator}\n"
    "def handler(f=None):\n    pass\n"
)


@pytest.mark.parametrize(
    "decorator",
    ["@atexit.register", "@app.route('/')", "@pytest.fixture", "@receiver(sig)",
     "@app.cache", "@router.wraps", "@app.lru_cache(maxsize=1)"],
)
def test_a_registering_decorator_is_evidence(tmp_path: Path, decorator: str) -> None:
    result = _one_file(tmp_path, DECORATED.format(decorator=decorator))
    assert _evidence(result, "handler") == ["decorator"]


@pytest.mark.parametrize(
    "decorator",
    ["@staticmethod", "@classmethod", "@property", "@x.setter", "@x.getter", "@x.deleter",
     "@functools.wraps(f)", "@lru_cache(maxsize=1)", "@functools.lru_cache", "@functools.cache",
     "@contextlib.contextmanager", "@contextlib.asynccontextmanager", "@typing.override",
     "@typing.overload", "@functools.cached_property",
     # Deferred minor 3 of #182's final review: both return the function.
     "@typing.final", "@typing_extensions.final", "@abc.abstractproperty"],
)
def test_a_transparent_decorator_is_not(tmp_path: Path, decorator: str) -> None:
    result = _one_file(tmp_path, DECORATED.format(decorator=decorator))
    assert _evidence(result, "handler") is None


def test_one_registering_decorator_among_transparent_ones_is_evidence(tmp_path: Path) -> None:
    result = _one_file(tmp_path, DECORATED.format(decorator="@staticmethod\n@app.route('/')"))
    assert _evidence(result, "handler") == ["decorator"]


METHOD_VALUE = (
    "import threading\n\n"
    "def register(f):\n    pass\n\n"
    "class C:\n"
    "    def _run(self):\n        pass\n\n"
    "    @classmethod\n"
    "    def start(cls):\n"
    "        {use}\n\n"
    "class D:\n"
    "    def _run(self):\n        pass\n"
)


@pytest.mark.parametrize(
    "use", ["threading.Thread(target=self._run)", "register(cls._run)", "register(C._run)"]
)
def test_a_method_passed_as_a_value_in_its_class_is_evidence(tmp_path: Path, use: str) -> None:
    result = _one_file(tmp_path, METHOD_VALUE.format(use=use))
    assert _evidence(result, "C._run") == ["method-value"]


def test_a_same_named_method_of_another_class_is_not_marked(tmp_path: Path) -> None:
    result = _one_file(tmp_path, METHOD_VALUE.format(use="register(self._run)"))
    assert _evidence(result, "C._run") == ["method-value"]
    assert _evidence(result, "D._run") is None


def test_the_innermost_class_is_the_one_marked(tmp_path: Path) -> None:
    result = _one_file(
        tmp_path,
        "def register(f):\n    pass\n\n"
        "class Outer:\n"
        "    def _run(self):\n        pass\n\n"
        "    class Inner:\n"
        "        def _run(self):\n            pass\n\n"
        "        def start(self):\n            register(self._run)\n",
    )
    assert _evidence(result, "Outer.Inner._run") == ["method-value"]
    assert _evidence(result, "Outer._run") is None


def test_a_method_called_on_self_is_not_evidence(tmp_path: Path) -> None:
    result = _one_file(tmp_path, METHOD_VALUE.format(use="self._run()"))
    assert _evidence(result, "C._run") is None


def test_a_method_named_bare_in_its_class_body_is_a_refused_value(tmp_path: Path) -> None:
    result = _one_file(
        tmp_path,
        "class C:\n"
        "    def on_tick(self):\n        pass\n\n"
        "    signals = {'tick': on_tick}\n",
    )
    assert _evidence(result, "C.on_tick") == ["refused-value"]


def test_a_function_its_module_rebinds_is_a_refused_value(tmp_path: Path) -> None:
    result = _one_file(
        tmp_path, "import functools\n\ndef x(a):\n    pass\n\nx = functools.partial(x, 1)\n"
    )
    assert _evidence(result, "x") == ["refused-value"]


def test_reasons_are_sorted_and_listed_once(tmp_path: Path) -> None:
    result = _one_file(
        tmp_path,
        "from web import app\n\n"
        "def register(f):\n    pass\n\n"
        "class C:\n"
        "    @app.route('/')\n"
        "    def _run(self):\n        pass\n\n"
        "    handlers = [_run]\n\n"
        "    def start(self):\n"
        "        register(self._run)\n"
        "        register(self._run)\n",
    )
    assert _evidence(result, "C._run") == ["decorator", "method-value", "refused-value"]


def test_a_plain_function_carries_no_evidence_and_no_node_or_edge_is_added(tmp_path: Path) -> None:
    plain = _one_file(tmp_path / "plain", "def plain():\n    pass\n\ndef user():\n    plain()\n")
    assert _evidence(plain, "plain") is None
    assert _evidence(plain, "user") is None
    # Evidence is an attribute: the same file, registered, has the same nodes.
    registered = _one_file(
        tmp_path / "registered",
        "import atexit\n\n@atexit.register\ndef plain():\n    pass\n\ndef user():\n    plain()\n",
    )
    assert {n["id"].split("_", 1)[-1] for n in registered.nodes if n["kind"] != "file"} == {
        n["id"].split("_", 1)[-1] for n in plain.nodes if n["kind"] != "file"
    }


# --- the caveat swap -------------------------------------------------------------

NEW = "python-indirect-invocation-unmodelled"
OLD = "python-callback-registration"


def _codes(block: dict) -> set[str]:
    return {c["code"] for c in block["caveats"]}


@pytest.mark.parametrize(
    "question",
    ["callers start", "calls watchdog", "reaches start -> warm", "path start -> warm",
     "depends-on watchdog"],
)
def test_an_empty_python_answer_carries_the_successor_and_never_the_retired_code(
    graph, question: str
) -> None:
    out = query(graph, question)
    assert out.get("total", 0) == 0 or out.get("error_code") == "no_path"
    block = out["answer"]
    assert block["languages"] == ["python"]
    assert NEW in _codes(block)
    assert OLD not in _codes(block)


@pytest.fixture()
def registered(tmp_path: Path):
    result = _one_file(
        tmp_path,
        "from web import app\n\n@app.route('/')\ndef handler():\n    pass\n\n"
        "def caller():\n    handler()\n",
    )
    return build_graph(result.nodes, result.edges)


def test_a_non_empty_answer_for_a_decorated_function_carries_it_with_counts(registered) -> None:
    out = query(registered, "callers handler")
    assert out["total"] == 1
    block = out["answer"]
    assert NEW in _codes(block)
    assert block["unmodelled_invocations"] == {"decorator": 1}
    # Disclosed, not capped: the answer it found is right as far as it goes.
    assert block["grade"] == "decision_grade"


def test_a_non_empty_answer_without_evidence_carries_neither(graph) -> None:
    block = query(graph, "callers generate")["answer"]
    assert NEW not in _codes(block) and OLD not in _codes(block)
    assert "unmodelled_invocations" not in block


def test_a_failed_evidence_count_over_discloses(graph, monkeypatch) -> None:
    expected = query(graph, "callers generate")["answer"]

    def boom(*_a: object, **_k: object) -> dict[str, int]:
        raise RuntimeError("count failed")

    monkeypatch.setattr(query_module, "_unmodelled_invocations", boom)
    block = query(graph, "callers generate")["answer"]
    assert NEW in _codes(block)
    assert block["unmodelled_invocations"] is None
    assert block["grade"] == expected["grade"]


def test_python_and_typescript_empty_answers_name_their_own_construct(graph) -> None:
    from graphite.answer_contract import UNVERIFIED_EMPTY, empty_marker

    python_marker = empty_marker(query(graph, "callers start")["answer"])
    assert "getattr" in python_marker and "UNVERIFIED" in python_marker
    assert python_marker != UNVERIFIED_EMPTY
    g = build_graph(
        [
            {"id": "a_main", "kind": "function", "name": "main", "source_file": "a.ts"},
            {"id": "b_helper", "kind": "function", "name": "helper", "source_file": "b.ts"},
        ],
        [{"source": "a_main", "target": "b_helper", "relation": "calls", "source_file": "a.ts"}],
    )
    assert empty_marker(query(g, "callers main")["answer"]) == UNVERIFIED_EMPTY


def test_the_successor_is_open_debt_and_the_retired_code_is_not_active() -> None:
    from graphite.answer_contract import active_caveats

    (old,) = [e for e in CAVEAT_REGISTRY if e["code"] == OLD]
    assert old.get("retired_by")
    (new,) = [e for e in CAVEAT_REGISTRY if e["code"] == NEW]
    assert "kind" not in new and new["since"] == old["retired_by"]
    assert NEW in {e["code"] for e in active_caveats()}
    assert OLD not in {e["code"] for e in active_caveats()}
    report = debt_report(as_of=date(2027, 1, 1))
    assert NEW in {item["code"] for item in report["open"]}


# --- final review fixes ----------------------------------------------------------

@pytest.mark.parametrize(
    "source",
    [
        "from myapp import wraps\n\n@wraps\ndef handler():\n    pass\n",
        "from cachetools_registry import cache\n\n@cache\ndef handler():\n    pass\n",
        "from myapp import property\n\n@property\ndef handler():\n    pass\n",
        "def cache(f):\n    return f\n\n@cache\ndef handler():\n    pass\n",
        "from myapp import *\n\n@wraps\ndef handler():\n    pass\n",
        "from myapp import final\n\n@final\ndef handler():\n    pass\n",
    ],
    ids=["wraps from elsewhere", "cache from elsewhere", "property rebound", "a local cache",
         "wraps from a star import", "final from elsewhere"],
)
def test_a_transparent_name_bound_to_something_else_is_evidence(tmp_path: Path, source: str) -> None:
    assert _evidence(_one_file(tmp_path, source), "handler") == ["decorator"]


@pytest.mark.parametrize(
    "source",
    [
        "from functools import wraps\n\n@wraps\ndef handler():\n    pass\n",
        "from functools import cache\n\n@cache\ndef handler():\n    pass\n",
        "from abc import abstractmethod\n\n@abstractmethod\ndef handler():\n    pass\n",
        "@property\ndef handler():\n    pass\n",
        "from typing import final\n\n@final\ndef handler():\n    pass\n",
        "from abc import abstractproperty\n\n@abstractproperty\ndef handler():\n    pass\n",
    ],
    ids=["functools wraps", "functools cache", "abc abstractmethod", "builtin property",
         "typing final", "abc abstractproperty"],
)
def test_a_transparent_name_bound_to_the_standard_library_is_not(tmp_path: Path, source: str) -> None:
    assert _evidence(_one_file(tmp_path, source), "handler") is None


def test_the_doc_says_which_file_a_sites_line_is_in() -> None:
    # A `calls` row is the callee, but its sites are in the CALLER's file: the
    # queried function's. The doc said "the row's `source_file`".
    doc = (Path(__file__).resolve().parents[1] / "docs" / "agent-integration.md").read_text(encoding="utf-8")
    bullet = doc[doc.index("- `sites`, on each row"):]
    bullet = bullet[: bullet.index("\n- ")]
    flat = bullet.replace("\n  ", " ")
    assert "on `calls`, the queried function's file, NOT the row's" in flat


def test_a_calls_row_lists_lines_of_the_queried_functions_file(graph) -> None:
    row = _row_named(query(graph, "calls route_d"), "calls", "generate")
    assert row["source_file"] == "app/llm.py"
    # Line 20 of app/routes.py calls it and line 21 passes it.
    assert row["sites"] == {"calls": [20], "references": [21]}
