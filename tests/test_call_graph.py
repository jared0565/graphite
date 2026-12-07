"""Function-level call attribution, cross-file target resolution, and call-graph query verbs.

Covers the two extraction defects (calls attributed to the file instead of the
enclosing function; cross-file calls resolving to a same-file phantom) plus the
new ``callers`` / ``calls`` / ``reaches`` query verbs.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from graphite.config import Config
from graphite.extract.ast import _safe_label, extract_all
from graphite.graph import build_graph
from graphite.ingest import collect_files
from graphite.query import query


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _ts_fixture(tmp_path: Path) -> None:
    """A two-file TS project exercising all three call shapes."""
    _write(
        tmp_path / "src" / "mod.ts",
        "export function target() { return 1; }\n"
        "export function other() { return 2; }\n",
    )
    _write(
        tmp_path / "src" / "consumer.ts",
        # cross-file named import of the definitions in mod.ts
        "import { target, other } from './mod';\n"
        "\n"
        # (c) two distinct functions calling the same cross-file target
        "export function alpha() { return target(); }\n"
        "export function beta() { return target(); }\n"
        # a different callee, plus a same-file caller for reaches()
        "export function gamma() { return other(); }\n"
        "export function delta() { return alpha(); }\n"
        "\n"
        # (b) a call inside an arrow function nested in an object in an array literal
        "export const handlers = [\n"
        "  { name: 'h1', run: () => { target(); } },\n"
        "];\n",
    )


def _extract(tmp_path: Path, resolver: str):
    cfg = Config(
        workers=1,
        cache_dir=tmp_path / ".cache" / "graphite",
        typescript_resolver=resolver,
    )
    entries = collect_files(tmp_path, cfg)
    return extract_all(entries, cfg)


@pytest.mark.parametrize("resolver", ["auto", "disabled"])
def test_calls_are_function_scoped_and_cross_file_resolved(tmp_path: Path, resolver: str) -> None:
    _ts_fixture(tmp_path)
    result = _extract(tmp_path, resolver)
    calls = {(e["source"], e["target"]) for e in result.edges if e["relation"] == "calls"}

    # (a) cross-file: the call resolves to the *definition* node in mod.ts,
    # not a phantom in the calling file's namespace.
    assert ("src_consumer_ts_alpha", "src_mod_ts_target") in calls
    assert not any(tgt == "src_consumer_ts_target" for _src, tgt in calls), (
        "cross-file call must not resolve to a same-file phantom"
    )

    # (c) a second, distinct function calling the same target survives dedup.
    assert ("src_consumer_ts_beta", "src_mod_ts_target") in calls

    # The source is the enclosing function, never the file node.
    assert not any(src == "src_consumer_ts" for src, tgt in calls if tgt == "src_mod_ts_target")

    # (b) the arrow function nested in the array/object literal is its own caller.
    arrow_callers = [src for src, tgt in calls if tgt == "src_mod_ts_target" and src.startswith("src_consumer_ts_run")]
    assert len(arrow_callers) == 1, f"expected one arrow caller, got {arrow_callers}"


def test_arrow_caller_is_a_materialized_function_node(tmp_path: Path) -> None:
    _ts_fixture(tmp_path)
    result = _extract(tmp_path, "disabled")
    nodes = {n["id"]: n for n in result.nodes}

    calls = [e for e in result.edges if e["relation"] == "calls"]
    arrow_src = next(e["source"] for e in calls if e["target"] == "src_mod_ts_target" and e["source"].startswith("src_consumer_ts_run"))

    # The anonymous arrow must have been materialized as a real function node
    # (not left dangling for build_graph to invent as kind="unknown").
    assert arrow_src in nodes
    assert nodes[arrow_src]["kind"] == "function"
    assert nodes[arrow_src]["source_file"] == "src/consumer.ts"


def _cjs_fixture(tmp_path: Path) -> None:
    """Every module-boundary shape #49 covers, CommonJS and ESM side by side."""
    _write(
        tmp_path / "src" / "mod.js",
        "function objLit(n) { return n; }\n"
        "function propAssign(n) { return n; }\n"
        "module.exports = { objLit };\n"
        "module.exports.propAssign = propAssign;\n",
    )
    _write(
        tmp_path / "src" / "esmmod.js",
        "export function esmNamed(n) { return n; }\n",
    )
    _write(
        tmp_path / "src" / "consumer.js",
        "const m = require('./mod');\n"
        "const { objLit } = require('./mod');\n"
        "function nsObjLit() { return m.objLit(1); }\n"
        "function nsPropAssign() { return m.propAssign(2); }\n"
        "function destructured() { return objLit(3); }\n",
    )
    _write(
        tmp_path / "src" / "esmconsumer.js",
        "import * as ns from './esmmod';\n"
        "import { esmNamed } from './esmmod';\n"
        "export function esmNamespace() { return ns.esmNamed(4); }\n"
        "export function esmDirect() { return esmNamed(5); }\n",
    )


