"""An independent oracle for Python value references (rounds 303, 362).

Written to GRADE graphite's `references` edges, not to replace them. A value
reference is a function handed on by name -- an argument, the right of an
assignment, a container element -- which graphite records as an edge from
the function that passes it to the function passed.

Truth comes from CPython: `symtable` says how each function classifies a
name, and the `ast` of the resolving scope says which binder it is (the
model is `scripts/pyscopeoracle.py`'s, which graded call binding). Value
positions are read from the `ast`, not from tree-sitter, so they are stated
a second time in other terms. graphite's side is the BUILT graph: the real
`extract_all` and `build_graph` over the corpus's Python files, read back as
(passing definition, passed definition) pairs.

The comparison is exhaustive, with no sampling: every pair the graph holds
and every pair the truth expects is scored.

Modes
-----
  measure ROOT [--only PREFIX] [--binding engine|first-draft]
               [--max-fn-rate R] [--out FILE]

`--binding first-draft` is the CONTROL. It replaces graphite's side with a
binding known to be wrong (names bound across a whole file, no scopes). It
must report false references, or the oracle is blind; it exits 1 when it
reports none. `--binding engine` exits 1 on any false reference, or when
the miss rate is over `--max-fn-rate`.

What it CANNOT see -- published so it does not grade its own blind spot
----------------------------------------------------------------------
* Pairs, not sites: the built graph keeps one edge per pair, so two uses in
  one function of one target are one pair. A wrong SITE inside a function
  that also holds a right one for the same target is not seen.
* Module resolution is graphite's own (`SourceIndex`). What is checked
  independently is which binding a name reaches and what that denotes.
* A name some function declares `global` or `nonlocal` and assigns, and a
  name with two def/class/import binders in its scope, are not scored. A
  graph pair that could only come from such a name is counted `unscored`.
* Several definitions of one name in one scope (`if a: def f(): ... else:
  def f(): ...`) are one node in graphite, at one of their lines. A pair
  that ends at any of them is counted `held_on_a_twin_definition`, not
  expected and not false.
* The engine follows a single assignment (`CB = handler`, then `run(CB)` in
  a function). The truth calls `CB` a value, so such a pair would read as
  FALSE here: stricter than the engine, never laxer.
* A function that passes itself on (`map(walk, children)` inside `walk`) is a
  named residual (`residual:self-reference`): the built graph keeps no edge
  from a node to itself, in any relation.
* A function reached only through a re-export is a named residual
  (`residual:reexport`): no pair is expected, and one is not held against
  the engine.
* The oracle and the engine share their notion of what a scope contains.
  Only `symtable`'s local/free/global classification is independent of it;
  `selfcheck.symtable_disagreements` counts where the two disagree.
* Star imports bind nothing it can name.
"""
from __future__ import annotations

import argparse
import ast
import collections
import hashlib
import importlib.util
import json
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

Pair = tuple[str, str]


def _scope_oracle() -> Any:
    """`pyscopeoracle`, loaded from beside this file; `scripts/` is not a package."""
    name = "_pyscopeoracle_for_values"
    if name not in sys.modules:
        path = Path(__file__).with_name("pyscopeoracle.py")
        # A spec for a `.py` path is built whether or not the file exists, so
        # the file is what gets checked; the loader check only narrows the type.
        if not path.is_file():
            raise SystemExit(f"pyvalueoracle: {path.name} is missing from {path.parent}")
        spec = importlib.util.spec_from_file_location(name, path)
        loader = getattr(spec, "loader", None)
        if loader is None:
            raise SystemExit(f"pyvalueoracle: {path} cannot be loaded")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        loader.exec_module(module)
    return sys.modules[name]


PSO = _scope_oracle()
FUNCS, COMPS, Frame = PSO.FUNCS, PSO.COMPS, PSO.Frame
load = PSO.load


# --- CPython's side ---------------------------------------------------------------


def _import_bindings(statement: Any, rel: str, index: Any) -> list[tuple[str, str, Any]]:
    """`pyscopeoracle`'s, but a `from pkg import module` keeps the module's file."""
    out: list[tuple[str, str, Any]] = []
    for local, kind, target in PSO._import_bindings(statement, rel, index):
        if kind == "alias" and target is None and isinstance(statement, ast.ImportFrom):
            names = {a.asname or a.name: a.name for a in statement.names}
            base = statement.module or ""
            sub = f"{base}.{names[local]}" if base else names[local]
            target = index.resolve_python_module(rel, sub, statement.level)
        out.append((local, kind, target))
    return out


