"""Python import roots a repository declares, and names that only look external.

Two reports from consumers, one accounting failure. An absolute import was
tried against the repository root and `src/` alone; anything else was tagged
EXTERNAL_IMPORT, and calls through it EXTERNAL_CALL. Both leave the
resolution-health denominator, so the ratio went UP where binding had failed,
and an empty `imported-by` / a short `callers` answer graded `decision_grade`
while false.

* a package one directory down, beside its own `setup.py` / `pyproject.toml`;
* a test helper imported by bare name through pytest's `pythonpath`.

Where the repository states the root, the import binds. Where it does not, but
the name is one a file of the repository could be imported under, the import
is unresolved, never external: it stays in the denominator.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from graphite.config import Config
from graphite.extract.ast import _file_node_id, extract_all
from graphite.graph import build_graph
from graphite.ingest import collect_files
from graphite.query import query
from graphite.resolve import SourceIndex


def _index(rel_paths: set[str], python_roots: tuple[tuple[str, str], ...] = ()) -> SourceIndex:
    from graphite.ts_bridge import TypeScriptCompilerIndex

    return SourceIndex(
        root=Path("."),
        rel_paths=frozenset(rel_paths),
        path_aliases=(),
        typescript=TypeScriptCompilerIndex(available=False, reason="unavailable"),
        python_roots=python_roots,
    )


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _extract(tmp_path: Path):
    cfg = Config(workers=1, cache_dir=tmp_path / ".cache" / "graphite")
    entries = collect_files(tmp_path, cfg)
    return extract_all(entries, cfg)


def _imports(result, source_file: str) -> set[tuple[str, str]]:
    return {
        (e["target"], e["confidence"])
        for e in result.edges
        if e.get("relation") == "imports" and e.get("source_file") == source_file
    }


def _calls(result, source_file: str) -> set[tuple[str, str]]:
    return {
        (e["target"], e["confidence"])
        for e in result.edges
        if e.get("relation") == "calls" and e.get("source_file") == source_file
    }


# --- the resolver, given roots -------------------------------------------------

NESTED = {
    "proj/setup.py",
    "proj/pkg/__init__.py",
    "proj/pkg/helpers.py",
    "proj/pkg/models.py",
    "other/tool.py",
}


def test_a_scoped_root_resolves_for_an_importer_under_its_scope():
    idx = _index(NESTED, (("proj", "proj"),))
    assert idx.resolve_python_module("proj/pkg/models.py", "pkg.helpers") == "proj/pkg/helpers.py"


def test_a_scoped_root_does_not_apply_outside_its_scope():
    """Another project's root is not on this file's path."""
    idx = _index(NESTED, (("proj", "proj"),))
    assert idx.resolve_python_module("other/tool.py", "pkg.helpers") is None


def test_without_a_declared_root_the_nested_package_does_not_resolve():
    """The control: what the two cases above add is the root, nothing else."""
    idx = _index(NESTED)
    assert idx.resolve_python_module("proj/pkg/models.py", "pkg.helpers") is None


def test_the_nearest_scope_wins():
    files = {"a/b/mod.py", "a/mod.py", "a/b/user.py"}
    idx = _index(files, (("a", "a"), ("a/b", "a/b")))
    assert idx.resolve_python_module("a/b/user.py", "mod") == "a/b/mod.py"


def test_a_scope_is_a_directory_not_a_string_prefix():
    files = {"proj2/user.py", "proj/mod.py"}
    idx = _index(files, (("proj", "proj"),))
    assert idx.resolve_python_module("proj2/user.py", "mod") is None


# --- 344: a package beside its own project file ---------------------------------

def _nested_project(tmp_path: Path, marker: str, marker_text: str, package_parent: str = "proj") -> None:
    _write(tmp_path / "proj" / marker, marker_text)
    base = tmp_path / package_parent
    _write(base / "pkg" / "__init__.py", "")
    _write(base / "pkg" / "helpers.py", "def sequence_mask(n):\n    return n\n")
    _write(
        base / "pkg" / "models.py",
        "from pkg.helpers import sequence_mask\n"
        "\n"
        "def forward(n):\n"
        "    return sequence_mask(n)\n",
    )


@pytest.mark.parametrize(
    "marker,text",
    [
        ("setup.py", "from setuptools import setup\nsetup()\n"),
        ("pyproject.toml", "[project]\nname = 'pkg'\n"),
        ("setup.cfg", "[metadata]\nname = pkg\n"),
    ],
)
def test_a_package_beside_its_project_file_binds(tmp_path, marker, text):
    _nested_project(tmp_path, marker, text)
    result = _extract(tmp_path)

    assert (_file_node_id("proj/pkg/helpers.py"), "EXACT_IMPORT") in _imports(result, "proj/pkg/models.py")
    g = build_graph(result.nodes, result.edges)
    assert g.has_edge("proj_pkg_models_py_forward", "proj_pkg_helpers_py_sequence_mask")


def test_a_src_layout_under_a_nested_project_binds(tmp_path):
    _nested_project(tmp_path, "pyproject.toml", "[project]\nname = 'pkg'\n", package_parent="proj/src")
    result = _extract(tmp_path)

    assert (
        _file_node_id("proj/src/pkg/helpers.py"), "EXACT_IMPORT"
    ) in _imports(result, "proj/src/pkg/models.py")


def test_imported_by_answers_for_a_nested_package(tmp_path):
    """The reported query, end to end: it was `count: 0`, decision_grade."""
    _nested_project(tmp_path, "setup.py", "from setuptools import setup\nsetup()\n")
    result = _extract(tmp_path)
    g = build_graph(result.nodes, result.edges)

    out = query(g, "imported-by proj/pkg/helpers.py")
    text = repr(out)
    assert "proj/pkg/models.py" in text, out


# --- 349: pytest's pythonpath ----------------------------------------------------

def _pytest_helper(tmp_path: Path) -> None:
    _write(tmp_path / "tests" / "golden.py", "def load_trace(name):\n    return name\n")
    _write(
        tmp_path / "tests" / "parity" / "test_one.py",
        "from golden import load_trace\n"
        "\n"
        "def test_it():\n"
        "    assert load_trace('a')\n",
    )


@pytest.mark.parametrize(
    "config,text",
    [
        ("pyproject.toml", "[tool.pytest.ini_options]\npythonpath = ['tests']\n"),
        ("pyproject.toml", "[tool.pytest.ini_options]\npythonpath = 'tests'\n"),
        ("pytest.ini", "[pytest]\npythonpath = tests\n"),
        ("pytest.ini", "[pytest]\npythonpath =\n    lib\n    tests\n"),
        ("tox.ini", "[pytest]\npythonpath = lib tests\n"),
        ("setup.cfg", "[tool:pytest]\npythonpath = tests\n"),
    ],
)
def test_a_helper_on_pytests_pythonpath_binds(tmp_path, config, text):
    _pytest_helper(tmp_path)
    _write(tmp_path / config, text)
    result = _extract(tmp_path)

    assert (_file_node_id("tests/golden.py"), "EXACT_IMPORT") in _imports(result, "tests/parity/test_one.py")
    g = build_graph(result.nodes, result.edges)
    assert g.has_edge("tests_parity_test_one_py_test_it", "tests_golden_py_load_trace")


def test_a_pythonpath_entry_is_read_relative_to_its_config_file(tmp_path):
    _write(tmp_path / "sub" / "pytest.ini", "[pytest]\npythonpath = helpers\n")
    _write(tmp_path / "sub" / "helpers" / "golden.py", "def load_trace(name):\n    return name\n")
    _write(tmp_path / "sub" / "test_one.py", "from golden import load_trace\n")
    result = _extract(tmp_path)

    assert (_file_node_id("sub/helpers/golden.py"), "EXACT_IMPORT") in _imports(result, "sub/test_one.py")


@pytest.mark.parametrize("entry", ["..", "../..", "/abs/elsewhere", "C:/elsewhere", "tests/../.."])
def test_a_pythonpath_entry_that_leaves_the_repository_is_ignored(tmp_path, entry):
    """Total: a path outside the tree names no file of it, and must not raise."""
    _pytest_helper(tmp_path)
    _write(tmp_path / "pytest.ini", f"[pytest]\npythonpath = {entry}\n")
    result = _extract(tmp_path)

    assert not any(c == "EXACT_IMPORT" for _, c in _imports(result, "tests/parity/test_one.py"))


@pytest.mark.parametrize(
    "config,text",
    [
        ("pyproject.toml", "[tool.pytest.ini_options\npythonpath = ["),
        ("pyproject.toml", "[tool]\npytest = 3\n"),
        ("pyproject.toml", "[tool.pytest.ini_options]\npythonpath = 7\n"),
        ("pyproject.toml", "[tool.pytest.ini_options]\npythonpath = [7, {}]\n"),
        ("pytest.ini", "pythonpath = tests\n"),
        ("pytest.ini", "[pytest\n"),
    ],
)
def test_a_malformed_config_never_fails_extraction(tmp_path, config, text):
    _pytest_helper(tmp_path)
    _write(tmp_path / config, text)
    result = _extract(tmp_path)

    assert any(n.get("source_file") == "tests/golden.py" for n in result.nodes)


def test_changing_pythonpath_re_extracts_an_unchanged_importer(tmp_path):
    """The importer's bytes and the file set are the same; only the config's text moved."""
    from graphite.cache import Cache

    _pytest_helper(tmp_path)
    cfg = Config(workers=1, cache_dir=tmp_path / ".cache" / "graphite")
    cache = Cache(cfg.cache_dir, cfg.cache_version, engine="test-engine")

    def extract():
        # Through a real cache: with none, every run extracts afresh and this
        # test would pass whatever the key held.
        return extract_all(collect_files(tmp_path, cfg), cfg, cache)

    _write(tmp_path / "pytest.ini", "[pytest]\npythonpath = nowhere\n")
    before = extract()
    assert (_file_node_id("tests/golden.py"), "EXACT_IMPORT") not in _imports(before, "tests/parity/test_one.py")

    _write(tmp_path / "pytest.ini", "[pytest]\npythonpath = tests\n")
    after = extract()
    assert (_file_node_id("tests/golden.py"), "EXACT_IMPORT") in _imports(after, "tests/parity/test_one.py")


def test_a_pythonpath_entry_that_climbs_out_cannot_come_back_in_as_another_directory(tmp_path):
    """`../../tests` from `sub/` is `../tests`: outside the repository. Kept as
    a root, the resolver's own normalising read it as `tests`, and the import
    bound to a file that entry never named."""
    _pytest_helper(tmp_path)
    _write(tmp_path / "sub" / "pytest.ini", "[pytest]\npythonpath = ../../tests\n")
    _write(tmp_path / "sub" / "test_two.py", "from golden import load_trace\n")
    result = _extract(tmp_path)

    assert not any(c == "EXACT_IMPORT" for _, c in _imports(result, "sub/test_two.py"))


def test_a_call_through_an_unresolved_module_is_not_given_to_a_same_named_method(tmp_path):
    """`golden` is a module nothing reached, not an object: `golden.load_trace()`
    must not be bound by name to a method `load_trace` the file can see."""
    _write(tmp_path / "tests" / "golden.py", "def load_trace(name):\n    return name\n")
    _write(
        tmp_path / "tests" / "parity" / "test_one.py",
        "import golden\n"
        "\n"
        "class Recorder:\n"
        "    def load_trace(self, name):\n"
        "        return name\n"
        "\n"
        "def test_it():\n"
        "    assert golden.load_trace('a')\n",
    )
    result = _extract(tmp_path)
    g = build_graph(result.nodes, result.edges)

    method = next(n["id"] for n in result.nodes if n.get("name") == "load_trace" and n.get("is_method"))
    assert not g.has_edge("tests_parity_test_one_py_test_it", method)


# --- no stated root: unresolved, never external ---------------------------------

def test_an_undeclared_in_repo_name_is_not_external(tmp_path):
    """No config names `tests` as a root, so nothing binds; but `golden` is a
    module of this repository that a path entry would expose, so the import is
    a miss that stays counted, and so is the call through it."""
    _pytest_helper(tmp_path)
    result = _extract(tmp_path)

    imports = _imports(result, "tests/parity/test_one.py")
    assert imports, imports
    assert not any(c == "EXTERNAL_IMPORT" for _, c in imports), imports
    assert not any(c == "EXACT_IMPORT" for _, c in imports), imports
    calls = _calls(result, "tests/parity/test_one.py")
    assert any("load_trace" in t for t, _ in calls), calls
    assert not any(c == "EXTERNAL_CALL" for t, c in calls if "load_trace" in t), calls


def test_an_undeclared_top_level_package_is_not_external(tmp_path):
    _write(tmp_path / "vendored" / "pkg" / "__init__.py", "")
    _write(tmp_path / "vendored" / "pkg" / "helpers.py", "def f():\n    return 1\n")
    _write(tmp_path / "app.py", "import pkg.helpers\n\ndef go():\n    return pkg.helpers.f()\n")
    result = _extract(tmp_path)

    imports = _imports(result, "app.py")
    assert not any(c == "EXTERNAL_IMPORT" for _, c in imports), imports


def test_a_module_inside_a_package_does_not_claim_its_bare_name(tmp_path):
    """`pkg/requests.py` is importable as `pkg.requests` only. `import requests`
    beside it is the installed distribution, and stays external."""
    _write(tmp_path / "pkg" / "__init__.py", "")
    _write(tmp_path / "pkg" / "requests.py", "def fetch_page():\n    return 1\n")
    _write(tmp_path / "app.py", "import requests\n\ndef go():\n    return requests.fetch_page()\n")
    result = _extract(tmp_path)

    assert ("requests", "EXTERNAL_IMPORT") in _imports(result, "app.py")
    assert any(c == "EXTERNAL_CALL" for _, c in _calls(result, "app.py"))


def test_a_standard_library_name_stays_external_without_a_declared_root(tmp_path):
    """`tests/json.py` with no root declared: `import json` elsewhere is the
    standard library. (With the root declared it binds: the case below.)"""
    _write(tmp_path / "tests" / "json.py", "def dumps(x):\n    return x\n")
    _write(tmp_path / "app.py", "import json\n\ndef go():\n    return json.dumps(1)\n")
    result = _extract(tmp_path)

    assert ("json", "EXTERNAL_IMPORT") in _imports(result, "app.py")


def test_a_declared_root_lets_a_repo_file_shadow_the_standard_library(tmp_path):
    """The rule the repository root and `src/` already follow."""
    _write(tmp_path / "pytest.ini", "[pytest]\npythonpath = tests\n")
    _write(tmp_path / "tests" / "json.py", "def dumps(x):\n    return x\n")
    _write(tmp_path / "tests" / "test_a.py", "import json\n")
    result = _extract(tmp_path)

    assert (_file_node_id("tests/json.py"), "EXACT_IMPORT") in _imports(result, "tests/test_a.py")


def test_a_genuinely_external_import_is_unchanged(tmp_path):
    _pytest_helper(tmp_path)
    _write(tmp_path / "app.py", "import numpy\nfrom os import path\n")
    result = _extract(tmp_path)

    assert _imports(result, "app.py") == {("numpy", "EXTERNAL_IMPORT"), ("os", "EXTERNAL_IMPORT")}


def test_health_counts_the_undeclared_import_as_a_miss(tmp_path):
    """The accounting itself: it was `external`, outside the ratio."""
    from graphite.health import resolution_health

    _pytest_helper(tmp_path)
    result = _extract(tmp_path)
    g = build_graph(result.nodes, result.edges)
    cell = resolution_health(g)["by_relation"]["imports"]

    assert cell["total"] >= 1, cell
    assert cell["bound"] < cell["total"], cell


# --- the answer: a ratio cannot guard it -----------------------------------------

def _healthy_tree_with_one_miss(tmp_path: Path) -> None:
    """Nine importers that bind, and the undeclared helper import that does not.

    Imports and calls both read 9 of 10: over the threshold, as one miss among
    a thousand is in a real repository, so nothing here is graded down by a
    ratio.
    """
    _pytest_helper(tmp_path)
    _write(tmp_path / "core.py", "def run():\n    return 1\n")
    _write(tmp_path / "lonely.py", "def nobody_calls_this():\n    return 1\n")
    for index in range(9):
        _write(
            tmp_path / f"user_{index}.py",
            f"import core\n\ndef go_{index}():\n    return core.run()\n",
        )


def _answer(tmp_path: Path, text: str) -> dict:
    result = _extract(tmp_path)
    g = build_graph(result.nodes, result.edges)
    out = query(g, text)
    assert "answer" in out, out
    return out["answer"]


def _codes(answer: dict) -> set[str]:
    return {c["code"] for c in answer["caveats"]}


def test_the_fixture_is_healthy_so_the_ratio_is_not_what_grades_it(tmp_path):
    _healthy_tree_with_one_miss(tmp_path)
    answer = _answer(tmp_path, "imported-by tests/golden.py")
    assert answer["health"]["imports"]["python"]["healthy"] is True, answer


def test_an_empty_imported_by_on_the_missed_module_is_not_decision_grade(tmp_path):
    _healthy_tree_with_one_miss(tmp_path)
    answer = _answer(tmp_path, "imported-by tests/golden.py")

    assert answer["grade"] == "advisory", answer
    assert "python-import-unresolved-in-repo" in _codes(answer), answer


def test_callers_of_a_symbol_in_the_missed_module_is_not_decision_grade(tmp_path):
    _healthy_tree_with_one_miss(tmp_path)
    answer = _answer(tmp_path, "callers load_trace")

    assert answer["grade"] == "advisory", answer
    assert "python-import-unresolved-in-repo" in _codes(answer), answer


def test_an_answer_about_the_importing_file_is_not_decision_grade(tmp_path):
    """Its own dependency is the one that is bound to nothing."""
    _healthy_tree_with_one_miss(tmp_path)
    answer = _answer(tmp_path, "calls test_it")

    assert answer["grade"] == "advisory", answer
    assert "python-import-unresolved-in-repo" in _codes(answer), answer


def test_an_unrelated_empty_answer_keeps_its_grade(tmp_path):
    """The control. The caveat is conditional: a module no unresolved import
    could name, in a tree that holds one, is still a trustworthy absence."""
    _healthy_tree_with_one_miss(tmp_path)
    answer = _answer(tmp_path, "imported-by lonely.py")

    assert answer["grade"] == "decision_grade", answer
    assert "python-import-unresolved-in-repo" not in _codes(answer), answer


def test_a_bound_import_carries_no_caveat(tmp_path):
    """The same tree with the root declared: nothing is unresolved."""
    _healthy_tree_with_one_miss(tmp_path)
    _write(tmp_path / "pytest.ini", "[pytest]\npythonpath = tests\n")
    answer = _answer(tmp_path, "imported-by tests/golden.py")

    assert answer["grade"] == "decision_grade", answer
    assert "python-import-unresolved-in-repo" not in _codes(answer), answer


def test_a_missed_package_import_reaches_the_modules_under_it(tmp_path):
    """`from pkg import helpers` names `pkg`; the file it runs is under it."""
    _healthy_tree_with_one_miss(tmp_path)
    _write(tmp_path / "vendored" / "pkg" / "__init__.py", "")
    _write(tmp_path / "vendored" / "pkg" / "helpers.py", "def f():\n    return 1\n")
    _write(tmp_path / "app.py", "from pkg import helpers\n")
    answer = _answer(tmp_path, "imported-by vendored/pkg/helpers.py")

    assert answer["grade"] != "decision_grade", answer
    assert "python-import-unresolved-in-repo" in _codes(answer), answer


def test_a_missed_dotted_import_reaches_the_package_it_runs(tmp_path):
    """`import pkg.helpers` runs `pkg/__init__.py` first; the name on the edge
    is the whole dotted one, and the package is a prefix of it."""
    _healthy_tree_with_one_miss(tmp_path)
    _write(tmp_path / "vendored" / "pkg" / "__init__.py", "")
    _write(tmp_path / "vendored" / "pkg" / "helpers.py", "def f():\n    return 1\n")
    _write(tmp_path / "app.py", "import pkg.helpers\n")
    answer = _answer(tmp_path, "imported-by vendored/pkg/__init__.py")

    assert answer["grade"] != "decision_grade", answer
    assert "python-import-unresolved-in-repo" in _codes(answer), answer


def test_the_empty_listing_says_why(tmp_path):
    from graphite.answer_contract import empty_marker

    _healthy_tree_with_one_miss(tmp_path)
    answer = _answer(tmp_path, "imported-by tests/golden.py")

    assert "bound to no file" in empty_marker(answer), empty_marker(answer)


# --- the guards in unresolved_import_touches, on a graph built by hand -----------

def _graph_with_an_unresolved_import(module: object = "golden", placeholder: bool = True):
    """`tests/test_it.py` imports `golden`, bound to nothing; `tests/golden.py`
    is a file that import may name. A graph.json can be hand-edited or
    damaged, so the edge attribute is a parameter, not assumed a string."""
    import networkx as nx

    g = nx.DiGraph()
    g.add_node("importer", kind="file", source_file="tests/test_it.py")
    g.add_node("target", kind="file", source_file="tests/golden.py")
    g.add_node("script", kind="file", source_file="tests/golden.js")
    g.add_node("golden", kind="unknown" if placeholder else "file", source_file="lib/golden.py")
    g.add_edge(
        "importer",
        "golden",
        relation="imports",
        source_file="tests/test_it.py",
        unresolved_module=module,
    )
    return g


def test_an_import_target_the_graph_does_not_hold_is_not_touched():
    """An id absent from the graph names no file, so no import can name it."""
    from graphite.answer_contract import unresolved_import_touches

    g = _graph_with_an_unresolved_import()

    assert unresolved_import_touches(g, ["absent", None]) is False
    assert unresolved_import_touches(g, ["absent", "target"]) is True


def test_a_file_that_is_not_python_is_not_named_by_a_python_import():
    """`tests/golden.js` has the stem `golden`, but no Python import runs it."""
    from graphite.answer_contract import unresolved_import_touches

    g = _graph_with_an_unresolved_import()

    assert unresolved_import_touches(g, ["script"]) is False


def test_an_edge_bound_to_a_definition_is_not_an_unresolved_import():
    """The attribute is read only on an edge to a placeholder: an edge that
    reached a definition of this repository is bound, whatever it carries."""
    from graphite.answer_contract import unresolved_import_touches

    g = _graph_with_an_unresolved_import(placeholder=False)

    assert unresolved_import_touches(g, ["target"]) is False


def test_an_unresolved_import_merged_under_a_call_is_still_read():
    """A `calls` and an `imports` on one node pair merge into one edge whose
    TOP-LEVEL attributes are the first-sorted relation's: `calls`. The import's
    `unresolved_module` and `source_file` then live only in
    `by_relation["imports"]` (#182), and a top-level read misses them (deferred
    minor 1 of #182's final review)."""
    from graphite.answer_contract import unresolved_import_touches
    from graphite.graph import build_graph

    g = build_graph(
        [
            {"id": "importer", "kind": "file", "source_file": "tests/test_it.py"},
            {"id": "target", "kind": "file", "source_file": "tests/golden.py"},
            {"id": "golden", "kind": "unknown", "source_file": "lib/golden.py"},
        ],
        [
            {"source": "importer", "target": "golden", "relation": "calls",
             "source_file": "lib/elsewhere.py"},
            {"source": "importer", "target": "golden", "relation": "imports",
             "source_file": "tests/test_it.py", "unresolved_module": "golden"},
        ],
    )
    data = g["importer"]["golden"]
    assert data["relation"] == "calls" and "unresolved_module" not in data  # the shape

    assert unresolved_import_touches(g, ["target"]) is True  # named by the module
    assert unresolved_import_touches(g, ["importer"]) is True  # written in its file


@pytest.mark.parametrize("module", [None, "", 7, ["golden"]])
def test_an_unresolved_module_that_is_not_a_name_names_nothing(module):
    """Only a non-empty string is a module name."""
    from graphite.answer_contract import unresolved_import_touches

    g = _graph_with_an_unresolved_import(module)

    assert unresolved_import_touches(g, ["target"]) is False


def test_the_marker_survives_the_written_graph(tmp_path, monkeypatch):
    """Through `build`, graph.json and a load: the edge attribute is what the
    query reads, so it has to be there after the round trip."""
    import json as _json

    from graphite.cli import _build_project

    _healthy_tree_with_one_miss(tmp_path)
    monkeypatch.chdir(tmp_path)
    _build_project(tmp_path, Config(workers=1, cache_dir=tmp_path / ".cache" / "graphite"))
    bundle = _json.loads((tmp_path / "graph-out" / "graph.json").read_text(encoding="utf-8"))
    edges = bundle.get("links") or bundle.get("edges")

    assert [e["unresolved_module"] for e in edges if "unresolved_module" in e] == ["golden"]