def test_require_emits_an_import_edge(tmp_path: Path) -> None:
    """A `require()` is a real import, and it emitted NO edge at all (#49).

    Not merely unresolved -- absent. `require('./mod')` is a call expression,
    so the import extractor never saw it, no candidate edge entered the graph,
    and `imports.total` could not count what was never detected. That is why
    `imported-by src/mod.js` answered nothing at decision_grade on a file
    required twice: a resolution ratio cannot see a missing SITE.
    """
    _cjs_fixture(tmp_path)
    result = _extract(tmp_path, "disabled")
    imports = {(e["source"], e["target"]) for e in result.edges if e["relation"] == "imports"}

    assert ("src_consumer_js", "src_mod_js") in imports
    # The ESM control: it always worked, and must keep working.
    assert ("src_esmconsumer_js", "src_esmmod_js") in imports


def test_unresolvable_require_is_an_external_import_like_its_esm_twin(tmp_path: Path) -> None:
    """A bare-package require must behave exactly as `import` from the same
    package does -- EXTERNAL_IMPORT, not a missing edge and not an in-repo one.
    Otherwise the fix trades a blind spot for a false in-repo dependency."""
    _write(tmp_path / "src" / "a.js", "const lodash = require('lodash');\nlodash.map([]);\n")
    _write(tmp_path / "src" / "b.js", "import lodash from 'lodash';\n")
    result = _extract(tmp_path, "disabled")
    by_source = {
        e["source"]: e for e in result.edges if e["relation"] == "imports"
    }

    assert by_source["src_a_js"]["confidence"] == "EXTERNAL_IMPORT"
    assert by_source["src_a_js"]["confidence"] == by_source["src_b_js"]["confidence"]


@pytest.mark.parametrize(
    ("caller", "target"),
    [
        ("src_consumer_js_destructured", "src_mod_js_objlit_cea379"),
        ("src_consumer_js_nsobjlit_2108d6", "src_mod_js_objlit_cea379"),
        ("src_consumer_js_nspropassign_0f039e", "src_mod_js_propassign_1672d4"),
        ("src_esmconsumer_js_esmnamespace_e6d461", "src_esmmod_js_esmnamed_0d70f3"),
    ],
    ids=["cjs-destructured", "cjs-namespace", "cjs-namespace-propassign", "esm-namespace"],
)
def test_module_boundary_calls_bind_to_their_definition(
    tmp_path: Path, caller: str, target: str
) -> None:
    """Four shapes that all landed on a same-file phantom instead of the target.

    Only `import { f }` bound before this. `const { f } = require()` was
    declared as `ts-destructured-locals-unbound`; the two module-object shapes
    and ESM `import * as ns` were undeclared until 2026-08-10. Python already
    binds the module-object shape via its alias bindings, so this is a mirror of
    an in-tree design rather than a new one.
    """
    _cjs_fixture(tmp_path)
    result = _extract(tmp_path, "disabled")
    calls = {(e["source"], e["target"]) for e in result.edges if e["relation"] == "calls"}

    assert (caller, target) in calls


@pytest.mark.parametrize(
    "shadow",
    [
        "function f() { const m = { real: () => 9 }; return m.real(1); }",
        "function f(m) { return m.real(1); }",
        "function f() { const { real } = { real: () => 9 }; return real(1); }",
    ],
    ids=["inner-const", "parameter", "inner-destructure"],
)
def test_a_shadowed_module_local_does_not_bind_to_the_module(
    tmp_path: Path, shadow: str
) -> None:
    """A wrong edge is worse than a missing one, and this fix could create them.

    The binding maps are FILE-level while calls are walked per scope, so an
    inner `const m = ...`, a parameter named `m`, or an inner destructure of the
    same name all look identical to the module binding at resolution time. The
    guard is deliberately blunt: a name bound more than once anywhere in the
    file is not trusted as a module binding at all. That fails CLOSED -- it
    gives up an edge rather than inventing one -- which is the right direction
    for a graph whose empty answers are already graded honestly.
    """
    _write(tmp_path / "src" / "mod.js", "function real(n) { return n; }\nmodule.exports = { real };\n")
    _write(
        tmp_path / "src" / "consumer.js",
        "const m = require('./mod');\n"
        "const { real } = require('./mod');\n"
        f"{shadow}\n"
        "module.exports = { f };\n",
    )
    result = _extract(tmp_path, "disabled")
    calls = {(e["source"], e["target"]) for e in result.edges if e["relation"] == "calls"}

    assert ("src_consumer_js_f", "src_mod_js_real") not in calls, (
        "the local binding shadows the module one; claiming the module's "
        "definition here would put a caller in `callers real` that does not exist"
    )


def test_an_unshadowed_module_local_still_binds(tmp_path: Path) -> None:
    """Falsifiability control: the guard must not simply disable the feature.

    Dropping every module binding would satisfy the test above and undo #49
    entirely.
    """
    _write(tmp_path / "src" / "mod.js", "function real(n) { return n; }\nmodule.exports = { real };\n")
    _write(
        tmp_path / "src" / "consumer.js",
        "const m = require('./mod');\n"
        "function f() { return m.real(1); }\n"
        "module.exports = { f };\n",
    )
    result = _extract(tmp_path, "disabled")
    calls = {(e["source"], e["target"]) for e in result.edges if e["relation"] == "calls"}

    assert ("src_consumer_js_f", "src_mod_js_real") in calls