class ValueTruth(PSO.TruthModel):
    """The scope model, with an imported module kept as a module, not a bare value."""

    def binders(self, rel: str, scope: Any) -> tuple[dict[str, list[Any]], set[str]]:
        key = (rel, id(scope))
        if key not in self.cache:
            found, imports, comp_targets = PSO._scope_binders(scope)
            for statement in imports:
                for local, kind, target in _import_bindings(statement, rel, self.corpus.index):
                    found[local].append(("import", kind, target))
            self.cache[key] = (found, comp_targets)
        return self.cache[key]

    def in_scope(self, rel: str, scope: Any, name: str, depth: int = 0) -> Any:
        found = self.binders(rel, scope)[0].get(name)
        if found and len(found) == 1 and found[0][0] == "import" and found[0][1] == "alias" and found[0][2]:
            return ("module", found[0][2])
        if found and len(found) > 1 and all(b[0] == "def" for b in found):
            # `if x: def f(): ... else: def f(): ...` -- one name, one of several
            # definitions, and which one is decided when the code runs.
            return ("defs", rel, sorted(b[1] for b in found))
        return super().in_scope(rel, scope, name, depth)


@dataclass
class Truth:
    #: in-scope pairs, each with the sites that state it
    expected: dict[Pair, list[str]] = field(default_factory=dict)
    #: pairs no edge is expected for, and none is held against the engine
    allowed: set[Pair] = field(default_factory=set)
    #: pairs that end at one of several same-name definitions of one scope
    twins: set[Pair] = field(default_factory=set)
    #: (passing definition, name) where the truth could not be scored
    unscored: set[tuple[str, str]] = field(default_factory=set)
    stats: collections.Counter[str] = field(default_factory=collections.Counter)
    disagreements: list[str] = field(default_factory=list)
    parse_errors: int = 0


def _definition_kinds(tree: Any) -> dict[int, str]:
    """line -> "function" | "method" | "class" for every definition in a file."""
    kinds: dict[int, str] = {}

    def visit(node: Any, in_class: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, FUNCS):
                kinds.setdefault(child.lineno, "method" if in_class else "function")
                visit(child, False)
            elif isinstance(child, ast.ClassDef):
                kinds.setdefault(child.lineno, "class")
                visit(child, True)
            else:
                visit(child, in_class)

    visit(tree, False)
    return kinds


def _value_children(node: Any, parent: Any) -> list[Any]:
    """The children of `node` in a VALUE position, by the `ast`'s own shapes.

    Spec §5.1's table, restated: an argument, a keyword's value, the right of
    an assignment, a walrus, a returned or yielded value, an element of a
    list / tuple / set, a dict value, an arm of a conditional, an operand of
    `and`/`or`, the body of a lambda or of a list / set / generator
    comprehension, a class's bases and keywords. Defaults are handled where
    the definition is visited, since they are evaluated outside it.
    """
    if isinstance(node, ast.Call):
        return [a for a in node.args if not isinstance(a, ast.Starred)]
    if isinstance(node, ast.keyword):
        return [node.value] if node.arg is not None else []
    if isinstance(node, ast.ClassDef):  # its keywords are visited as their values
        return [
            *(b for b in node.bases if not isinstance(b, ast.Starred)),
            *(k.value for k in node.keywords if k.arg is not None),
        ]
    if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr, ast.Return, ast.Yield)):
        return [node.value] if node.value is not None else []
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        if isinstance(getattr(node, "ctx", None), (ast.Store, ast.Del)) or isinstance(parent, ast.Subscript):
            return []
        return [e for e in node.elts if not isinstance(e, ast.Starred)]
    if isinstance(node, ast.Dict):
        return [v for k, v in zip(node.keys, node.values) if k is not None]
    if isinstance(node, ast.DictComp):
        return [node.value]
    if isinstance(node, ast.IfExp):
        return [node.body, node.orelse]
    if isinstance(node, ast.BoolOp):
        return list(node.values)
    if isinstance(node, ast.Lambda):
        return [node.body]
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
        return [node.elt]
    return []