def test_a_module_object_call_is_not_classified_external(tmp_path: Path) -> None:
    """Falsifiability control: binding must not be bought with a wrong tag.

    An edge tagged EXTERNAL_CALL is excluded from the health denominator, so
    "resolved" and "excused from the ratio" look identical on the summary line.
    `m` resolves in-repo, so its calls are in-repo calls.
    """
    _cjs_fixture(tmp_path)
    result = _extract(tmp_path, "disabled")
    edge = next(
        e for e in result.edges
        if e["relation"] == "calls"
        and e["source"] == "src_consumer_js_nsobjlit_2108d6"
        and e["target"] == "src_mod_js_objlit_cea379"
    )

    assert edge.get("confidence") != "EXTERNAL_CALL"


def _golden_graph():
    nodes = [
        {"id": "src_app", "kind": "file", "name": "app.ts", "source_file": "src/app.ts"},
        {"id": "src_app_main", "kind": "function", "name": "main", "source_file": "src/app.ts"},
        {"id": "src_lib", "kind": "file", "name": "lib.ts", "source_file": "src/lib.ts"},
        {"id": "src_lib_helper", "kind": "function", "name": "helper", "source_file": "src/lib.ts"},
    ]
    edges = [
        {"source": "src_app", "target": "src_lib", "relation": "imports"},
        {"source": "src_app_main", "target": "src_lib_helper", "relation": "calls"},
    ]
    return build_graph(nodes, edges)


def test_query_verb_outputs_are_golden_stable() -> None:
    """Exact-output pins so interface refactors are provably inert."""
    g = _golden_graph()
    # Pinned verbatim from an actual resolution_health(g) run over the fixture
    # above (schema-3 shape) — independent of the function under test.
    health_block = {
        "schema": 3,
        "placeholder_nodes": {"total": 4, "unknown": 0, "share": 0.0},
        "by_relation": {
            "calls": {"total": 1, "bound": 1, "ratio": 1.0, "external": 0},
            "imports": {"total": 1, "bound": 1, "ratio": 1.0, "external": 0},
        },
        "by_language": {
            "other": {
                "calls": {"total": 1, "bound": 1, "ratio": 1.0, "external": 0},
                "imports": {"total": 1, "bound": 1, "ratio": 1.0, "external": 0},
            }
        },
        "healthy": True,
        "threshold": 0.8,
    }
    # Pinned verbatim from actual `answer` output (spec 2026-07-26): the golden
    # fixture's edges carry no source_file, so resolution_health's by_language
    # bucket is keyed "other" and the node-seeded "typescript" language never
    # has a matching health cell -> health is empty but the language-scoped
    # caveat still fires (relations/languages match on the seed's language,
    # independent of whether a health cell exists for it).
    # One entry after #49. The three JavaScript codes that preceded it were
    # retired on re-measured evidence the same day; what remains is the dynamic
    # residue, which covers BOTH relations, so it appears on the imports-only
    # block too -- that block previously had no caveats at all.
    js_dynamic_caveat = {
        "code": "js-dynamic-module-load-unmodelled",
        "summary": (
            "a dynamic module load -- require(expr) with a non-literal argument, or an "
            "import() expression -- emits no import edge and binds no callable name, so "
            "an empty imported-by or callers result may be wrong"
        ),
    }
    # The other residue of #49: a require-bound name that is rebound elsewhere
    # in the file is distrusted rather than risk a wrong caller. `calls` only,
    # so it is absent from the imports-only block below.
    js_shadowed_caveat = {
        "code": "js-shadowed-module-local-unbound",
        "summary": (
            "when a name bound by require() is also bound elsewhere in the same file "
            "(an inner declaration, a parameter), calls through it are left unbound "
            "rather than risk claiming the module's definition"
        ),
    }
    # These blocks all carry `health: {}` -- see the comment above for why the
    # fixture produces no cell for "typescript". Until #12 they also graded
    # `decision_grade`, i.e. this golden pinned the very defect #12 described:
    # a confident grade backed by zero measurement. They now grade `advisory`,
    # since every one of these answers is non-empty but unmeasured. An empty
    # one would grade `inconclusive`.
    #
    # `calls-unattributable-receiver-false-external` was retired by #14, so it
    # no longer appears in any caveat list here.
    # callers, calls and reaches walk `references` as well (#182). It has no
    # health cell, so it names what was walked and leaves the grade alone.
    answer_calls_only = {
        "schema": 1,
        "relations": ["calls", "references"],
        "languages": ["typescript"],
        "health": {},
        "grade": "advisory",
        "caveats": [js_shadowed_caveat, js_dynamic_caveat],
    }
    answer_calls_and_imports = {
        "schema": 1,
        "relations": ["calls", "imports"],
        "languages": ["typescript"],
        "health": {},
        "grade": "advisory",
        "caveats": [js_shadowed_caveat, js_dynamic_caveat],
    }
    answer_imports_only = {
        "schema": 1,
        "relations": ["imports"],
        "languages": ["typescript"],
        "health": {},
        "grade": "advisory",
        "caveats": [js_dynamic_caveat],
    }

    assert query(g, "callers helper") == {
        "schema_version": 1,
        "node": "src_lib_helper",
        "match": {"input": "helper", "node": "src_lib_helper", "type": "name"},
        "count": 1,
        "total": 1,
        "truncated": False,
        "limits": {"max_results": 200},
        "callers": [
            # `via` since the Python value-reference change: how each row of
            # `callers` / `calls` is reached. Additive, in every language.
            {
                "id": "src_app_main", "name": "main", "kind": "function",
                "source_file": "src/app.ts", "via": ["calls"], "sites": {"calls": []},
            }
        ],
        "resolution": [
            {"role": "node", "input": "helper", "node": "src_lib_helper", "type": "name"}
        ],
        "resolution_health": health_block,
        "inconclusive": False,
        "answer": answer_calls_only,
    }
    assert query(g, "calls main") == {
        "schema_version": 1,
        "node": "src_app_main",
        "match": {"input": "main", "node": "src_app_main", "type": "name"},
        "count": 1,
        "total": 1,
        "truncated": False,
        "limits": {"max_results": 200},
        "calls": [
            {
                "id": "src_lib_helper", "name": "helper", "kind": "function",
                "source_file": "src/lib.ts", "via": ["calls"], "sites": {"calls": []},
            }
        ],
        "resolution": [
            {"role": "node", "input": "main", "node": "src_app_main", "type": "name"}
        ],
        "resolution_health": health_block,
        "inconclusive": False,
        "answer": answer_calls_only,
    }
    assert query(g, "depends-on src_app") == {
        "schema_version": 1,
        "node": "src_app",
        "match": {"input": "src_app", "node": "src_app", "type": "exact-id"},
        "count": 1,
        "total": 1,
        "truncated": False,
        "limits": {"max_results": 200},
        "depends_on": [
            {"id": "src_lib", "name": "lib.ts", "kind": "file", "source_file": "src/lib.ts"}
        ],
        "resolution": [
            {"role": "node", "input": "src_app", "node": "src_app", "type": "exact-id"}
        ],
        "resolution_health": health_block,
        "inconclusive": False,
        "answer": answer_calls_and_imports,
    }
    assert query(g, "imported-by src_lib") == {
        "schema_version": 1,
        "node": "src_lib",
        "match": {"input": "src_lib", "node": "src_lib", "type": "exact-id"},
        "count": 1,
        "total": 1,
        "truncated": False,
        "limits": {"max_results": 200},
        "imported_by": [
            {"id": "src_app", "name": "app.ts", "kind": "file", "source_file": "src/app.ts"}
        ],
        "resolution": [
            {"role": "node", "input": "src_lib", "node": "src_lib", "type": "exact-id"}
        ],
        "resolution_health": health_block,
        "inconclusive": False,
        "answer": answer_imports_only,
    }
    assert query(g, "reaches main -> helper") == {
        "schema_version": 1,
        "source": "src_app_main",
        "target": "src_lib_helper",
        "match": {
            "source": {"input": "main", "node": "src_app_main", "type": "name"},
            "target": {"input": "helper", "node": "src_lib_helper", "type": "name"},
        },
        "length": 1,
        "path": [
            {"id": "src_app_main", "name": "main", "kind": "function", "source_file": "src/app.ts"},
            {
                "id": "src_lib_helper", "name": "helper", "kind": "function",
                "source_file": "src/lib.ts", "via": ["calls"],
            },
        ],
        "truncated": False,
        "limits": {"max_depth": 32},
        "resolution": [
            {"role": "source", "input": "main", "node": "src_app_main", "type": "name"},
            {"role": "target", "input": "helper", "node": "src_lib_helper", "type": "name"},
        ],
        "answer": answer_calls_only,
    }
    assert query(g, "path src_app -> src_lib") == {
        "schema_version": 1,
        "source": "src_app",
        "target": "src_lib",
        "match": {
            "source": {"input": "src_app", "node": "src_app", "type": "exact-id"},
            "target": {"input": "src_lib", "node": "src_lib", "type": "exact-id"},
        },
        "length": 1,
        "path": [
            {"id": "src_app", "name": "app.ts", "kind": "file"},
            {"id": "src_lib", "name": "lib.ts", "kind": "file"},
        ],
        "truncated": False,
        "limits": {"max_depth": 32},
        "resolution": [
            {"role": "source", "input": "src_app", "node": "src_app", "type": "exact-id"},
            {"role": "target", "input": "src_lib", "node": "src_lib", "type": "exact-id"},
        ],
        "answer": answer_calls_and_imports,
    }
    assert query(g, "community-of src_app") == {
        "schema_version": 1,
        "node": "src_app",
        "match": {"input": "src_app", "node": "src_app", "type": "exact-id"},
        "community": None,
        "name": "app.ts",
        "resolution": [
            {"role": "node", "input": "src_app", "node": "src_app", "type": "exact-id"}
        ],
        # Empty AND unmeasured -> inconclusive, not advisory. This is the pair
        # #12 turns on: the same zero-cell block grades differently depending on
        # whether the answer found anything.
        "answer": {
            **answer_calls_and_imports,
            "grade": "inconclusive",
            "empty_meaning": "no community assigned",
        },
    }

    stats = query(g, "stats")
    density = stats.pop("density")
    assert density == pytest.approx(2 / 12)
    assert stats == {
        "schema_version": 1,
        "resolution": [],
        "resolution_health": health_block,
        "node_count": 4,
        "edge_count": 2,
        "community_count": 0,
        "nodes_by_kind": {"file": 2, "function": 2},
        "edges_by_relation": {"imports": 1, "calls": 1},
        "top_incoming": [
            {"id": "src_lib", "name": "lib.ts", "kind": "file", "source_file": "src/lib.ts", "in_degree": 1},
            {"id": "src_lib_helper", "name": "helper", "kind": "function", "source_file": "src/lib.ts", "in_degree": 1},
            {"id": "src_app", "name": "app.ts", "kind": "file", "source_file": "src/app.ts", "in_degree": 0},
            {"id": "src_app_main", "name": "main", "kind": "function", "source_file": "src/app.ts", "in_degree": 0},
        ],
        "top_outgoing": [
            {"id": "src_app", "name": "app.ts", "kind": "file", "source_file": "src/app.ts", "out_degree": 1},
            {"id": "src_app_main", "name": "main", "kind": "function", "source_file": "src/app.ts", "out_degree": 1},
            {"id": "src_lib", "name": "lib.ts", "kind": "file", "source_file": "src/lib.ts", "out_degree": 0},
            {"id": "src_lib_helper", "name": "helper", "kind": "function", "source_file": "src/lib.ts", "out_degree": 0},
        ],
    }