def _role(node: Any, child: Any) -> str:
    """How `child` is used by `node`, when it is not a value position."""
    if isinstance(node, ast.Call) and child is node.func:
        return "callee"
    if isinstance(node, ast.Attribute):
        return "attribute"
    if isinstance(node, ast.Compare):
        return "compare"
    return "other"


def truth_references(corpus: Any) -> Truth:
    """Every value reference CPython's scoping says the corpus makes."""
    model = ValueTruth(corpus)
    truth = Truth()
    kinds: dict[str, dict[int, str]] = {}

    def kind_of(rel: str, line: int) -> str | None:
        if rel not in kinds:
            tree = model.tree(rel)
            kinds[rel] = _definition_kinds(tree) if tree is not None else {}
        return kinds[rel].get(line)

    def record(found: Any, source: str, name: str, site: str, in_value: bool, role: str) -> None:
        kind = found[0]
        if kind == "def":
            defined = kind_of(found[1], found[2])
            if defined != "function":
                if in_value:
                    truth.stats["refused:not-a-function"] += 1
                return
            pair = (source, f"{found[1]}:{found[2]}")
            if not in_value:
                truth.stats[f"out-of-scope:{role}"] += 1
            elif pair[0] == pair[1]:
                # A function that passes ITSELF on. `build_graph` keeps no edge
                # from a node to itself, in any relation, so none can be held.
                truth.stats["residual:self-reference"] += 1
            elif len(found) > 3:
                truth.stats["residual:reexport"] += 1
                truth.allowed.add(pair)
            else:
                truth.stats["sites"] += 1
                truth.expected.setdefault(pair, []).append(site)
        elif not in_value:
            return
        elif kind == "defs":
            # graphite keeps ONE node for the definitions of a name in a scope,
            # at one of their lines; a pair that ends at any of them is right.
            truth.stats["residual:twin-definitions"] += 1
            truth.twins.update((source, f"{found[1]}:{line}") for line in found[2])
        elif kind in ("ambiguous", "rebound"):
            truth.stats[f"unscored:{kind}"] += 1
            truth.unscored.add((source, name))
        else:
            truth.stats["refused:value" if kind == "module" else f"refused:{kind}"] += 1

    def judge(node: Any, rel: str, frames: list[Any], source: str, in_value: bool, role: str) -> None:
        site = f"{rel}:{node.lineno}"
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if in_value or role != "callee":
                record(model.resolve(rel, node.id, frames), source, node.id, site, in_value, role)
        elif in_value and isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            root = model.resolve(rel, node.value.id, frames)
            if root[0] == "module":
                # depth 1: a definition the module only imports is a re-export
                record(model.in_module(root[1], node.attr, 1), source, node.attr, site, True, role)
            elif root[0] in ("ambiguous", "rebound"):
                truth.stats[f"unscored:{root[0]}"] += 1
                truth.unscored.add((source, node.attr))

    def visit(node: Any, rel: str, frames: list[Any], source: str, tables: dict[Any, Any],
              in_value: bool = False, role: str = "other", parent: Any = None) -> None:
        if isinstance(node, ast.expr):
            judge(node, rel, frames, source, in_value, role)
        valued = {id(child) for child in _value_children(node, parent)}

        def down(child: Any, child_frames: list[Any], child_source: str, as_value: bool | None = None,
                 child_role: str | None = None) -> None:
            visit(
                child, rel, child_frames, child_source, tables,
                id(child) in valued if as_value is None else as_value,
                child_role or _role(node, child), node,
            )

        if isinstance(node, (*FUNCS, ast.Lambda)):
            is_lambda = isinstance(node, ast.Lambda)
            inner_source = source if is_lambda else f"{rel}:{node.lineno}"
            args = node.args
            defaults = [*args.defaults, *(d for d in args.kw_defaults if d is not None)]
            default_ids = {id(d) for d in defaults}
            decorators = {id(d) for d in getattr(node, "decorator_list", [])}
            for part in PSO._evaluated_outside(node):
                if id(part) in default_ids:
                    # Evaluated where the `def` is written; the edge is the function's own.
                    down(part, frames, inner_source, True)
                elif id(part) in decorators:
                    down(part, frames, source, False, "decorator")
                else:
                    down(part, frames, source, False)
            key = ("lambda", node.lineno) if is_lambda else (node.name, node.lineno)
            inner = [*frames, Frame("function", node, tables.get(key))]
            for statement in [node.body] if is_lambda else node.body:
                down(statement, inner, inner_source)
            return
        if isinstance(node, ast.ClassDef):
            for part in PSO._evaluated_outside(node):
                down(part, frames, source, None, "decorator" if part in node.decorator_list else None)
            inner = [*frames, Frame("class", node, tables.get((node.name, node.lineno)))]
            for statement in node.body:
                down(statement, inner, source)
            return
        if isinstance(node, COMPS):
            first = node.generators[0]
            down(first.iter, frames, source)  # the first iterable is evaluated outside
            targets = frozenset(n for g in node.generators for n in PSO._store_names(g.target))
            inner = [*frames, Frame("comp", node, None, targets)]
            for generator in node.generators:
                if generator is not first:
                    down(generator.iter, inner, source)
                for condition in generator.ifs:
                    down(condition, inner, source)
            for part in [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]:
                down(part, inner, source)
            return
        for child in ast.iter_child_nodes(node):
            down(child, frames, source)

    for rel in sorted(corpus.files):
        tree = model.tree(rel)
        if tree is None:
            continue
        tables: dict[Any, Any] = {}

        def index(table: Any) -> None:
            for child in table.get_children():
                tables.setdefault((child.get_name(), child.get_lineno()), child)
                index(child)

        index(model.tables[rel])
        visit(tree, rel, [Frame("module", tree, model.tables[rel])], f"{rel}:file", tables)
    truth.disagreements = sorted(set(model.disagreements))
    truth.parse_errors = model.parse_errors
    return truth