def test_query_error_outputs_are_golden_stable() -> None:
    g = _golden_graph()

    assert query(g, "") == {
        "schema_version": 1,
        "error": "empty query",
        "error_code": "empty_query",
    }

    unknown = query(g, "how does pairing work")
    assert unknown["error"] == "unknown query verb: how"
    assert unknown["error_code"] == "unknown_query_verb"
    assert any("graphite search" in s for s in unknown["suggestions"])
    assert any("graphite capabilities" in s for s in unknown["suggestions"])
    assert any("callers" in s for s in unknown["suggestions"])

    assert query(g, "callers zzqx") == {
        "schema_version": 1,
        "error": "node not found: zzqx",
        "error_code": "node_not_found",
        "candidates": [],
    }
    assert query(g, "path src_app") == {
        "schema_version": 1,
        "error": "path query format: path <a> -> <b>",
        "error_code": "invalid_query_format",
    }
    assert query(g, "reaches src_app") == {
        "schema_version": 1,
        "error": "reaches query format: reaches <a> -> <b>",
        "error_code": "invalid_query_format",
    }
    # `no_path` is the one error that resolved its targets, and since #76 it
    # says so and is graded by them. Both ends are `.ts` files, so the scope is
    # typescript. This fixture's edges carry no source_file, so they are counted
    # under "other" and typescript has no cell: nothing was measured for the
    # answer, and an empty answer nothing measured is `inconclusive` (#12).
    #
    # It is NOT graded against "other". That was the defect of 2026-07-31
    # (operation-firewall dogfooding): with no resolved seeds, the grade fell
    # back to every language in `by_language` and read a bucket that has
    # nothing to do with src_lib or src_app. That cell is healthy here (1.0),
    # so a grade taken from it would read `advisory` and fail this assertion.
    no_path = query(g, "reaches src_lib -> src_app")
    answer = no_path.pop("answer")
    assert no_path == {
        "schema_version": 1,
        "error": "no call path from src_lib to src_app",
        "error_code": "no_path",
        "truncated": False,
        "limits": {"max_depth": 32},
        "resolution": [
            {"role": "source", "input": "src_lib", "node": "src_lib", "type": "exact-id"},
            {"role": "target", "input": "src_app", "node": "src_app", "type": "exact-id"},
        ],
        "inconclusive": True,
    }
    assert {key: answer[key] for key in ("schema", "relations", "languages", "health", "grade", "empty_meaning")} == {
        "schema": 1,
        "relations": ["calls", "references"],
        "languages": ["typescript"],
        "health": {},
        "grade": "inconclusive",
        "empty_meaning": "no call path found within depth",
    }


def test_call_graph_query_verbs(tmp_path: Path) -> None:
    _ts_fixture(tmp_path)
    result = _extract(tmp_path, "auto")
    g = build_graph(result.nodes, result.edges)

    # callers <symbol> — function-level predecessors, file node excluded.
    callers = query(g, "callers target")
    ids = {c["id"] for c in callers["callers"]}
    assert "src_consumer_ts_alpha" in ids
    assert "src_consumer_ts_beta" in ids
    assert any(i.startswith("src_consumer_ts_run") for i in ids)
    assert "src_consumer_ts" not in ids  # the file must NOT be a caller
    assert len(callers["callers"]) == 3
    for c in callers["callers"]:
        assert c["kind"] == "function"
        assert c["source_file"]  # id/name/kind/source_file all present

    # calls <symbol> (and its callees alias) — function-level successors.
    callees = query(g, "calls alpha")
    assert any(c["id"] == "src_mod_ts_target" for c in callees["calls"])
    assert query(g, "callees alpha")["calls"] == callees["calls"]

    # reaches <a> -> <b> — directed path restricted to call/reference edges.
    reach = query(g, "reaches delta -> target")
    path_ids = [p["id"] for p in reach["path"]]
    assert path_ids[0] == "src_consumer_ts_delta"
    assert path_ids[-1] == "src_mod_ts_target"
    assert "src_consumer_ts_alpha" in path_ids


def test_reaches_reports_no_path_when_unreachable(tmp_path: Path) -> None:
    _ts_fixture(tmp_path)
    result = _extract(tmp_path, "disabled")
    g = build_graph(result.nodes, result.edges)
    # target does not call gamma, so no call path exists.
    res = query(g, "reaches target -> gamma")
    assert "error" in res


def test_existing_query_verbs_unchanged(tmp_path: Path) -> None:
    _ts_fixture(tmp_path)
    result = _extract(tmp_path, "disabled")
    g = build_graph(result.nodes, result.edges)

    stats = query(g, "stats")
    assert stats["node_count"] > 0 and "edge_count" in stats
    # consumer.ts imports mod.ts -> depends-on/imported-by still work at file level.
    dep = query(g, "depends-on src/consumer.ts")
    assert "depends_on" in dep
    assert "error" not in query(g, "imported-by src/mod.ts")


def test_stats_includes_breakdowns_and_top_degree_nodes(tmp_path: Path) -> None:
    _ts_fixture(tmp_path)
    result = _extract(tmp_path, "disabled")
    g = build_graph(result.nodes, result.edges)

    stats = query(g, "stats")
    assert stats["nodes_by_kind"].get("function", 0) >= 5
    assert stats["nodes_by_kind"].get("file", 0) == 2
    assert stats["edges_by_relation"].get("calls", 0) >= 4
    assert 1 <= len(stats["top_incoming"]) <= 5
    assert 1 <= len(stats["top_outgoing"]) <= 5
    # target is the most-called symbol in the fixture.
    top_ids = {n["id"] for n in stats["top_incoming"]}
    assert "src_mod_ts_target" in top_ids
    for entry in stats["top_incoming"]:
        assert {"id", "name", "kind", "source_file", "in_degree"} <= set(entry)
    assert "community_count" in stats


def test_query_reports_match_type_and_alternates(tmp_path: Path) -> None:
    """How a token matched must be visible, so fuzzy/ambiguous picks aren't silent."""
    _write(tmp_path / "src" / "a.ts", "export function dupe() { return 1; }\n")
    _write(tmp_path / "src" / "b.ts", "export function dupe() { return 2; }\n")
    result = _extract(tmp_path, "disabled")
    g = build_graph(result.nodes, result.edges)

    exact = query(g, "calls src_a_ts_dupe")
    assert exact["match"] == {"input": "src_a_ts_dupe", "node": "src_a_ts_dupe", "type": "exact-id"}

    by_name = query(g, "calls dupe")
    assert by_name["match"]["type"] == "name"
    assert by_name["match"]["alternates"], "second same-named fn must be reported"
    assert {by_name["node"], *by_name["match"]["alternates"]} == {"src_a_ts_dupe", "src_b_ts_dupe"}

    by_path = query(g, "depends-on src/a.ts")
    assert by_path["match"]["type"] == "path-suffix"
    assert by_path["node"] == "src_a_ts"


def test_query_by_name_prefers_shallower_path_on_basename_collision(tmp_path: Path) -> None:
    """Multiple files can share a basename (README.md at root and nested). A
    bare basename token with no path segments should resolve to the
    repo-root file, not whichever node id happens to sort first
    alphabetically (found via operation-firewall dogfooding, 2026-07-31:
    "README.md" matched hooks/README.md over the root file purely because
    "hooks_readme_md_393895" < "readme" as strings, with zero preference for path
    depth)."""
    _write(tmp_path / "README.md", "# root\n")
    _write(tmp_path / "hooks" / "README.md", "# hooks\n")
    result = _extract(tmp_path, "disabled")
    g = build_graph(result.nodes, result.edges)

    by_name = query(g, "calls README.md")
    assert by_name["match"]["type"] == "name"
    matched_node = by_name["match"]["node"]
    assert g.nodes[matched_node]["source_file"].replace("\\", "/") == "README.md"


def test_not_found_error_suggests_close_candidates(tmp_path: Path) -> None:
    """Agents pass slightly-wrong node refs; the error must offer corrections."""
    _ts_fixture(tmp_path)
    result = _extract(tmp_path, "disabled")
    g = build_graph(result.nodes, result.edges)

    # `alpha()` (with call parens) matches no node id/name/path exactly.
    res = query(g, "callers src/consumer.ts:nosuchfn alpha()")
    assert "error" in res
    candidate_ids = {c["id"] for c in res["candidates"]}
    assert "src_consumer_ts_alpha" in candidate_ids

    # path variant reports candidates for the missing endpoint too.
    res = query(g, "path src/consumer.ts -> mod.zz")
    assert "error" in res
    assert isinstance(res.get("candidates"), list)

    # Complete gibberish yields an empty (but present) candidate list.
    res = query(g, "callers zzz_qqq_www")
    assert "error" in res
    assert res["candidates"] == []