# --- graphite's side, and the control ---------------------------------------------


def engine_references(corpus: Any) -> dict[Pair, str]:
    """(passing definition, passed definition) -> passed name, from the BUILT graph."""
    from graphite.config import Config
    from graphite.extract.ast import extract_all
    from graphite.graph import build_graph, edge_relations
    from graphite.ingest import collect_files

    with tempfile.TemporaryDirectory() as cache:
        cfg = Config(workers=1, cache_dir=Path(cache), typescript_resolver="disabled")
        entries = [e for e in collect_files(corpus.root, cfg) if e.language == "python"]
        result = extract_all(entries, cfg)
    graph = build_graph(result.nodes, result.edges)

    def denote(node_id: str) -> str | None:
        data = graph.nodes[node_id]
        if data.get("kind") == "file":
            return f"{data.get('source_file')}:file"
        if data.get("kind") in ("function", "class"):
            return f"{data.get('source_file')}:{str(data.get('source_location', 'L0'))[1:]}"
        return None

    pairs: dict[Pair, str] = {}
    for source, target, data in graph.edges(data=True):
        if "references" not in edge_relations(data):
            continue
        if graph.nodes[source].get("source_file") not in corpus.files:
            continue
        # A reference that ends at no definition is kept as one, so it scores as false.
        pairs[(denote(source) or source, denote(target) or target)] = str(graph.nodes[target].get("name", ""))
    return pairs


def first_draft_references(corpus: Any) -> dict[Pair, str]:
    """The CONTROL: bind a value-position name to any function of that name in the file.

    The first draft of the design kept one name -> definition map per file,
    so a parameter or a local that shares a function's name bound to that
    function. It is wrong by construction and stands in for graphite's side.
    """
    model = ValueTruth(corpus)
    pairs: dict[Pair, str] = {}
    for rel in sorted(corpus.files):
        tree = model.tree(rel)
        if tree is None:
            continue
        named: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for local, kind, target in _import_bindings(node, rel, corpus.index):
                    if kind != "symbol":
                        continue
                    other = model.tree(target[0])
                    for found in ast.iter_child_nodes(other) if other is not None else ():
                        if isinstance(found, FUNCS) and found.name == target[1]:
                            named.setdefault(local, f"{target[0]}:{found.lineno}")
        kinds = _definition_kinds(tree)
        for node in ast.walk(tree):
            if isinstance(node, FUNCS) and kinds.get(node.lineno) == "function":
                named.setdefault(node.name, f"{rel}:{node.lineno}")

        def visit(node: Any, source: str, parent: Any) -> None:
            for child in _value_children(node, parent):
                if isinstance(child, ast.Name) and child.id in named:
                    pairs[(source, named[child.id])] = child.id
            if isinstance(node, FUNCS):
                for default in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
                    if isinstance(default, ast.Name) and default.id in named:
                        pairs[(f"{rel}:{node.lineno}", named[default.id])] = default.id
                source = f"{rel}:{node.lineno}"
            for child in ast.iter_child_nodes(node):
                visit(child, source, node)

        visit(tree, f"{rel}:file", None)
    return pairs