def test_safe_label_strips_non_ascii_and_collapses_whitespace() -> None:
    # Synthetic names come from arbitrary source strings; the node label must
    # stay console-safe (this is what broke `query` printing on cp1252 Windows).
    assert _safe_label("a ↔ b") == "a b"
    assert _safe_label("multi\n  line\tname") == "multi line name"
    assert _safe_label("\U0001f600\U0001f600") == "anon"
    assert _safe_label(None) == "anon"
    assert all(ord(c) < 128 for c in _safe_label("route → \U0001f680 handler"))


def test_synthetic_callback_name_from_unicode_string_arg_is_ascii(tmp_path: Path) -> None:
    _write(
        tmp_path / "src" / "svc.ts",
        "export function target() { return 1; }\n",
    )
    _write(
        tmp_path / "src" / "app.ts",
        "import { target } from './svc';\n"
        "route('sync ↔ store', () => { target(); });\n",
    )
    result = _extract(tmp_path, "disabled")
    calls = [e for e in result.edges if e["relation"] == "calls" and e["target"] == "src_svc_ts_target"]
    assert calls, "callback should call the cross-file target"
    nodes = {n["id"]: n for n in result.nodes}
    for e in calls:
        name = nodes[e["source"]]["name"]
        assert all(ord(c) < 128 for c in name), f"label not console-safe: {name!r}"


def _py_fixture(tmp_path: Path) -> None:
    _write(
        tmp_path / "mod.py",
        "def helper():\n"
        "    return 1\n"
        "\n"
        "def caller_one():\n"
        "    return helper()\n"
        "\n"
        "def caller_two():\n"
        "    return helper()\n",
    )


def test_python_calls_are_function_scoped(tmp_path: Path) -> None:
    # Also guards against the latent NameError in the Python extraction path.
    _py_fixture(tmp_path)
    result = _extract(tmp_path, "disabled")
    calls = {(e["source"], e["target"]) for e in result.edges if e["relation"] == "calls"}

    assert ("mod_py_caller_one", "mod_py_helper") in calls
    assert ("mod_py_caller_two", "mod_py_helper") in calls
    # attributed to the enclosing function, never the file node.
    # The file node's id is `mod_py` (#58 kept the extension); this guard read
    # `src == "mod"` and could not fail. Pin the id it compares against.
    assert {n["id"] for n in result.nodes if n["kind"] == "file"} == {"mod_py"}
    assert not any(src == "mod_py" for src, tgt in calls if tgt == "mod_py_helper")

    g = build_graph(result.nodes, result.edges)
    callers = query(g, "callers helper")
    ids = {c["id"] for c in callers["callers"]}
    assert ids == {"mod_py_caller_one", "mod_py_caller_two"}


# --- method dispatch: `recv.method()` resolves to the class method definition ---


def _method_fixture(tmp_path: Path) -> None:
    """A store class in one file; a consumer that dispatches on an instance of it.

    Mirrors the real shape (profit-console.ts calling store.listProfitVerdicts):
    the receiver's type arrives via `import type`, and the call is a member
    expression on that instance.
    """
    _write(
        tmp_path / "src" / "store.ts",
        "export class Store {\n"
        "  async listVerdicts(limit = 500) { return []; }\n"
        "  async putThing(x: number) { return x; }\n"
        "}\n",
    )
    _write(
        tmp_path / "src" / "consumer.ts",
        "import type { Store } from './store';\n"
        "export async function loadConsole(store: Store) {\n"
        "  const rows = await store.listVerdicts(500);\n"
        "  return rows.length;\n"
        "}\n",
    )


def test_member_call_links_to_class_method_cross_file(tmp_path: Path) -> None:
    _method_fixture(tmp_path)
    result = _extract(tmp_path, "disabled")
    calls = {(e["source"], e["target"]) for e in result.edges if e["relation"] == "calls"}

    # The member call on the instance links to the *definition* in store.ts.
    assert ("src_consumer_ts_loadconsole_de4e83", "src_store_ts_listverdicts_9dd977") in calls
    # ...and not to a leftover file-namespaced phantom in the calling file.
    assert not any(tgt == "src_consumer_ts_store_listverdicts" for _s, tgt in calls)

    # The private dispatch annotation must never leak into the graph.
    assert all("_member" not in e for e in result.edges)

    # The method definition node is tagged so the post-pass can find it.
    nodes = {n["id"]: n for n in result.nodes}
    assert nodes["src_store_ts_listverdicts_9dd977"].get("is_method") is True

    g = build_graph(result.nodes, result.edges)
    # callers <method> now includes the cross-file dispatch caller.
    callers = query(g, "callers listVerdicts")
    assert "src_consumer_ts_loadconsole_de4e83" in {c["id"] for c in callers["callers"]}
    # calls <caller> lists the resolved method as a callee.
    callees = query(g, "calls loadConsole")
    assert any(c["id"] == "src_store_ts_listverdicts_9dd977" for c in callees["calls"])


def test_member_call_ambiguous_small_set_links_to_all(tmp_path: Path) -> None:
    # Two classes define `refresh`; the receiver type is unknown (`any`). The
    # documented policy for a small ambiguous set is to link to every candidate.
    _write(tmp_path / "src" / "a.ts", "export class A {\n  async refresh() { return 1; }\n}\n")
    _write(tmp_path / "src" / "b.ts", "export class B {\n  async refresh() { return 2; }\n}\n")
    _write(tmp_path / "src" / "use.ts", "export function run(x: any) { return x.refresh(); }\n")

    result = _extract(tmp_path, "disabled")
    calls = {(e["source"], e["target"]) for e in result.edges if e["relation"] == "calls"}
    assert ("src_use_ts_run", "src_a_ts_refresh") in calls
    assert ("src_use_ts_run", "src_b_ts_refresh") in calls

    g = build_graph(result.nodes, result.edges)
    caller_ids = {c["id"] for c in query(g, "callers refresh")["callers"]}
    assert "src_use_ts_run" in caller_ids


def test_member_call_over_cap_is_left_unresolved(tmp_path: Path) -> None:
    # Four classes share the method name -> exceeds _MAX_METHOD_DISPATCH_CANDIDATES,
    # so the call is left as an unresolved phantom (linked to none of them).
    for i in range(4):
        _write(
            tmp_path / "src" / f"c{i}.ts",
            f"export class C{i} {{\n  async shared() {{ return {i}; }}\n}}\n",
        )
    _write(tmp_path / "src" / "use.ts", "export function run(x: any) { return x.shared(); }\n")

    result = _extract(tmp_path, "disabled")
    calls = {(e["source"], e["target"]) for e in result.edges if e["relation"] == "calls"}

    real_method_ids = {f"src_c{i}_shared" for i in range(4)}
    assert not any(src == "src_use_ts_run" and tgt in real_method_ids for src, tgt in calls), (
        "over-cap dispatch must not link to any candidate"
    )
    # v4: the unresolved member-call phantom is dropped entirely (it points at
    # no real node and previously only polluted degree stats).
    assert ("src_use_ts_run", "src_use_ts_x_shared") not in calls
    assert not any(src == "src_use_ts_run" for src, _tgt in calls)
    # And no annotation leaked.
    assert all("_member" not in e for e in result.edges)


def test_edges_with_different_relations_between_one_pair_are_not_lost() -> None:
    """#1: build_graph deduped on (source, target) only, so a second edge with a
    DIFFERENT relation was dropped outright -- its relation lost and its weight
    blended into the survivor. Measured live before the fix: 109 such pairs in
    graphite's own graph, 390 in open-design, all (calls, contains).
    """
    from graphite.graph import build_graph, edge_relations

    nodes = [
        {"id": "f", "kind": "file", "name": "a.py", "source_file": "a.py"},
        {"id": "f_go", "kind": "function", "name": "go", "source_file": "a.py"},
    ]
    edges = [
        {"source": "f", "target": "f_go", "relation": "calls", "weight": 1.0},
        {"source": "f", "target": "f_go", "relation": "contains", "weight": 1.0},
    ]

    g = build_graph(nodes, edges)
    data = g["f"]["f_go"]

    assert set(edge_relations(data)) == {"calls", "contains"}, (
        f"a relation was dropped: {data}"
    )


def test_merged_edge_weight_folds_the_incoming_value_not_a_flat_one() -> None:
    """The old merge added a flat +1.0, discarding the edge's own weight."""
    from graphite.graph import build_graph

    nodes = [
        {"id": "a", "kind": "function", "name": "a", "source_file": "a.py"},
        {"id": "b", "kind": "function", "name": "b", "source_file": "a.py"},
    ]
    edges = [
        {"source": "a", "target": "b", "relation": "calls", "weight": 2.0},
        {"source": "a", "target": "b", "relation": "calls", "weight": 3.0},
    ]

    g = build_graph(nodes, edges)

    assert g["a"]["b"]["weight"] == 5.0


def test_edge_relations_reads_a_plain_edge() -> None:
    from graphite.graph import edge_relations

    assert edge_relations({"relation": "calls"}) == ("calls",)
    assert edge_relations({}) == ()


def test_health_counts_a_relation_that_collided_with_another() -> None:
    """A measured relation must not vanish from health because it shared a pair."""
    from graphite.graph import build_graph
    from graphite.health import resolution_health

    nodes = [
        {"id": "a", "kind": "file", "name": "a.py", "source_file": "a.py"},
        {"id": "b", "kind": "file", "name": "b.py", "source_file": "b.py"},
    ]
    edges = [
        {"source": "a", "target": "b", "relation": "calls", "source_file": "a.py"},
        {"source": "a", "target": "b", "relation": "imports", "source_file": "a.py"},
    ]

    health = resolution_health(build_graph(nodes, edges))

    assert health["by_relation"]["calls"]["total"] == 1
    assert health["by_relation"]["imports"]["total"] == 1, (
        "the imports edge collided with calls and was previously invisible to health"
    )