# --- scoring --------------------------------------------------------------------


def score(truth: Truth, pairs: dict[Pair, str]) -> dict[str, Any]:
    """Every pair, scored: none sampled."""
    expected = set(truth.expected)
    held = set(pairs)
    false, unscored, allowed, twins = [], [], [], []
    for pair in sorted(held - expected):
        if pair in truth.allowed:
            allowed.append(pair)
        elif pair in truth.twins:
            twins.append(pair)
        elif (pair[0], pairs[pair]) in truth.unscored:
            unscored.append(pair)
        else:
            false.append(pair)
    missed = sorted(expected - held)
    return {
        "pairs": len(held),
        "expected": len(expected),
        "tp": len(held & expected),
        "fp": len(false),
        "fn": len(missed),
        "fn_rate": round(len(missed) / len(expected), 4) if expected else 0.0,
        "held_through_a_reexport": len(allowed),
        "held_on_a_twin_definition": len(twins),
        "held_unscored": len(unscored),
        "examples": {
            "fp": [f"{source} -> {target} ({pairs[(source, target)]})" for source, target in false],
            "unscored": [f"{source} -> {target} ({pairs[(source, target)]})" for source, target in unscored],
            "reexport": [f"{source} -> {target} ({pairs[(source, target)]})" for source, target in allowed],
            "fn": [f"{source} -> {target} at {', '.join(truth.expected[(source, target)][:3])}"
                   for source, target in missed],
        },
    }


def measure(root: Path, only: str | None = None, binding: str = "engine",
            max_fn_rate: float | None = None) -> dict[str, Any]:
    corpus = load(root, only)
    truth = truth_references(corpus)
    control = binding == "first-draft"
    pairs = first_draft_references(corpus) if control else engine_references(corpus)
    report = score(truth, pairs)
    if control:
        passed = report["fp"] > 0
    else:
        passed = report["fp"] == 0 and (max_fn_rate is None or report["fn_rate"] <= max_fn_rate)
    report.update({
        "binding": binding,
        "files": len(corpus.files),
        "truth": dict(sorted(truth.stats.items())),
        "gate": {"passed": passed, "max_fn_rate": max_fn_rate, "control": control},
        "selfcheck": {
            "symtable_disagreements": len(truth.disagreements),
            "disagreement_examples": truth.disagreements[:15],
            "parse_errors": truth.parse_errors,
        },
    })
    return report


def _engine() -> dict[str, str]:
    import graphite
    import graphite.extract.ast as A

    digest = hashlib.sha256(Path(__file__).read_bytes())
    digest.update(Path(__file__).with_name("pyscopeoracle.py").read_bytes())
    return {
        "version": str(getattr(graphite, "__version__", "?")),
        "extractor": str(Path(A.__file__).resolve()),
        # Two reports differ for an ENGINE reason only when this hash matches too.
        "oracle_sha256": digest.hexdigest(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Grade graphite's Python value references.")
    sub = parser.add_subparsers(dest="mode", required=True)
    p = sub.add_parser("measure")
    p.add_argument("root", type=Path)
    p.add_argument("--only", default=None, help="rel-path prefix to score, e.g. django/")
    p.add_argument("--binding", choices=("engine", "first-draft"), default="engine")
    p.add_argument("--max-fn-rate", type=float, default=None)
    p.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)
    sys.setrecursionlimit(max(sys.getrecursionlimit(), 10000))
    report = measure(args.root, args.only, args.binding, args.max_fn_rate)
    report["engine"] = _engine()
    if args.out is not None:
        args.out.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "examples"}, indent=1, sort_keys=True))
    return 0 if report["gate"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
