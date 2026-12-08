"""Deterministic structural extraction via tree-sitter."""
from __future__ import annotations

import builtins
import hashlib
import importlib
import re
import sys
import unicodedata
import dataclasses
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Collection, Final, Iterable, Iterator, Sequence

from ..cache import Cache
from ..config import Config
from ..graph import normalize_id
from ..ingest import LANGUAGE_BY_EXT, FileEntry
from ..resolve import MAX_REEXPORT_HOPS, SourceIndex, python_reexports_of, should_keep_call_target
from .html_assets import asset_references, resolve_asset
from .pyscope import (
    PyScope,
    Resolution,
    ScopeTable,
    collect_scopes,
    resolve,
    resolving_scope,
    stated_receiver,
)


@dataclass
class ExtractionResult:
    nodes: list[dict[str, Any]] = field(default_factory=list)
    edges: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    errors: list[dict[str, Any]] = field(default_factory=list)


_LANGUAGE_BUILTIN_GLOBALS: frozenset[str] = frozenset({
    "String", "Number", "Boolean", "Object", "Array", "Symbol", "BigInt",
    "Date", "RegExp", "Error", "TypeError", "RangeError", "SyntaxError",
    "ReferenceError", "EvalError", "URIError",
    "Promise", "Map", "Set", "WeakMap", "WeakSet", "JSON", "Math",
    "Reflect", "Proxy", "Intl",
    "parseInt", "parseFloat", "isNaN", "isFinite",
    "encodeURIComponent", "decodeURIComponent", "encodeURI", "decodeURI",
    "URL", "URLSearchParams", "FormData", "Blob", "File",
    "Headers", "Request", "Response", "AbortController", "AbortSignal",
    "TextEncoder", "TextDecoder", "console",
    "str", "int", "float", "bool", "list", "dict", "set", "tuple", "bytes",
    "len", "range", "enumerate", "zip", "map", "filter", "sum", "min", "max",
    "print", "open", "isinstance", "type", "super", "sorted", "reversed",
    "any", "all", "abs", "round", "next", "iter", "hash", "id", "repr",
    "callable", "getattr", "setattr", "hasattr", "delattr", "vars", "dir",
    # Go builtins
    "append", "cap", "make", "copy", "delete", "panic", "recover", "close",
    "new", "println", "clear",
    # Rust prelude constructors/functions (macros like println! never reach
    # call extraction; these are the plain-call noise sources)
    "Some", "None", "Ok", "Err", "Box", "drop", "Default",
})


# Names that are never defined in-repo: test-framework injections, runtime
# globals, and language builtins missing from _LANGUAGE_BUILTIN_GLOBALS.
# These are TAGGED EXTERNAL_CALL and excluded from the health ratio by
# health.py -- NOT dropped -- so the excluded evidence stays visible and
# countable in graph.json. Nothing moves between this set and the drop-list
# above; see spec §4.3.
#
# Deliberately absent: generic words a repo plausibly defines itself
# (`context`, `run`, `setup`, `main`). A false external costs more than a
# missed one, because it would mask real code. Also absent: `process`,
# `console`, `window`, `document` -- already in resolve.py's _BUILTIN_OBJECTS,
# so their member calls are dropped before reaching this classifier.
_EXTERNAL_GLOBALS: frozenset[str] = frozenset({
    # test-framework injected globals (vitest / jest / mocha)
    "expect", "it", "describe", "test", "vi", "jest",
    "beforeEach", "afterEach", "beforeAll", "afterAll",
    "suite", "xit", "xdescribe", "fit", "fdescribe",
    # JS / Web runtime globals absent from the drop-list
    "setTimeout", "setInterval", "clearTimeout", "clearInterval",
    "fetch", "queueMicrotask", "structuredClone", "atob", "btoa",
    "crypto", "performance", "Buffer", "require",
    # Python builtins absent from the drop-list. This was a partial list of
    # Python's builtin exception hierarchy (found incomplete via operation
    # -firewall dogfooding, 2026-07-31: SystemExit and FileNotFoundError were
    # missing, so `raise FileNotFoundError(...)` classified LOCAL_CALL against
    # a synthesized unknown target instead of EXTERNAL_CALL like its sibling
    # ValueError) -- now the full builtin exception/warning hierarchy, not
    # just the names one dogfooding pass happened to exercise.
    "ValueError", "OSError", "AssertionError", "KeyError", "IndexError",
    "RuntimeError", "NotImplementedError", "StopIteration",
    "frozenset", "bytearray", "complex", "object", "Exception",
    "BaseException", "property", "staticmethod", "classmethod",
    "slice", "divmod", "format",
    "SystemExit", "GeneratorExit", "KeyboardInterrupt",
    "ArithmeticError", "FloatingPointError", "OverflowError", "ZeroDivisionError",
    "AttributeError", "BufferError", "EOFError",
    "ImportError", "ModuleNotFoundError", "LookupError", "MemoryError",
    "NameError", "UnboundLocalError", "RecursionError", "SystemError",
    "UnicodeError", "UnicodeDecodeError", "UnicodeEncodeError", "UnicodeTranslateError",
    "IndentationError", "TabError",
    "BlockingIOError", "ChildProcessError", "ConnectionError", "BrokenPipeError",
    "ConnectionAbortedError", "ConnectionRefusedError", "ConnectionResetError",
    "FileExistsError", "FileNotFoundError", "InterruptedError", "IsADirectoryError",
    "NotADirectoryError", "PermissionError", "ProcessLookupError", "TimeoutError",
    "Warning", "DeprecationWarning", "PendingDeprecationWarning", "RuntimeWarning",
    "UserWarning", "FutureWarning", "ImportWarning", "UnicodeWarning",
    "BytesWarning", "ResourceWarning",
    "BaseExceptionGroup", "ExceptionGroup",
})


def _call_confidence(
    called: str,
    external_names: Collection[str] = (),
    in_repo_names: Collection[str] = (),
    *,
    attributable: bool = True,
) -> str:
    """`LOCAL_CALL`, or `EXTERNAL_CALL` when the call provably leaves the repo.

    ``called`` may be dotted (``z.object``); the ROOT carries the binding, so
    that is what is tested. ``external_names`` holds local names bound by
    imports that did not resolve in-repo (Tasks 3 and 4). ``in_repo_names``
    holds local names bound by imports that DID resolve in-repo -- for
    TypeScript/JavaScript this is every binding form (default, namespace,
    named), not just the named imports resolution already tracks. An in-repo
    binding wins over both ``_EXTERNAL_GLOBALS`` and ``external_names``: the
    source index proved the name local, so a name collision with a global
    (``crypto`` the module vs. `crypto` the Web Crypto global) cannot make it
    external.

    This precedence check is threaded for TypeScript (#14 mechanism B). Python
    no longer comes here: `_python_name_confidence` reads the binder the scope
    walk found for the name, which is the same rule made per scope -- an in-repo
    binding is never external, an unresolved import is (#71).

    ``attributable`` is False when ``called`` is a bare method name recovered
    from a receiver the extractor could not name -- a regex or string literal,
    a call result, a subscript (``/re/.test(s)``, ``"{}".format(x)``,
    ``f().g()``). Such a name says nothing about where the call goes, so
    classifying it against the globals list produced a **false external**
    (#14 mechanism A): an edge excused from the health denominator despite
    never being shown to leave the repo. A false external inflates health,
    which is the more dangerous direction than a missed one. Unattributable
    calls are therefore never classified external.
    """
    if not attributable:
        return "LOCAL_CALL"
    root = called.split(".", 1)[0]
    if root in in_repo_names:
        return "LOCAL_CALL"
    if root in _EXTERNAL_GLOBALS or root in external_names:
        return "EXTERNAL_CALL"
    return "LOCAL_CALL"


# Languages whose extraction consults the SourceIndex, and whose cached result
# therefore depends on the repo's file set rather than on file content alone.
_RESOLVER_LANGUAGES: Final = frozenset({"python", "javascript", "typescript", "tsx", "jsx", "html"})

_MAX_ID_LEN = 120


#: Length, in hex characters, of the ambiguity discriminator appended by
#: `_make_id`. Hex is the only alphabet that survives BOTH normalisations that
#: caused #57: `_+ -> _` cannot collapse it (it holds no underscores) and
#: `casefold()` cannot flatten it (it holds no case). A marker built from
#: anything else would be eaten by the very code it exists to defeat.
_ID_DISCRIMINATOR_LEN: Final = 6

#: How many re-salted `_scoped_id`s `_python_file_ids` tries before it keeps a
#: colliding id. Real names never collide even once.
_MAX_ID_SALTS: Final = 64


def _identity_preserving_form(parts: Sequence[str]) -> str:
    """The id these parts would produce if the only loss were separator identity.

    Applies `[^\\w] -> _` one character at a time — deliberately NOT per run, so
    `a.b` and `a..b` stay distinct here even though the real pipeline collapses
    both. Everything else the sanitiser does is skipped.

    Comparing the real id against this answers the only question that matters:
    did the sanitiser throw away something that distinguished this input from a
    different one? If it did, the id is ambiguous and needs a discriminator.
    """
    return "_".join(
        re.sub(r"[^\w]", "_", unicodedata.normalize("NFKC", p), flags=re.UNICODE)
        for p in parts
    )


def _make_id(*parts: str) -> str:
    """Node id for a file or a symbol, ambiguous inputs discriminated (#57).

    The sanitiser has FIVE lossy operations — `strip("_.")` per part,
    `[^\\w]+ -> _`, `_+ -> _`, `casefold()` and truncation — and each of them
    merged real definitions. Measured on this repo before the fix: 5 same-file
    collisions and 6 definitions absent from the graph, including
    `routing/storage.py`'s `initialize` (L950) swallowing `_initialize` (L3965),
    so `self._initialize()` was recorded as a call to an unrelated method.

    Removing a normalisation does not fix this, which is worth knowing before
    trying: drop the strip and `path`/`_path` are STILL merged, because the
    `_+` collapse two lines down puts them back together; drop both and
    `path`/`Path` remain merged by the casefold. Only an appended discriminator
    works, and only one made of hex.

    A canonical input keeps its plain, readable id — the discriminator is for
    ambiguity, not decoration, and hashing everything would cost a far larger
    migration for no extra correctness.

    Known residual: two DIFFERENT part tuples can still produce one id when the
    only difference is a separator versus a literal underscore — `a/b.py` and
    `a_b.py` both reach `a_b_py`, and both are ambiguity-free by this test.
    Closing it here would mean discriminating every path containing an
    underscore, which is most of `tests/`. For FILE ids it is closed another
    way (#82): `_colliding_file_ids` marks the paths of a tree that actually
    collide and no others. For a definition's id within one file it remains.
    """
    kept = [p for p in parts if p]
    combined = unicodedata.normalize("NFKC", "_".join(p.strip("_.") for p in kept))
    cleaned = re.sub(r"[^\w]+", "_", combined, flags=re.UNICODE)
    cleaned = re.sub(r"_+", "_", cleaned)
    cleaned = cleaned.strip("_").casefold()
    if cleaned == _identity_preserving_form(kept) and len(cleaned) <= _MAX_ID_LEN:
        return cleaned
    # Hashed over the exact input with a separator no name can contain, so the
    # marker distinguishes ("a_b", "c") from ("a", "b_c") even though both
    # sanitise alike.
    marker = hashlib.blake2s(
        "\x00".join(kept).encode("utf-8"), digest_size=_ID_DISCRIMINATOR_LEN // 2
    ).hexdigest()
    return f"{cleaned[: _MAX_ID_LEN - len(marker) - 1].rstrip('_')}_{marker}"


def _scoped_id(file_id: str, qualname: str, salt: int = 0) -> str:
    """Node id for a Python definition that is NOT at module scope (#70).

    `qualname` is the enclosing definitions' names and its own, joined by `.`
    (`Worker.run`, `test_one.fake_build`). Unlike `_make_id`, the hex marker is
    ALWAYS appended, and it is hashed over a namespace tag no `_make_id` input
    contains. `_make_id`'s ambiguity test would be the wrong tool here: it
    treats `.` -> `_` as lossless, so -- measured -- `_make_id(f, "outer.inner")`
    and a module-level `_make_id(f, "outer_inner")` are one id, and
    `Worker.run` came out distinct only because of its capital letter.

    The marker cannot make the id UNREACHABLE: `_make_id` returns a canonical
    name unchanged, so a module-level `def worker_run_7c6b1a()` spells this
    id exactly, and `build_graph`'s `normalize_id` collapses any separator a
    name could not contain. Uniqueness is therefore enforced where a file's ids
    are assigned together (`_python_file_ids`), which re-salts a colliding id
    with `salt` (final review I2). `salt=0` is the id every real file gets.
    """
    tag = f"py-scope\x00{file_id}\x00{qualname}" + (f"\x00{salt}" if salt else "")
    marker = hashlib.blake2s(
        tag.encode("utf-8"),
        digest_size=_ID_DISCRIMINATOR_LEN // 2,
    ).hexdigest()
    readable = unicodedata.normalize("NFKC", f"{file_id}_{qualname}")
    readable = re.sub(r"[^\w]+", "_", readable, flags=re.UNICODE)
    readable = re.sub(r"_+", "_", readable).strip("_").casefold()
    return f"{readable[: _MAX_ID_LEN - len(marker) - 1].rstrip('_')}_{marker}"


def _file_node_id(rel_path: str, source_index: SourceIndex | None = None) -> str:
    """The id of a file's node: its plain id, or the one the tree gave it (#82).

    A path whose plain id another path of the tree also has is given a marker
    by `_colliding_file_ids`, which `extract_all` records on the source index.
    Everything else keeps its plain id.
    """
    if source_index is not None and source_index.file_ids:
        marked = source_index.file_ids.get(rel_path)
        if marked is not None:
            return marked
    return _plain_file_node_id(rel_path)


def _colliding_file_ids(rel_paths: Iterable[str]) -> dict[str, str]:
    """rel path -> file node id, for each path whose plain id another path has.

    `a/b.py`, `a_b.py` and `a/b_py` all slug to `a_b_py`, a loss `_make_id`
    cannot see from one path. Every member of such a group is marked, with a
    hash of its own exact path, so no id depends on which of them is listed
    first or on whether the others are still there. A path that collides with
    nothing is not in the result: ids of files without a twin do not move.
    """
    groups: dict[str, list[str]] = {}
    for rel_path in rel_paths:
        groups.setdefault(_plain_file_node_id(rel_path), []).append(rel_path)
    taken = set(groups)
    marked: dict[str, str] = {}
    for plain, members in sorted(groups.items()):
        if len(members) < 2:
            continue
        for rel_path in sorted(members):
            salt = 0
            while True:
                tag = f"file-path\x00{rel_path}" + (f"\x00{salt}" if salt else "")
                marker = hashlib.blake2s(tag.encode("utf-8"), digest_size=_ID_DISCRIMINATOR_LEN // 2).hexdigest()
                candidate = f"{plain[: _MAX_ID_LEN - len(marker) - 1].rstrip('_')}_{marker}"
                if candidate not in taken:
                    break
                salt += 1
            taken.add(candidate)
            marked[rel_path] = candidate
    return marked


def _plain_file_node_id(rel_path: str) -> str:
    """Stable node id for a file: a slug of the FULL repo-relative path AND name.

    Two claims this docstring used to make were false, and both were disproved
    on graphite's own source rather than in theory.

    It said full-path ids "keep every file distinct". They did not. `ARAMID.md`
    and `aramid.toml` both reached `aramid` (case), and `src/graphite/init.py`
    and `src/graphite/__init__.py` both reached `src_graphite_init` (underscore
    strip plus collapse) — so a 791-line module had NO file node of its own and
    its 21 symbols hung off a 41-line `__init__.py`. `_make_id`'s discriminator
    is what fixes that half.

    It also built the id from `path.stem`, silently DISCARDING the extension, so
    `index.ts` and `index.js`, or `Button.tsx` and its `Button.css`, were one
    node (#58). That is not a sanitisation loss and no discriminator could fix
    it — the two inputs were already identical by the time `_make_id` saw them.
    The extension is part of a file's identity and is now kept.

    The original reason for full-path ids stands: parent-dir + stem merged any
    two files sharing that tail, so a monorepo with `apps/worker/src/db/queries.ts`
    and `apps/workers/booking/src/db/queries.ts` got ONE `db_queries` node.
    """
    path = Path(rel_path)
    # `path.parts` already ends in the full filename; the old scheme replaced
    # that last element with `path.stem` and lost the suffix with it.
    parts = list(path.parts)
    return _make_id(".".join(p for p in parts if p not in (".", "")))


def _node(
    id_: str,
    kind: str,
    name: str,
    rel_path: str,
    line: int | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    n: dict[str, Any] = {
        "id": id_,
        "kind": kind,
        "name": name,
        "source_file": rel_path,
    }
    if line is not None:
        n["source_location"] = f"L{line}"
    if extra:
        n.update(extra)
    return n


def _edge(
    source: str,
    target: str,
    relation: str,
    rel_path: str,
    line: int | None = None,
    context: str | None = None,
    confidence: str = "EXTRACTED",
) -> dict[str, Any]:
    e: dict[str, Any] = {
        "source": source,
        "target": target,
        "relation": relation,
        "source_file": rel_path,
        "confidence": confidence,
        "weight": 1.0,
    }
    if line is not None:
        e["source_location"] = f"L{line}"
    if context:
        e["context"] = context
    return e


class _TreeSitterLoader:
    """Lazy parser cache per language."""

    def __init__(self) -> None:
        self._parsers: dict[str, Any] = {}

    def parser(self, language: str) -> Any | None:
        if language in self._parsers:
            return self._parsers[language]
        mapping = {
            "javascript": ("tree_sitter_javascript", "language"),
            "typescript": ("tree_sitter_typescript", "language_typescript"),
            "tsx": ("tree_sitter_typescript", "language_tsx"),
            "jsx": ("tree_sitter_javascript", "language"),
            "python": ("tree_sitter_python", "language"),
            "go": ("tree_sitter_go", "language"),
            "rust": ("tree_sitter_rust", "language"),
        }
        item = mapping.get(language)
        if not item:
            return None
        pkg, attr = item
        try:
            mod = importlib.import_module(pkg)
            lang_fn = getattr(mod, attr)
            lang_mod = importlib.import_module("tree_sitter")
            parser = lang_mod.Parser(lang_mod.Language(lang_fn()))
            self._parsers[language] = parser
            return parser
        except Exception as e:
            if sys.stderr:
                print(f"[graphite] parser load failed for {language}: {e}", file=sys.stderr)
            return None


_LOADER = _TreeSitterLoader()


class _Scope:
    """A call-attribution scope (the nearest enclosing function/method/arrow).

    ``pending`` holds a node dict that is emitted lazily the first time the scope
    is used as the source of an edge. Named functions are materialized eagerly
    (``pending is None``); anonymous arrows/functions are only materialized if
    they actually emit a call, so trivial callbacks never bloat the graph.
    """

    __slots__ = ("id", "pending")

    def __init__(self, node_id: str, pending: dict[str, Any] | None = None) -> None:
        self.id = node_id
        self.pending = pending


def _extract_ts_js(file_id: str, rel_path: str, source: bytes, tree: Any, source_index: SourceIndex | None = None) -> ExtractionResult:
    result = ExtractionResult()
    root = tree.root_node

    def _line(node: Any) -> int:
        return node.start_point[0] + 1

    def _name(node: Any) -> str | None:
        # identifiers, property_identifier, type_identifier, etc.
        for child in node.children:
            if child.type.endswith("identifier"):
                text = child.text.decode("utf-8", errors="ignore") if child.text else None
                return _short_name(text)
        return None

    # Add file node.
    result.nodes.append(_node(file_id, "file", Path(rel_path).name, rel_path))

    # Pre-pass: map locally-bound imported names to the definition node id in
    # the file that defines them, so cross-file calls resolve to the real target
    # instead of a same-file phantom.
    bindings = _collect_ts_import_symbols(root, rel_path, source_index)

    def _materialize(scope: _Scope) -> None:
        if scope.pending is not None:
            result.nodes.append(scope.pending)
            scope.pending = None

    file_scope = _Scope(file_id)  # file node already emitted above

    def _anon_scope(node: Any) -> _Scope:
        syn = _safe_label(_synthetic_fn_name(node, source))
        line = _line(node)
        col = node.start_point[1] + 1
        mid = _make_id(file_id, syn, f"l{line}", f"c{col}")
        pending = _node(mid, "function", syn, rel_path, line, extra={"anonymous": True})
        return _Scope(mid, pending=pending)

    # Destructured hook results: `const [v, setV] = useState(...)` binds a
    # callable that no declaration names, so calls to it could never resolve
    # (#20). Collected during the walk, materialized after it -- see the
    # post-pass below for why the decision has to be deferred.
    hook_bindings: dict[str, tuple[str | None, int]] = {}

    def _record_hook_destructuring(node: Any, parent_id: str | None) -> None:
        name = node.child_by_field_name("name")
        value = node.child_by_field_name("value")
        if name is None or value is None:
            return
        if name.type not in ("array_pattern", "object_pattern"):
            return
        if not _is_hook_call(value):
            return
        for ident, text in _pattern_identifiers(name):
            if text and text not in hook_bindings:
                hook_bindings[text] = (parent_id, _line(ident))

    # Walk for declarations and calls. ``parent_id`` is the nearest named
    # container (for ``contains`` edges); ``scope`` is the nearest function-like
    # scope (for ``calls`` attribution).
    def walk(node: Any, parent_id: str | None, scope: _Scope) -> None:
        t = node.type
        if t in ("function_declaration", "generator_function_declaration", "function", "generator_function", "method_definition"):
            # An anonymous function expression assigned to a name is callable by
            # that name, so it takes the named path too (#16).
            name = _name(node) or _declarator_binding_name(node)
            if name:
                mid = _make_id(file_id, name)
                # Tag class methods so the global method-dispatch post-pass can
                # resolve `recv.method()` member calls to this definition (_merge).
                extra = {"is_method": True} if t == "method_definition" else None
                result.nodes.append(_node(mid, "function", name, rel_path, _line(node), extra=extra))
                if parent_id:
                    result.edges.append(_edge(parent_id, mid, "contains", rel_path, _line(node)))
                walk_children(node, mid, _Scope(mid))
            else:
                walk_children(node, parent_id, _anon_scope(node))
        elif t in ("arrow_function", "function_expression", "generator_function_expression"):
            # Arrows carry no name of their own; _name would misread a bare
            # single parameter as the name, so they are anonymous by default.
            # A variable-declarator binding is the one exception: it makes the
            # function callable by name, so it must get the same id shape a
            # `function f()` declaration produces or nothing can bind to it.
            bound = _declarator_binding_name(node)
            # A class field holding an arrow is callable too, but only through
            # `this.handle()` / `obj.handle()`, so it needs the `is_method` tag
            # the dispatch post-pass indexes on -- a bare name is not enough (#19).
            field = _class_field_binding_name(node) if not bound else None
            name = bound or field
            if name:
                mid = _make_id(file_id, name)
                extra = {"is_method": True} if field else None
                result.nodes.append(_node(mid, "function", name, rel_path, _line(node), extra=extra))
                if parent_id:
                    result.edges.append(_edge(parent_id, mid, "contains", rel_path, _line(node)))
                walk_children(node, mid, _Scope(mid))
            elif t == "arrow_function":
                walk_children(node, parent_id, _anon_scope(node))
            else:
                # Unbound function expressions keep their previous handling:
                # calls inside them stay attributed to the enclosing scope.
                walk_children(node, parent_id, scope)
        elif t == "class_declaration":
            name = _name(node)
            if name:
                cid = _make_id(file_id, name)
                result.nodes.append(_node(cid, "class", name, rel_path, _line(node)))
                if parent_id:
                    result.edges.append(_edge(parent_id, cid, "contains", rel_path, _line(node)))
                walk_children(node, cid, scope)
            else:
                walk_children(node, parent_id, scope)
        elif t == "import_statement":
            # import ... from 'module' or import 'module'
            source_lit = None
            for child in node.children:
                if child.type == "string":
                    source_lit = child.text.decode("utf-8", errors="ignore").strip("'\"")
                elif child.type == "import_clause":
                    pass
            if source_lit:
                resolved = _resolve_import(rel_path, source_lit, source_index)
                if resolved:
                    result.edges.append(
                        _edge(
                            file_id,
                            _file_node_id(resolved.rel_path, source_index),
                            "imports",
                            rel_path,
                            _line(node),
                            confidence=resolved.confidence,
                        )
                    )
                else:
                    result.edges.append(_edge(file_id, _make_id(source_lit), "imports", rel_path, _line(node), confidence="EXTERNAL_IMPORT"))
            walk_children(node, parent_id, scope)
        elif t in ("call_expression", "new_expression"):
            # A `require('<literal>')` is a module load wearing a call's syntax.
            # Emitted here, beside the call handling, because that is where the
            # node actually appears -- the `import_statement` arm above can
            # never see it. Detection is shared with the binding collector via
            # `_require_source_literal` so the two cannot diverge.
            require_lit = _require_source_literal(node) if t == "call_expression" else None
            if require_lit:
                required = _resolve_import(rel_path, require_lit, source_index)
                if required:
                    result.edges.append(
                        _edge(
                            file_id,
                            _file_node_id(required.rel_path, source_index),
                            "imports",
                            rel_path,
                            _line(node),
                            confidence=required.confidence,
                        )
                    )
                else:
                    result.edges.append(
                        _edge(
                            file_id,
                            _make_id(require_lit),
                            "imports",
                            rel_path,
                            _line(node),
                            confidence="EXTERNAL_IMPORT",
                        )
                    )
            func = node.child_by_field_name("function")
            if func is None and t == "new_expression":
                # tree-sitter names this field `constructor` on a new_expression,
                # not `function`, so the lookup above always returned None and
                # this whole arm was dead code for construction (#15).
                func = node.child_by_field_name("constructor")
            if func:
                called = _call_target_name(func, source)
                if called and called not in _LANGUAGE_BUILTIN_GLOBALS and should_keep_call_target(called):
                    target_id = _resolve_call(
                        file_id, called, bindings.resolved, bindings.namespaces
                    )
                    _materialize(scope)
                    # A member call whose receiver could not be named leaves
                    # `called` as a bare method name, which says nothing about
                    # where the call goes -- do not classify it (#14).
                    attributable = True
                    namespace_resolved = False
                    if func.type == "member_expression":
                        obj = func.child_by_field_name("object")
                        obj_name = _simple_object_name(obj) if obj is not None else None
                        attributable = bool(obj_name)
                        namespace_resolved = bool(
                            obj_name and obj_name in bindings.namespaces
                        )
                    edge = _edge(
                        scope.id, target_id, "calls", rel_path, _line(node),
                        confidence=_call_confidence(
                            called, bindings.external, bindings.in_repo, attributable=attributable
                        ),
                    )
                    # Method dispatch: for `recv.method(...)` the callee is a
                    # member_expression and target_id above is only a file-scoped
                    # phantom. Stash the bare method name so the global post-pass
                    # can re-point this edge to the real class method definition
                    # (see _resolve_method_dispatch). `new x.Foo()` is construction,
                    # not dispatch, so restrict to call_expression.
                    # Skipped when the receiver was a whole-module binding: the
                    # post-pass exists for edges whose target is "only a
                    # file-scoped phantom", and re-points on method NAME alone.
                    # A namespace-resolved edge already points at the real
                    # definition, so leaving `_member` set would let any
                    # same-named class method elsewhere steal it back.
                    if (
                        t == "call_expression"
                        and func.type == "member_expression"
                        and not namespace_resolved
                    ):
                        prop = func.child_by_field_name("property")
                        method = prop.text.decode("utf-8", errors="ignore") if prop is not None and prop.text else None
                        if method:
                            edge["_member"] = method
                    result.edges.append(edge)
            walk_children(node, parent_id, scope)
        elif t == "variable_declarator":
            _record_hook_destructuring(node, parent_id)
            walk_children(node, parent_id, scope)
        else:
            walk_children(node, parent_id, scope)

    def walk_children(node: Any, parent_id: str | None, scope: _Scope) -> None:
        for child in node.children:
            walk(child, parent_id, scope)

    walk(root, file_id, file_scope)
    # Materialize a destructured hook binding ONLY if this file actually calls
    # it. Deferring the decision is what keeps the node provably callable: the
    # non-callable half of `[value, setValue]` never gets a `function` node, and
    # destructured locals that nobody invokes do not inflate the node count.
    # A name that resolved to an import is skipped too -- `_resolve_call` would
    # have pointed the call at the exporting file, so `mid` is absent from
    # `called` and the real cross-file target keeps the edge (#20).
    if hook_bindings:
        existing = {n["id"] for n in result.nodes}
        called = {e["target"] for e in result.edges if e["relation"] == "calls"}
        for bound_name, (parent_id, line) in hook_bindings.items():
            mid = _make_id(file_id, bound_name)
            if mid in existing or mid not in called:
                continue
            result.nodes.append(_node(mid, "function", bound_name, rel_path, line))
            if parent_id:
                result.edges.append(_edge(parent_id, mid, "contains", rel_path, line))
            existing.add(mid)
    if source_index is not None:
        for edge in source_index.supplemental_ts_edges(rel_path):
            result.edges.append(
                _edge(
                    file_id,
                    _file_node_id(edge.target, source_index),
                    edge.relation,
                    rel_path,
                    edge.line,
                    context=edge.specifier,
                    confidence=edge.confidence,
                )
            )
    return result


@dataclass(frozen=True)
class _ImportBindings:
    """What a file's import statements bind.

    ``resolved`` maps a local name to the definition node id in the in-repo
    file that exports it (used for call resolution). ``external`` holds local
    names bound by imports that did NOT resolve in-repo, in every binding form
    -- those calls leave the repo and are tagged EXTERNAL_CALL. ``in_repo``
    holds local names bound by imports that DID resolve in-repo, in every
    binding form -- an in-repo binding must win over an `_EXTERNAL_GLOBALS`
    name collision (`crypto` the local module vs. `crypto` the Web Crypto
    global), mirroring the precedence Python's import maps already give
    resolved names for free (they simply never enter `external_names`).
    """
    resolved: dict[str, str]
    external: frozenset[str]
    in_repo: frozenset[str] = frozenset()
    #: Local name -> the FILE node id it stands for, for a whole-module binding:
    #: `import * as ns from './x'` and `const m = require('./x')`. A call
    #: `ns.f()` resolves to `<that file>_f`, which is exactly what Python's
    #: alias bindings have always done for `import x` + `x.attr()`. Separate from
    #: `resolved` because that maps a name to a DEFINITION, and these names
    #: stand for a whole file rather than any one export.
    namespaces: dict[str, str] = field(default_factory=dict)


def _collect_ts_import_symbols(root: Any, rel_path: str, source_index: SourceIndex | None) -> _ImportBindings:
    """What this file's imports bind: resolved definitions and external names.

    Only *named* imports are mapped for resolution: ``import { foo }`` /
    ``import { foo as bar }``. The value is ``<defining-file-id>_<original-export-name>``
    so a call to the local name links to the real definition node in the file
    that exports it. Default and namespace imports are skipped for resolution
    (they can't be tied to a single named definition), so those calls fall
    back to same-file resolution. Every binding form (default, namespace,
    named) is collected for externality when its import does not resolve
    in-repo, and for `in_repo` (classification precedence, not resolution)
    when it does.
    """
    symbols: dict[str, str] = {}
    external: set[str] = set()
    in_repo: set[str] = set()
    namespaces: dict[str, str] = {}
    #: Local names bound by a `require()` declarator, so the shadowing guard
    #: below applies to exactly what CommonJS support introduced.
    cjs_locals: set[str] = set()
    if source_index is None:
        return _ImportBindings(symbols, frozenset(), frozenset(), {})

    def _handle_import_statement(node: Any) -> None:
        source_lit = None
        clause = None
        for child in node.children:
            if child.type == "string":
                source_lit = child.text.decode("utf-8", errors="ignore").strip("'\"")
            elif child.type == "import_clause":
                clause = child
        if not source_lit or clause is None:
            return
        resolved = _resolve_import(rel_path, source_lit, source_index)
        if resolved is None:
            # Unresolved module: every name it binds leaves the repo.
            external.update(_iter_bound_local_names(clause))
            return
        # Resolved module: every name it binds is proven in-repo, regardless
        # of binding form -- must win over an _EXTERNAL_GLOBALS collision.
        in_repo.update(_iter_bound_local_names(clause))
        target_file_id = _file_node_id(resolved.rel_path, source_index)
        for local, original in _iter_named_imports(clause):
            symbols[local] = _make_id(target_file_id, original)
        for child in clause.children:
            if child.type != "namespace_import":  # import * as ns from './x'
                continue
            for sub in child.children:
                if sub.type.endswith("identifier") and sub.text:
                    namespaces[sub.text.decode("utf-8", errors="ignore")] = target_file_id

    def _handle_require_declarator(node: Any) -> None:
        """`const m = require('./x')` and `const { f } = require('./x')`.

        A require is a call expression, so none of this is reachable from the
        `import_statement` walk above -- which is why CommonJS bound nothing at
        all before #49.
        """
        value = node.child_by_field_name("value")
        name_node = node.child_by_field_name("name")
        if value is None or name_node is None:
            return
        source_lit = _require_source_literal(value)
        if not source_lit:
            return
        if name_node.type.endswith("identifier"):
            if not name_node.text:
                return
            local = name_node.text.decode("utf-8", errors="ignore")
            bound, pairs = [local], []
        elif name_node.type == "object_pattern":
            pairs = list(_iter_object_pattern_names(name_node))
            bound = [local for local, _original in pairs]
        else:
            return
        if not bound:
            return
        cjs_locals.update(bound)
        resolved = _resolve_import(rel_path, source_lit, source_index)
        if resolved is None:
            external.update(bound)
            return
        in_repo.update(bound)
        target_file_id = _file_node_id(resolved.rel_path, source_index)
        if pairs:
            for local, original in pairs:
                symbols[local] = _make_id(target_file_id, original)
        else:
            namespaces[bound[0]] = target_file_id

    def visit(node: Any) -> None:
        # Recursive, unlike the old top-level-only scan: a `require` inside a
        # function body binds a name the same way one at module scope does.
        if node.type == "import_statement":
            _handle_import_statement(node)
        elif node.type == "variable_declarator":
            _handle_require_declarator(node)
        for child in node.children:
            visit(child)

    visit(root)
    # Applied only to what CommonJS introduced. ESM binding forms are
    # statement-level and were never re-derived from a declarator, so filtering
    # them here would change long-standing behaviour for a hazard this change
    # did not create.
    rebound = _rebound_local_names(root) & cjs_locals
    for name in rebound:
        namespaces.pop(name, None)
        symbols.pop(name, None)
    return _ImportBindings(symbols, frozenset(external), frozenset(in_repo), namespaces)


def _iter_named_imports(clause: Any):
    """Yield (local_name, original_export_name) for each named import in a clause."""
    for child in clause.children:
        if child.type != "named_imports":
            continue
        for spec in child.children:
            if spec.type != "import_specifier":
                continue
            name_node = spec.child_by_field_name("name")
            if name_node is None or not name_node.text:
                continue
            original = name_node.text.decode("utf-8", errors="ignore")
            alias_node = spec.child_by_field_name("alias")
            local = (
                alias_node.text.decode("utf-8", errors="ignore")
                if alias_node is not None and alias_node.text
                else original
            )
            yield local, original


def _iter_bound_local_names(clause: Any):
    """Yield every local name a TS import clause binds.

    `_iter_named_imports` is deliberately narrower: resolution needs the
    original export name, so it handles only `named_imports`. Externality needs
    only the local name, so all three binding forms count here -- otherwise
    `import axios from 'axios'` and `import * as lib from 'lib'` stay invisible.
    """
    for child in clause.children:
        if child.type == "identifier":          # import axios from 'axios'
            if child.text:
                yield child.text.decode("utf-8", errors="ignore")
        elif child.type == "namespace_import":  # import * as lib from 'lib'
            for sub in child.children:
                if sub.type == "identifier" and sub.text:
                    yield sub.text.decode("utf-8", errors="ignore")
        elif child.type == "named_imports":     # import { a, b as c } from 'lib'
            for spec in child.children:
                if spec.type != "import_specifier":
                    continue
                alias_node = spec.child_by_field_name("alias")
                name_node = spec.child_by_field_name("name")
                chosen = alias_node if alias_node is not None else name_node
                if chosen is not None and chosen.text:
                    yield chosen.text.decode("utf-8", errors="ignore")


def _require_source_literal(node: Any) -> str | None:
    """The module string of `require('<literal>')`, else None.

    ONE definition, called from both the binding collector and the walk that
    emits the import edge. Two independent detections of the same syntax drift
    the moment one of them learns about `require.resolve` or a template literal
    and the other does not.

    Literal-only on purpose: `require(someExpr)` is a genuine dynamic import
    with no statically knowable target, and stays unmodelled -- and declared.
    """
    if node.type != "call_expression":
        return None
    func = node.child_by_field_name("function")
    if func is None or not func.type.endswith("identifier") or not func.text:
        return None
    if func.text.decode("utf-8", errors="ignore") != "require":
        return None
    arguments = node.child_by_field_name("arguments")
    if arguments is None:
        return None
    literals = [child for child in arguments.children if child.type == "string"]
    # Exactly one string argument. `require(a, b)` is not a module load, and a
    # template literal parses as `template_string`, so it never lands here.
    if len(literals) != 1 or not literals[0].text:
        return None
    return literals[0].text.decode("utf-8", errors="ignore").strip("'\"") or None


def _rebound_local_names(root: Any) -> frozenset[str]:
    """Names this file binds more than once, anywhere, at any depth.

    The CommonJS binding maps are FILE-level while calls are walked per scope,
    so an inner `const m = ...`, a parameter named `m`, or a second destructure
    of the same name is indistinguishable from the module binding at resolution
    time -- and would make `m.real()` claim the module's definition, putting a
    caller in `callers real` that does not exist.

    Deliberately blunt: count every binding occurrence and distrust any name
    that appears twice, rather than modelling JavaScript scope. That FAILS
    CLOSED, giving up an edge instead of inventing one, which is the right
    direction for a graph whose empty answers are graded honestly. Real
    scope tracking would bind more, and is a larger change than #49.
    """
    counts: dict[str, int] = {}

    def _count(name_node: Any) -> None:
        if name_node is None:
            return
        if name_node.type.endswith("identifier"):
            if name_node.text:
                name = name_node.text.decode("utf-8", errors="ignore")
                counts[name] = counts.get(name, 0) + 1
        elif name_node.type in ("object_pattern", "array_pattern"):
            for _node, name in _pattern_identifiers(name_node):
                counts[name] = counts.get(name, 0) + 1

    def visit(node: Any) -> None:
        if node.type == "variable_declarator":
            _count(node.child_by_field_name("name"))
        elif node.type in ("formal_parameters", "arrow_function"):
            for child in node.children:
                if child.type in ("required_parameter", "optional_parameter"):
                    _count(child.child_by_field_name("pattern"))
                elif child.type.endswith("identifier") or child.type in (
                    "object_pattern",
                    "array_pattern",
                ):
                    _count(child)
        for child in node.children:
            visit(child)

    visit(root)
    return frozenset(name for name, count in counts.items() if count > 1)


def _iter_object_pattern_names(pattern: Any):
    """Yield (local_name, original_export_name) for `const { a, b: c } = ...`."""
    for child in pattern.children:
        if child.type == "shorthand_property_identifier_pattern":
            if child.text:
                name = child.text.decode("utf-8", errors="ignore")
                yield name, name
        elif child.type == "pair_pattern":
            key = child.child_by_field_name("key")
            value = child.child_by_field_name("value")
            if key is None or value is None or not key.text or not value.text:
                continue
            if not value.type.endswith("identifier"):
                # Nested destructuring binds no single callable name.
                continue
            yield (
                value.text.decode("utf-8", errors="ignore"),
                key.text.decode("utf-8", errors="ignore"),
            )


def _declarator_binding_name(node: Any) -> str | None:
    """The plain identifier a function-valued variable declarator binds to.

    ``const f = () => ...`` and ``const f = function () {}`` make ``f`` callable
    by that name, so the definition must carry the same id shape a
    ``function f()`` declaration produces -- otherwise no call to ``f()`` can
    ever bind, even inside the defining file (#16).

    Returns None for anything that binds no such callable name: destructuring
    patterns, object-literal property values, class fields, and callbacks.
    """
    parent = node.parent
    if parent is None or parent.type != "variable_declarator":
        return None
    value = parent.child_by_field_name("value")
    # Compare by node id, not identity: the tree-sitter binding returns a fresh
    # Node object per call, so `value is node` is always False.
    if value is None or value.id != node.id:
        return None
    name = parent.child_by_field_name("name")
    if name is None or name.type != "identifier" or not name.text:
        return None
    return name.text.decode("utf-8", errors="ignore") or None


def _class_field_binding_name(node: Any) -> str | None:
    """The field name a function-valued class field binds to.

    ``handle = () => 1`` inside a class parses as ``public_field_definition``
    (``field_definition`` in plain JS), not ``method_definition``, so it never
    reached the named path and produced no call target at all (#19). This is the
    case #16 explicitly scoped out.

    Such a field is invoked as ``this.handle()`` / ``obj.handle()`` -- through
    method dispatch rather than by bare name -- so the caller must also tag the
    resulting node ``is_method``, or the dispatch post-pass will not index it and
    the call edge stays dropped.

    Returns None for anything that binds no such callable name: object-literal
    property values and callbacks keep the deliberate anonymity of #16.
    """
    parent = node.parent
    if parent is None or parent.type not in ("public_field_definition", "field_definition"):
        return None
    value = parent.child_by_field_name("value")
    # Compare by node id, not identity: the tree-sitter binding returns a fresh
    # Node object per call, so `value is node` is always False.
    if value is None or value.id != node.id:
        return None
    name = parent.child_by_field_name("name")
    if name is None or name.type not in ("property_identifier", "identifier") or not name.text:
        return None
    return name.text.decode("utf-8", errors="ignore") or None


# React enforces that hooks are named `use<Capital>` -- it is a real language
# convention (eslint-plugin-react-hooks keys on exactly this), not a guess.
# Restricting destructure-binding to hook calls is deliberate: `const { readFile }
# = require('fs')` destructures an EXTERNAL callable, and registering that as an
# in-repo definition would be a bound-to-wrong-target error, which #7 established
# is invisible to health. A missed binding is honestly counted; a false one is not.
_HOOK_CALL_NAME = re.compile(r"^use[A-Z]\w*$")


def _is_hook_call(value: Any) -> bool:
    """True for `useThing(...)` / `React.useThing(...)`, including `useThing<T>(...)`.

    The TS generic spelling matters: `useState<string>('')` is the dominant form
    in typed React code, and keying on the plain `useState(` shape would miss
    every TypeScript repo (#20).
    """
    if value is None or value.type != "call_expression":
        return False
    func = value.child_by_field_name("function")
    if func is None or not func.text:
        return False
    name = func.text.decode("utf-8", errors="ignore").strip().rsplit(".", 1)[-1]
    return bool(_HOOK_CALL_NAME.match(name))


def _pattern_identifiers(pattern: Any) -> list[tuple[Any, str]]:
    """Binding identifiers introduced by a destructuring pattern.

    Covers `[a, b]`, `{ a }`, `{ a: b }`, defaults (`[a = 1]`) and nesting. Only
    the *binding* side is collected -- an object pattern's key is a
    `property_identifier`, so `{ a: b }` yields `b` and never `a`.
    """
    out: list[tuple[Any, str]] = []

    def visit(node: Any) -> None:
        for child in node.children:
            ct = child.type
            if ct in ("identifier", "shorthand_property_identifier_pattern"):
                if child.text:
                    out.append((child, child.text.decode("utf-8", errors="ignore")))
            elif ct == "pair_pattern":
                value = child.child_by_field_name("value")
                if value is None:
                    continue
                if value.type == "identifier" and value.text:
                    out.append((value, value.text.decode("utf-8", errors="ignore")))
                elif value.type in ("array_pattern", "object_pattern"):
                    visit(value)
            elif ct == "assignment_pattern":
                # `[a = fallback()]` -- take the binding, never the default expr.
                left = child.child_by_field_name("left")
                if left is not None and left.type == "identifier" and left.text:
                    out.append((left, left.text.decode("utf-8", errors="ignore")))
            elif ct in ("array_pattern", "object_pattern", "rest_pattern"):
                visit(child)

    visit(pattern)
    return out


def _synthetic_fn_name(node: Any, source: bytes) -> str | None:
    """Derive a stable, human-ish name for an anonymous function from its context.

    Handles the common shapes: object property value (``run: () => ...``),
    variable binding (``const f = () => ...``), assignment, class field, and
    callback arguments (``app.post('/x', () => ...)`` -> ``app.post /x``).
    Returns None when no context is available (caller falls back to ``anon``).
    """
    parent = node.parent
    if parent is None:
        return None
    pt = parent.type
    if pt == "pair":
        key = parent.child_by_field_name("key")
        if key is not None and key.text:
            return _short_name(key.text.decode("utf-8", errors="ignore"))
    elif pt == "variable_declarator":
        nm = parent.child_by_field_name("name")
        if nm is not None and nm.text:
            return _short_name(nm.text.decode("utf-8", errors="ignore"))
    elif pt == "assignment_expression":
        left = parent.child_by_field_name("left")
        if left is not None:
            nm = _simple_object_name(left)
            if nm:
                return _short_name(nm)
            if left.text:
                return _short_name(left.text.decode("utf-8", errors="ignore"))
    elif pt in ("public_field_definition", "field_definition", "property_signature"):
        nm = parent.child_by_field_name("name")
        if nm is not None and nm.text:
            return _short_name(nm.text.decode("utf-8", errors="ignore"))
    elif pt == "arguments":
        gp = parent.parent
        if gp is not None and gp.type in ("call_expression", "new_expression"):
            callee = gp.child_by_field_name("function")
            callee_name = _call_target_name(callee, source) if callee is not None else None
            str_arg = None
            for arg in parent.children:
                if arg.type == "string":
                    str_arg = arg.text.decode("utf-8", errors="ignore").strip("'\"`")
                    break
            if callee_name and str_arg:
                return _short_name(f"{callee_name} {str_arg}")
            if callee_name:
                return _short_name(callee_name)
    return None


_MAX_NAME_LEN = 80


def _short_name(text: str | None) -> str | None:
    if not text:
        return None
    text = text.strip()
    if len(text) > _MAX_NAME_LEN:
        # For chained/long names keep the final segment.
        return text.split(".")[-1][: _MAX_NAME_LEN]
    return text


def _safe_label(text: str | None) -> str:
    """Normalize a synthetic label into a compact, console-safe display name.

    Synthetic names are derived from arbitrary source strings (route paths, test
    descriptions, i18n literals) which may contain newlines, emoji, or other
    non-ASCII characters. Collapse whitespace and drop anything outside printable
    ASCII so labels stay short and render on any terminal/encoding.
    """
    if not text:
        return "anon"
    # Replace control/non-ASCII with spaces, then collapse, so a stripped
    # character between words doesn't leave a double space.
    text = "".join(ch if 32 <= ord(ch) < 127 else " " for ch in text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:_MAX_NAME_LEN] if text else "anon"


def _simple_object_name(node: Any) -> str | None:
    """Return a short name for the object of a member_expression, or None if too complex."""
    if node.type.endswith("identifier"):
        return node.text.decode("utf-8", errors="ignore") if node.text else None
    if node.type == "member_expression":
        obj = node.child_by_field_name("object")
        prop = node.child_by_field_name("property")
        if obj and prop:
            obj_name = _simple_object_name(obj)
            prop_name = prop.text.decode("utf-8", errors="ignore") if prop.text else None
            if obj_name and prop_name:
                combined = f"{obj_name}.{prop_name}"
                return _short_name(combined)
        return None
    # Complex literals (array, object, parenthesized, call) — don't stringify.
    return None


def _call_target_name(node: Any, source: bytes) -> str | None:
    """Best-effort name for a call target."""
    if node.type.endswith("identifier"):
        return _short_name(node.text.decode("utf-8", errors="ignore") if node.text else None)
    if node.type == "member_expression":
        obj = node.child_by_field_name("object")
        prop = node.child_by_field_name("property")
        prop_name = prop.text.decode("utf-8", errors="ignore") if prop and prop.text else None
        obj_name = _simple_object_name(obj) if obj else None
        if prop_name:
            return _short_name(f"{obj_name}.{prop_name}" if obj_name else prop_name)
        return _short_name(prop_name)
    # Fallback: first identifier child.
    for child in node.children:
        if child.type.endswith("identifier"):
            return _short_name(child.text.decode("utf-8", errors="ignore") if child.text else None)
    return None


def _python_import_modules(node: Any) -> list[tuple[str, int]]:
    """(module_dotted, relative_dots) per module imported by this statement.

    import_statement: one entry per dotted_name / aliased_import child.
    import_from_statement: exactly one entry from the module_name field —
    imported NAMES are deliberately ignored (they are symbols, not modules).
    """
    def _text(n: Any) -> str:
        return n.text.decode("utf-8", errors="ignore") if n is not None and n.text else ""

    out: list[tuple[str, int]] = []
    if node.type == "import_statement":
        for child in node.children:
            if child.type == "dotted_name":
                if _text(child):
                    out.append((_text(child), 0))
            elif child.type == "aliased_import":
                name = child.child_by_field_name("name")
                if _text(name):
                    out.append((_text(name), 0))
    elif node.type == "import_from_statement":
        module = node.child_by_field_name("module_name")
        if module is None:
            return out
        if module.type == "relative_import":
            dots = 0
            dotted = ""
            for child in module.children:
                if child.type == "import_prefix":
                    dots = len(_text(child))
                elif child.type == "dotted_name":
                    dotted = _text(child)
            if dots:
                out.append((dotted, dots))
        elif module.type == "dotted_name" and _text(module):
            out.append((_text(module), 0))
    return out


def _python_ancestor_packages(
    module: str, dots: int, rel_path: str, source_index: SourceIndex | None
) -> list[str]:
    """Resolved paths of the in-repo packages `import module` also executes (#55).

    `import pkg.sub` imports `pkg` as well: Python executes `pkg/__init__.py` and
    binds the ROOT name in the importer, so `pkg.build()` afterwards is a call into
    the package. Recording only the deepest module made every dotted importer
    invisible as a dependent of that `__init__.py` -- and a package `__init__.py` is
    where re-exports and shared constants live, so `impact` understated the blast
    radius of a high-traffic edit target. Silently: a missing edge cannot lower the
    imports ratio, which is computed over the edges that WERE emitted.

    Scoped to ancestors that resolve IN-REPO. `import os.path` gains nothing from a
    second edge to `os`: it would inflate the external count and move the imports
    ratio for a package that can never be a blast-radius target.

    The counterpart for the other spelling is `_python_from_import_submodules`,
    added for the mirror-image defect in issue #7.
    """
    if source_index is None or "." not in module:
        return []
    segments = module.split(".")
    out: list[str] = []
    for depth in range(1, len(segments)):
        resolved = source_index.resolve_python_module(rel_path, ".".join(segments[:depth]), dots)
        if resolved:
            out.append(resolved)
    return out


def _python_from_import_submodules(
    node: Any, rel_path: str, source_index: SourceIndex | None
) -> list[str]:
    """Resolved submodule paths for `from P import a, b` when a/b are modules.

    Mirrors _python_import_bindings' module-first probe (the
    `as_module = source_index.resolve_python_module(...)` check tried
    before the symbol fallback, in its import_from_statement branch)
    at the import-EDGE layer: the emission site only ever saw the base
    module, which is how `from aramid import pipeline` bound to the package
    __init__ and hid test files from impact (issue #7).
    """
    if node.type != "import_from_statement" or source_index is None:
        return []
    modules = _python_import_modules(node)
    if not modules:
        return []
    base_module, dots = modules[0]
    module_field = node.child_by_field_name("module_name")

    def _text(n: Any) -> str:
        return n.text.decode("utf-8", errors="ignore") if n is not None and n.text else ""

    out: list[Any] = []
    for child in node.children:
        if module_field is not None and child.id == module_field.id:
            # Identity-skip the module_name's own dotted_name (paren-safe;
            # see _python_import_bindings for the sibling-token trap).
            continue
        original = None
        if child.type == "dotted_name":
            original = _text(child)
        elif child.type == "aliased_import":
            original = _text(child.child_by_field_name("name"))
        if not original or "." in original:
            continue
        sub = f"{base_module}.{original}" if base_module else original
        resolved = source_index.resolve_python_module(rel_path, sub, dots)
        if resolved:
            out.append(resolved)
    return out


def _python_import_bindings(
    node: Any, rel_path: str, source_index: SourceIndex | None
) -> list[tuple[str, str, str | None]]:
    """(local name, kind, target) for each name ONE import statement binds.

    kind is "alias" (a module: target its file id, or None for the package root
    `import pkg.sub` binds), "symbol" (target the definition id in the module's
    file), "external" (did not resolve in-repo), "unresolved" (did not resolve,
    but a file of the repo answers to the name), or "unknown" (no source index
    to ask). For `from P import name`, `P.name` is tried as a MODULE first.
    Star imports bind nothing this can name.

    Where each binding LIVES is not decided here. The scope walk
    (`extract/pyscope.py`) binds it in the scope the statement sits in, so a
    function-local import no longer binds the name for the whole file (#71).
    """
    def _text(n: Any) -> str:
        return n.text.decode("utf-8", errors="ignore") if n is not None and n.text else ""

    def _missed(module: str, dots: int = 0) -> str:
        # "unresolved": an absolute import no stated root reaches, of a name a
        # file of this repository answers to. Not provably outside the repo,
        # so a call through it is not EXTERNAL_CALL and stays counted.
        if dots == 0 and source_index is not None and source_index.python_import_may_be_in_repo(module):
            return "unresolved"
        return "external"

    out: list[tuple[str, str, str | None]] = []
    if node.type == "import_statement":
        for child in node.children:
            if child.type == "dotted_name":
                module = _text(child)
                if not module:
                    continue
                root = module.split(".", 1)[0]
                if source_index is None:
                    out.append((root, "unknown", None))
                elif "." not in module:
                    resolved = source_index.resolve_python_module(rel_path, module)
                    out.append((module, "alias", _file_node_id(resolved, source_index)) if resolved else (module, _missed(module), None))
                elif source_index.resolve_python_module(rel_path, root) is None:
                    # `import pkg.sub` binds only the root name `pkg`. Mark it
                    # external ONLY if that root does not resolve in-repo -- a
                    # false external costs more than a missed one (spec §4.2).
                    out.append((root, _missed(root), None))
                else:
                    out.append((root, "alias", None))
            elif child.type == "aliased_import":
                module = _text(child.child_by_field_name("name"))
                local = _text(child.child_by_field_name("alias"))
                if not module or not local:
                    continue
                if source_index is None:
                    out.append((local, "unknown", None))
                    continue
                resolved = source_index.resolve_python_module(rel_path, module)
                out.append((local, "alias", _file_node_id(resolved, source_index)) if resolved else (local, _missed(module), None))
    elif node.type == "import_from_statement":
        modules = _python_import_modules(node)
        if not modules:
            return out
        base_module, dots = modules[0]
        module_field = node.child_by_field_name("module_name")
        for child in node.children:
            if module_field is not None and child.id == module_field.id:
                # The module_name field's own dotted_name is ALSO a plain child.
                # Skipped by identity: sibling-token sniffing missed the first
                # name inside parentheses (`from x import (a, b)`).
                continue
            if child.type == "dotted_name":
                original = local = _text(child)
            elif child.type == "aliased_import":
                original = _text(child.child_by_field_name("name"))
                local = _text(child.child_by_field_name("alias"))
            else:
                continue
            if not original or not local or "." in original:
                continue
            if source_index is None:
                out.append((local, "unknown", None))
                continue
            sub = f"{base_module}.{original}" if base_module else original
            as_module = source_index.resolve_python_module(rel_path, sub, dots)
            if as_module:
                out.append((local, "alias", _file_node_id(as_module, source_index)))
                continue
            parent = source_index.resolve_python_module(rel_path, base_module, dots)
            if parent:
                # A package that only re-exports the name does not define it:
                # bind to the file that does (#87).
                defining, defined_as = source_index.follow_python_reexport(parent, original)
                out.append((local, "symbol", _make_id(_file_node_id(defining, source_index), defined_as)))
            else:
                out.append((local, _missed(base_module, dots), None))
    return out


def _python_module_reexports(
    file_id: str, rel_path: str, source: bytes, source_index: SourceIndex
) -> dict[str, str]:
    """`<module>.<name>` -> where the module's own `from X import name` says it is (#107).

    The key is the id a call of `module.name` gets, `_make_id(<file id>,
    <name>)`; the value is the id of `name` in the file `X` resolves to. Only
    a name the module binds by that one statement is recorded (the rule #87
    applies to a package's `__init__.py`), and one that names a submodule
    (`from pkg import sub`) is not: `pkg.sub` is the module, not a name of
    `pkg`. The dispatch post-pass follows these across files, so a value
    depends on the module's own bytes and the file set alone, as its cache
    key does.
    """
    out: dict[str, str] = {}
    for (_, local), (module, level, original) in python_reexports_of(rel_path, source).items():
        if source_index.resolve_python_module(rel_path, f"{module}.{original}", level):
            continue
        defining = source_index.resolve_python_module(rel_path, module, level)
        if defining:
            out[_make_id(file_id, local)] = _make_id(_file_node_id(defining, source_index), original)
    return out


def _python_definition_name(node: Any) -> str | None:
    """A def/class node's name exactly as its graph node records it."""
    name_node = node.child_by_field_name("name")
    if name_node is None or not name_node.text:
        return None
    return _short_name(name_node.text.decode("utf-8", errors="ignore"))


def _python_file_ids(file_id: str, table: ScopeTable) -> dict[tuple[str, bool], str]:
    """Every definition's node id in one file, keyed by (qualname, module_level).

    Module-scope definitions keep `_make_id(file, name)` byte for byte; every
    other is scope-qualified (#70). The `<local>.<name>` phantom of each
    module-scope name is assigned here too, keyed as a scoped qualname.

    Assigned TOGETHER so they are distinct as the built graph sees them
    (`normalize_id`): a scoped id or phantom that a module-scope id -- or an
    earlier scoped id -- already holds is re-salted until it is free. Before,
    `def worker_run_7c6b1a()` merged into `Worker.run`, and
    `def local_generate_1c9caf()` owned every call through a parameter named
    `generate` (final review I2). Real names never collide, so a real file's
    ids are exactly `_scoped_id(file, qualname)`; only a crafted name moves.
    Sorted, so which of two colliding names keeps its id is deterministic.

    Bounded: after `_MAX_ID_SALTS` attempts the id is kept even though taken,
    which merges two definitions exactly as before this existed. Reaching that
    takes dozens of crafted names; an unbounded loop instead HUNG the build the
    moment `_scoped_id` stopped honouring `salt` (measured, by mutation).

    Phantoms are keyed by the RAW names `module_defines` answers for -- the
    guard `_python_bare_call` tests before it looks one up -- never by the
    recorded qualname: `_short_name` shortens a name over `_MAX_NAME_LEN`, and
    a phantom keyed by the short form made the lookup raise KeyError, which
    dropped the whole file from the graph (commit security review).
    """
    module_names = sorted({q for q, module_level in table.definitions.values() if module_level})
    scoped = sorted(
        {q for q, module_level in table.definitions.values() if not module_level}
        | {f"<local>.{name}" for name in table.module.binders if table.module_defines(name)}
    )
    ids: dict[tuple[str, bool], str] = {}
    taken: set[str] = set()
    for name in module_names:
        ids[(name, True)] = _make_id(file_id, name)
        taken.add(normalize_id(ids[(name, True)]))
    for qualname in scoped:
        salt = 0
        candidate = _scoped_id(file_id, qualname)
        while normalize_id(candidate) in taken and salt < _MAX_ID_SALTS:
            salt += 1
            candidate = _scoped_id(file_id, qualname, salt)
        ids[(qualname, False)] = candidate
        taken.add(normalize_id(candidate))
    return ids


def _python_name_confidence(name: str, resolution: Resolution) -> str:
    """`EXTERNAL_CALL` iff what `name` denotes provably leaves the repo (spec §4.2).

    A name bound in the file is external only when its binder is an import that
    did not resolve in-repo. A name bound nowhere in the file is Python's
    builtins scope, so `_EXTERNAL_GLOBALS` still classifies it. A local value
    named like a global (`for it in items: it.process()`) is NOT external: the
    binding is local, and a false external hides real code from the ratio and
    from dispatch's evidence gate.
    """
    if resolution.kind == "external":
        return "EXTERNAL_CALL"
    if resolution.kind == "none" and name in _EXTERNAL_GLOBALS:
        return "EXTERNAL_CALL"
    return "LOCAL_CALL"


def _python_bare_call(
    file_id: str, name: str, resolution: Resolution, table: ScopeTable, ids: dict[tuple[str, bool], str]
) -> tuple[str, str]:
    """(target id, confidence) for a bare-name call, from what the name denotes there.

    A local value -- a parameter, an assignment, a module object, two binders --
    keeps an UNBOUND edge rather than none: dropping it would take the site out
    of the `calls` denominator, and a ratio cannot see a missing site. Its
    target is today's placeholder, unless that id is a module-scope definition
    in this file and would bind it; then it is a phantom no definition can own
    (`<` is not an identifier character).
    """
    confidence = _python_name_confidence(name, resolution)
    if resolution.kind == "def" and resolution.qualname is not None:
        return ids[(resolution.qualname, resolution.module_level)], confidence
    if resolution.kind == "symbol" and resolution.target is not None:
        return resolution.target, confidence
    if resolution.kind == "member" and resolution.target is not None and resolution.qualname is not None:
        # `t = mod.attr; t()`: the call `mod.attr()` makes (#90).
        return _make_id(resolution.target, resolution.qualname), confidence
    if resolution.kind in ("value", "alias", "ambiguous-import") and table.module_defines(name):
        return ids[(f"<local>.{name}", False)], confidence
    return _resolve_call(file_id, name), confidence


def _python_definition_id(resolution: Resolution, ids: dict[tuple[str, bool], str]) -> str | None:
    """The node id of what a name denotes: a definition of this file, or an imported one."""
    if resolution.kind == "def" and resolution.qualname is not None:
        return ids[(resolution.qualname, resolution.module_level)]
    return resolution.target


#: Confidence of a Python `references` edge: a function used as a VALUE. The
#: bound-only filter in `_merge` keys on it, so another language's
#: `references` edges are never touched.
PY_VALUE_REFERENCE = "PY_VALUE_REFERENCE"

#: Nodes whose every direct expression child is a value: an argument, an element.
_PY_VALUE_SEQUENCES = frozenset({"argument_list", "list", "tuple", "set", "expression_list"})
#: Nodes whose one field holds a value.
_PY_VALUE_FIELDS = {
    "keyword_argument": ("value",),
    "pair": ("value",),  # never `key`; a dict comprehension's body is a pair too
    "default_parameter": ("value",),
    "typed_default_parameter": ("value",),
    "named_expression": ("value",),
    "assignment": ("right",),
    "lambda": ("body",),
    "boolean_operator": ("left", "right"),
    "list_comprehension": ("body",),
    "set_comprehension": ("body",),
    "generator_expression": ("body",),
}


def _python_value_operands(node: Any) -> Iterator[Any]:
    """The expressions `node` holds in a VALUE position, parentheses removed.

    A value position is one where what the expression names is handed on to
    be invoked somewhere else: an argument, the right of an assignment, a
    returned or yielded value, an element of a container, a default, the body
    of a lambda or a comprehension, an arm of a conditional, an operand of
    `and`/`or`. Left out on purpose: what a call calls (that is a call), the
    object of an attribute, a comparison, a subscript, a splat, a dict key, a
    condition, `x += f`, and a decorator (the decorated function is not
    passed on by name).
    """
    kind = node.type
    operands: list[Any] = []
    if kind in _PY_VALUE_SEQUENCES:
        # A keyword argument and a splat are children too, and are not names:
        # the first is read as its own node, the second names no function.
        operands = list(node.named_children)
    elif kind in _PY_VALUE_FIELDS:
        operands = [node.child_by_field_name(name) for name in _PY_VALUE_FIELDS[kind]]
    elif kind == "return_statement" or (
        kind == "yield" and not any(child.type == "from" for child in node.children)
    ):
        operands = [child for child in node.named_children if child.type != "comment"]
    elif kind == "conditional_expression":
        # value `if` condition `else` value: the middle one is the condition.
        parts = [child for child in node.named_children if child.type != "comment"]
        operands = [parts[0], parts[2]] if len(parts) == 3 else []
    for operand in operands:
        while operand is not None and operand.type == "parenthesized_expression":
            operand = next((child for child in operand.named_children if child.type != "comment"), None)
        if operand is not None:
            yield operand


def _python_value_reference(
    operand: Any, table: ScopeTable, ids: dict[tuple[str, bool], str]
) -> str | None:
    """The id a value operand names, where a call of the same spelling would bind.

    A bare name that denotes one definition or one imported symbol, or
    `module.name` on an imported in-repo module. Anything else -- a
    parameter, a local value, a name bound twice, an external or unresolved
    import, a builtin, `self.x` -- names no definition and gives None. The
    id may still be a class, a method or nothing at all; `_merge` keeps the
    edge only where it is a function.
    """
    def _text(node: Any) -> str:
        return node.text.decode("utf-8", errors="ignore") if node is not None and node.text else ""

    if operand.type == "identifier":
        scope = table.scope_of_name(operand)
        if scope is None:
            return None
        named = resolve(scope, _text(operand))
        if named.kind == "def" and named.qualname is not None:
            return ids.get((named.qualname, named.module_level))
        if named.kind == "symbol":
            return named.target
        if named.kind == "member" and named.target is not None and named.qualname is not None:
            return _make_id(named.target, named.qualname)
        return None
    if operand.type == "attribute":
        obj, attr = operand.child_by_field_name("object"), _text(operand.child_by_field_name("attribute"))
        if obj is None or obj.type != "identifier" or not attr:
            return None
        scope = table.scope_of_name(obj)
        if scope is None:
            return None
        root = resolve(scope, _text(obj))
        if root.kind == "alias" and root.target:
            return _make_id(root.target, attr)
    return None


#: Decorators that hand back the function, or a descriptor of it, without
#: registering it anywhere: a function under only these is invoked as its
#: callers say. Exact spellings, never a last segment: `@app.cache` and
#: `@router.wraps` register, whatever their names suggest (#182).
_PY_TRANSPARENT_DECORATOR_NAMES = frozenset({
    "staticmethod", "classmethod", "property", "abstractmethod", "overload", "override",
    "wraps", "cache", "lru_cache", "cached_property", "contextmanager", "asynccontextmanager",
    # Both hand back the function they decorate (deferred minor of #182's review).
    "final", "abstractproperty",
})
_PY_TRANSPARENT_MODULES = ("functools", "abc", "typing", "typing_extensions", "contextlib")
_PY_TRANSPARENT_DECORATORS = frozenset(
    f"{module}.{name}"
    for module in _PY_TRANSPARENT_MODULES
    for name in _PY_TRANSPARENT_DECORATOR_NAMES
)
#: The three a file uses without importing them.
_PY_BUILTIN_DECORATORS = frozenset({"staticmethod", "classmethod", "property"})


def _python_transparent_imports(root: Any) -> dict[str, str]:
    """Local name -> original name, for every `from <stdlib module> import n [as local]`.

    An external import keeps no module name in the scope table, so a bare
    `@wraps` from `functools` and one from `myapp` resolve alike; this is
    where the module is still known (final review of #182).
    """
    found: dict[str, str] = {}
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "import_from_statement":
            module = node.child_by_field_name("module_name")
            if module is not None and module.text and module.text.decode(
                "utf-8", errors="ignore"
            ) in _PY_TRANSPARENT_MODULES:
                for child in node.children:
                    if module is not None and child.id == module.id:
                        continue
                    if child.type == "dotted_name" and child.text:
                        name = child.text.decode("utf-8", errors="ignore")
                        found[name] = name
                    elif child.type == "aliased_import":
                        original = child.child_by_field_name("name")
                        alias = child.child_by_field_name("alias")
                        if original is not None and alias is not None and original.text and alias.text:
                            found[alias.text.decode("utf-8", errors="ignore")] = original.text.decode(
                                "utf-8", errors="ignore"
                            )
            continue
        stack.extend(node.children)
    return found
#: `@x.setter` and its kin: a property's accessors.
_PY_PROPERTY_ACCESSORS = frozenset({"setter", "getter", "deleter"})


def _python_dotted_name(node: Any) -> str | None:
    """`a.b.c` for an identifier or a chain of attributes on one; else None."""
    parts: list[str] = []
    while node is not None and node.type == "attribute":
        attribute = node.child_by_field_name("attribute")
        if attribute is None or not attribute.text:
            return None
        parts.append(attribute.text.decode("utf-8", errors="ignore"))
        node = node.child_by_field_name("object")
    if node is None or node.type != "identifier" or not node.text:
        return None
    parts.append(node.text.decode("utf-8", errors="ignore"))
    return ".".join(reversed(parts))


def _python_decorator_is_transparent(
    decorator: Any, table: ScopeTable, stdlib_imports: dict[str, str]
) -> bool:
    """Whether a `decorator` node leaves its function invoked only as called.

    `@module.name` and the call forms (`@lru_cache(maxsize=1)`) are read by the
    name they spell. A BARE name is read by what it is bound to: an unbound
    `staticmethod`, `classmethod` or `property` is the builtin, and any other
    transparent name must come from `from <stdlib module> import`. A `wraps`
    imported from anywhere else, or defined in the file, may register.
    Anything else -- a subscript, a lambda, an unknown name -- registers, as
    far as anyone can tell.
    """
    expression = next(
        (child for child in decorator.named_children if child.type != "comment"), None
    )
    if expression is not None and expression.type == "call":
        expression = expression.child_by_field_name("function")
    dotted = _python_dotted_name(expression) if expression is not None else None
    if dotted is None:
        return False
    if dotted in _PY_TRANSPARENT_DECORATORS:
        return True
    if "." not in dotted:
        scope = table.scope_of_name(expression)
        bound = resolve(scope, dotted) if scope is not None else None
        if bound is None:
            return False
        if bound.kind == "none":
            return dotted in _PY_BUILTIN_DECORATORS
        return (
            bound.kind == "external"
            and stdlib_imports.get(dotted) in _PY_TRANSPARENT_DECORATOR_NAMES
        )
    owner, _, accessor = dotted.partition(".")
    return accessor in _PY_PROPERTY_ACCESSORS and "." not in owner and bool(owner)


def _python_call_target(func: Any) -> tuple[str | None, str | None, str | None]:
    """(bare_name, object_name, attribute_name) for a Python call's function node."""
    def _text(n: Any) -> str | None:
        return n.text.decode("utf-8", errors="ignore") if n is not None and n.text else None

    if func.type == "identifier":
        return _text(func), None, None
    if func.type == "attribute":
        obj = func.child_by_field_name("object")
        attr = _text(func.child_by_field_name("attribute"))
        obj_name = _text(obj) if obj is not None and obj.type == "identifier" else None
        return None, obj_name, attr
    return None, None, None


def _python_attribute_root(node: Any) -> str | None:
    """Leftmost identifier of a (possibly nested) attribute chain.

    `os.path.join` parses as `attribute(attribute(identifier(os), path), join)`
    -- `_python_call_target` only looks at the immediate object, so for a
    depth->=2 chain `obj_name` comes back None and the import-bound root
    (`os`) is invisible to `_call_confidence`. Walked here purely to recover
    that root for classification; the `dotted` string used for targeting,
    dispatch (`_member`), and `should_keep_call_target` noise-filtering is
    untouched by this -- changing that shape trips the noise filter on leaf
    names like `join` for reasons unrelated to externality.
    """
    while node is not None and node.type == "attribute":
        node = node.child_by_field_name("object")
    if node is not None and node.type == "identifier" and node.text:
        return node.text.decode("utf-8", errors="ignore")
    return None


def _extract_python(file_id: str, rel_path: str, source: bytes, tree: Any, source_index: SourceIndex | None = None) -> ExtractionResult:
    result = ExtractionResult()
    root = tree.root_node

    def _line(node: Any) -> int:
        return node.start_point[0] + 1

    file_node = _node(file_id, "file", Path(rel_path).name, rel_path)
    if source_index is not None:
        # For the dispatch post-pass, which takes it off again: what a call of
        # `<this module>.<name>` reaches where the module only imports the name.
        reexports = _python_module_reexports(file_id, rel_path, source, source_index)
        if reexports:
            file_node["_reexports"] = reexports
    result.nodes.append(file_node)

    # One pass builds every Python scope and what each binds (#70, #71). The walk
    # below reads it: each def/class gets its scope-qualified identity, and each
    # bare name resolves in the scope its call is EVALUATED in.
    table = collect_scopes(
        root,
        lambda statement: _python_import_bindings(statement, rel_path, source_index),
        _python_definition_name,
    )
    ids = _python_file_ids(file_id, table)
    stdlib_imports = _python_transparent_imports(root)

    class_ids: set[str] = set()
    # Evidence that a function is invoked in a way that makes no edge (#182),
    # gathered as the walk goes and set on the nodes once it is done:
    # - each function's reasons known where it is defined;
    evidence: dict[str, set[str]] = {}
    # - the innermost class each def and class is written in, and class names,
    #   so `self.X`, `cls.X` and `C.X` name a method of THAT class;
    innermost_class: dict[str, str] = {}
    class_names: dict[str, str] = {}
    method_class: dict[str, tuple[str, str]] = {}
    passed_methods: set[tuple[str, str]] = set()
    # - every id a value use named, which `_merge` drops where it is a method.
    referenced_ids: set[str] = set()

    def _class_at(parent_id: str | None) -> str | None:
        """The innermost class a position whose container is `parent_id` is in."""
        if parent_id in class_ids:
            return parent_id
        return innermost_class.get(parent_id) if parent_id else None

    # ``parent_id`` is the nearest named container (for ``contains`` edges);
    # ``scope_id`` is the nearest enclosing function (for ``calls`` attribution).
    def walk(node: Any, parent_id: str | None, scope_id: str) -> None:
        if node.type in ("function_definition", "class_definition"):
            located = table.definitions.get(node.id)
            name = _python_definition_name(node)
            if located is None or name is None:
                walk_children(node, parent_id, scope_id)
                return
            qualname, module_level = located
            did = ids[(qualname, module_level)]
            enclosing_class = _class_at(parent_id)
            if enclosing_class is not None:
                innermost_class[did] = enclosing_class
            if node.type == "function_definition":
                extra: dict[str, Any] = {"qualname": qualname}
                reasons = evidence.setdefault(did, set())
                decorated = node.parent
                if decorated is not None and decorated.type == "decorated_definition" and any(
                    child.type == "decorator"
                    and not _python_decorator_is_transparent(child, table, stdlib_imports)
                    for child in decorated.children
                ):
                    reasons.add("decorator")
                if parent_id in class_ids:
                    extra["is_method"] = True
                    method_class[did] = (parent_id, name)
                elif module_level and resolve(table.module, name).kind != "def":
                    # The module binds the name again (`f = wrap(f)`): whoever
                    # imports it gets that value, not this function. For the
                    # value-reference post-pass, which takes the mark off again.
                    extra["_rebound"] = True
                    reasons.add("refused-value")
                result.nodes.append(_node(did, "function", name, rel_path, _line(node), extra))
                if parent_id:
                    result.edges.append(_edge(parent_id, did, "contains", rel_path, _line(node)))
                walk_children(node, did, did)
                return
            class_ids.add(did)
            class_names[did] = name
            class_node = _node(did, "class", name, rel_path, _line(node), {"qualname": qualname})
            body_scope = table.class_scope.get(node.id)
            if body_scope is not None and body_scope.parent is not None:
                # For the dispatch post-pass (#73), which takes all six off
                # again: the bases in order, which of them are builtin classes
                # (#106), the names the body binds in some
                # other way than one `def` written straight in it (a `def`
                # under an `if` is there only if the `if` ran it, and one
                # under `global` or `nonlocal` binds the name somewhere
                # else), the names its methods assign on the instance, the
                # names set on the class outside its body, and how the class
                # is made beyond its body and bases. With them `self.m()` and
                # `super().m()` are bound to the method Python finds, not to
                # every method called `m`.
                class_node["_bases"], class_node["_builtin_bases"] = _python_class_bases(
                    node, body_scope.parent, table, ids
                )
                class_node["_stops"] = sorted(
                    {
                        bound for bound, binders in body_scope.binders.items()
                        if not (len(binders) == 1 and binders[0].kind == "def")
                    }
                    | table.conditional.get(id(body_scope), set())
                    | body_scope.globals
                    | body_scope.nonlocals
                )
                class_node["_self_binds"] = sorted(table.instance_binds.get(id(body_scope), ()))
                class_node["_class_binds"] = sorted(table.class_binds.get(id(body_scope), ()))
                class_node["_made"] = _python_class_making(node, body_scope.parent, table)
            result.nodes.append(class_node)
            if parent_id:
                result.edges.append(_edge(parent_id, did, "contains", rel_path, _line(node)))
            # Inheritance
            for base in node.children:
                if base.type == "argument_list":
                    for arg in base.children:
                        if arg.type.endswith("identifier") and arg.text:
                            base_name = arg.text.decode("utf-8", errors="ignore")
                            base_target = _make_id(base_name)
                            if body_scope is not None and body_scope.parent is not None:
                                # Where the source states which class the name
                                # is, the edge ends at that class (#86); any
                                # other base keeps its placeholder.
                                named = resolve(body_scope.parent, base_name)
                                if named.kind in ("def", "symbol"):
                                    base_target = _python_definition_id(named, ids) or base_target
                            result.edges.append(_edge(did, base_target, "inherits", rel_path, _line(arg)))
            walk_children(node, did, scope_id)
        elif node.type in ("import_statement", "import_from_statement"):
            for module, dots in _python_import_modules(node):
                resolved = (
                    source_index.resolve_python_module(rel_path, module, dots)
                    if source_index is not None
                    else None
                )
                if resolved:
                    result.edges.append(_edge(
                        file_id, _file_node_id(resolved, source_index), "imports", rel_path,
                        _line(node), confidence="EXACT_IMPORT",
                    ))
                    # `import pkg.sub` also imports `pkg` (#55). Deliberately NOT
                    # applied to `from pkg.sub import x`: that executes the package
                    # too, but binds only `x`, so there is no `pkg.` call to
                    # attribute -- and `test_from_import_symbol_only_edge_unchanged`
                    # pins one edge per module for that spelling.
                    for ancestor in (
                        _python_ancestor_packages(module, dots, rel_path, source_index)
                        if node.type == "import_statement" else ()
                    ):
                        result.edges.append(_edge(
                            file_id, _file_node_id(ancestor, source_index), "imports", rel_path,
                            _line(node), confidence="EXACT_IMPORT",
                        ))
                elif (
                    dots == 0 and source_index is not None
                    and source_index.python_import_may_be_in_repo(module)
                ):
                    # No stated root reaches it, but a file of this repository
                    # answers to the name: a miss, at default confidence, so it
                    # stays in the imports denominator. Tagged external it left
                    # it, and an empty `imported-by` graded decision_grade
                    # while false.
                    missed = _edge(file_id, _make_id(module), "imports", rel_path, _line(node))
                    # The name as written, which the placeholder id does not
                    # keep: the answer contract reads it to tell which files
                    # this import may be of (`answer_contract`).
                    missed["unresolved_module"] = module
                    result.edges.append(missed)
                else:
                    result.edges.append(_edge(
                        file_id, _make_id(module) if module else _make_id("package"),
                        "imports", rel_path, _line(node), confidence="EXTERNAL_IMPORT",
                    ))
            for sub in _python_from_import_submodules(node, rel_path, source_index):
                result.edges.append(_edge(
                    file_id, _file_node_id(sub, source_index), "imports", rel_path,
                    _line(node), confidence="EXACT_IMPORT",
                ))
            walk_children(node, parent_id, scope_id)
        elif node.type == "call":
            # `_python_call_target` and `_edge` stay module-global lookups, and the
            # edge is made BEFORE the call's children are walked:
            # scripts/pyscopeoracle.py pairs each site with its edge on exactly that.
            func = node.child_by_field_name("function")
            bare, obj_name, attr = _python_call_target(func) if func is not None else (None, None, None)
            edge = None
            scope = table.scope_of_call(node)
            # The list holds the builtins of every language, so a name on it is
            # left without an edge only where the file binds nothing by that
            # name: a class `Error` or a function `make` of this file or one it
            # imports is called like any other (#85).
            resolution = resolve(scope, bare) if bare else None
            if bare and resolution is not None and (
                bare not in _LANGUAGE_BUILTIN_GLOBALS or resolution.kind != "none"
            ):
                target, confidence = _python_bare_call(file_id, bare, resolution, table, ids)
                edge = _edge(scope_id, target, "calls", rel_path, _line(node), confidence=confidence)
            elif attr:
                dotted = f"{obj_name}.{attr}" if obj_name else attr
                recovered_root = obj_name or _python_attribute_root(func)
                root_binding = resolve(scope, recovered_root) if recovered_root else None
                if obj_name and root_binding is not None and root_binding.kind == "alias" and root_binding.target:
                    edge = _edge(
                        scope_id, _make_id(root_binding.target, attr), "calls", rel_path, _line(node),
                        confidence="LOCAL_CALL",
                    )
                elif root_binding is not None and root_binding.kind == "ambiguous-import":
                    # Imports that disagree on what the root is (final review I1):
                    # a module object either way, so no `_member` and no name
                    # dispatch -- an honest unbound edge, kept in the denominator.
                    if should_keep_call_target(dotted):
                        edge = _edge(
                            scope_id, _resolve_call(file_id, dotted), "calls", rel_path, _line(node),
                            confidence="LOCAL_CALL",
                        )
                elif should_keep_call_target(dotted):
                    # What the receiver IS, where the source states it (#79). An
                    # instance of a builtin type -- a literal, `open(p)`, a local
                    # bound only from those -- has no method of this repository,
                    # so the call gets no edge, as a bare `len(x)` gets none.
                    # Bound by name it was a call to whichever method of the
                    # repository shared the name: `f.read()` to `Cache.read`.
                    stated = stated_receiver(func.child_by_field_name("object"), scope)
                    definition = stated.definition if stated is not None else None
                    if stated is None or definition is not None:
                        # Unresolved member call: file-scoped phantom now, re-pointed
                        # (or dropped) by the method-dispatch post-pass via _member.
                        # Confidence is read off the receiver's ROOT as the scope walk
                        # resolved it (a depth->=2 chain like `os.path.join` tests `os`,
                        # not `join`). When no receiver root can be recovered,
                        # `dotted` is the bare attribute name and says nothing about
                        # where the call goes, so it is never classified external (#14).
                        edge = _edge(
                            scope_id, _resolve_call(file_id, dotted), "calls", rel_path, _line(node),
                            confidence=(
                                _python_name_confidence(recovered_root, root_binding)
                                if recovered_root is not None and root_binding is not None
                                else "LOCAL_CALL"
                            ),
                        )
                        edge["_member"] = attr
                        if definition is not None:
                            # `Beta().m()`, `Beta.m()`, or a local bound only from
                            # `Beta()`: the post-pass binds to that class's own `m`
                            # where it has one, and by name where it has not.
                            edge["_receiver"] = _python_definition_id(definition, ids)
                            if stated is not None and stated.walk is not None:
                                # `self.m()` or `super().m()`: the class named is
                                # the one the call is written in, and `m` is looked
                                # for along its bases (#73).
                                edge["_walk"] = stated.walk
            if edge is not None:
                result.edges.append(edge)
            walk_children(node, parent_id, scope_id)
        else:
            # A function used as a VALUE here (rounds 303, 362): no call site,
            # so it made no edge, and `callers` listed the direct calls alone.
            for operand in _python_value_operands(node):
                if operand.type == "attribute":
                    # `self.X`, `cls.X` or `C.X` handed on inside class C: no
                    # edge (v1 binds no member value), but X is invoked from
                    # wherever the value goes, and its answers must say so.
                    owner = operand.child_by_field_name("object")
                    attribute = operand.child_by_field_name("attribute")
                    in_class = _class_at(parent_id)
                    if (
                        in_class is not None and owner is not None and owner.type == "identifier"
                        and attribute is not None and attribute.text and owner.text
                    ):
                        owner_name = owner.text.decode("utf-8", errors="ignore")
                        if owner_name in ("self", "cls") or owner_name == class_names.get(in_class):
                            passed_methods.add(
                                (in_class, attribute.text.decode("utf-8", errors="ignore"))
                            )
                referenced = _python_value_reference(operand, table, ids)
                if referenced is not None:
                    referenced_ids.add(referenced)
                    result.edges.append(_edge(
                        scope_id, referenced, "references", rel_path, _line(operand),
                        confidence=PY_VALUE_REFERENCE,
                    ))
            walk_children(node, parent_id, scope_id)

    def walk_children(node: Any, parent_id: str | None, scope_id: str) -> None:
        for child in node.children:
            walk(child, parent_id, scope_id)

    walk(root, file_id, file_id)
    for did, (class_id, method_name) in method_class.items():
        if (class_id, method_name) in passed_methods:
            evidence[did].add("method-value")
        if did in referenced_ids:
            # Named bare in its class body (`signals = {"tick": on_tick}`): a
            # value use of the method that `_merge` will not keep as an edge.
            evidence[did].add("refused-value")
    for n in result.nodes:
        reasons = evidence.get(n["id"]) if n.get("kind") == "function" else None
        if reasons:
            n["unmodelled_invocation"] = sorted(reasons)
    return result


def _extract_go(file_id: str, rel_path: str, source: bytes, tree: Any) -> ExtractionResult:
    """Heuristic Go extraction: functions, methods, types, imports, calls.

    Same fidelity tier as the Python path — no package-level import resolution.
    `recv.Method()` selector calls carry `_member` so the global method-dispatch
    post-pass links them to `method_declaration` definitions (tagged is_method);
    selector calls that resolve to no known method (fmt.Println, http.Get, ...)
    are dropped by the phantom filter. Known limitation: cross-file calls to
    plain package FUNCTIONS via selector (`utils.Helper()`) resolve only when
    the name matches a method; the file-level import edge still records the
    package dependency.
    """
    result = ExtractionResult()
    root = tree.root_node

    def _line(node: Any) -> int:
        return node.start_point[0] + 1

    def _text(node: Any) -> str | None:
        return node.text.decode("utf-8", errors="ignore") if node is not None and node.text else None

    result.nodes.append(_node(file_id, "file", Path(rel_path).name, rel_path))

    def _emit_import(spec: Any) -> None:
        path_node = spec.child_by_field_name("path")
        mod = (_text(path_node) or "").strip("'\"`")
        if mod:
            # No resolver for Go imports (no package-level resolution, see
            # docstring above) — default EXTRACTED confidence, not
            # EXTERNAL_IMPORT. EXTERNAL_IMPORT is reserved for genuinely
            # external/stdlib modules a resolver *tried and failed* to
            # resolve (health schema 2 excludes it from imports ratios);
            # tagging every Go import that way would hide 100% of this
            # language's phantom cross-file linkage from resolution_health.
            result.edges.append(_edge(file_id, _make_id(mod), "imports", rel_path, _line(spec)))

    def walk(node: Any, parent_id: str | None, scope_id: str) -> None:
        t = node.type
        if t in ("function_declaration", "method_declaration"):
            name = _short_name(_text(node.child_by_field_name("name")))
            if name:
                mid = _make_id(file_id, name)
                extra = {"is_method": True} if t == "method_declaration" else None
                result.nodes.append(_node(mid, "function", name, rel_path, _line(node), extra=extra))
                if parent_id:
                    result.edges.append(_edge(parent_id, mid, "contains", rel_path, _line(node)))
                walk_children(node, mid, mid)
            else:
                walk_children(node, parent_id, scope_id)
        elif t == "type_declaration":
            for spec in node.children:
                if spec.type == "type_spec":
                    name = _short_name(_text(spec.child_by_field_name("name")))
                    if name:
                        tid = _make_id(file_id, name)
                        result.nodes.append(_node(tid, "class", name, rel_path, _line(spec)))
                        if parent_id:
                            result.edges.append(_edge(parent_id, tid, "contains", rel_path, _line(spec)))
            walk_children(node, parent_id, scope_id)
        elif t == "import_declaration":
            for child in node.children:
                if child.type == "import_spec":
                    _emit_import(child)
                elif child.type == "import_spec_list":
                    for spec in child.children:
                        if spec.type == "import_spec":
                            _emit_import(spec)
        elif t == "call_expression":
            func = node.child_by_field_name("function")
            if func is not None:
                member: str | None = None
                if func.type == "selector_expression":
                    operand = _text(func.child_by_field_name("operand"))
                    field = _text(func.child_by_field_name("field"))
                    called = _short_name(f"{operand}.{field}" if operand and field else field)
                    member = field
                else:
                    called = _call_target_name(func, source)
                if called and called not in _LANGUAGE_BUILTIN_GLOBALS and should_keep_call_target(called):
                    edge = _edge(scope_id, _resolve_call(file_id, called), "calls", rel_path, _line(node), confidence=_call_confidence(called))
                    if member:
                        edge["_member"] = member
                    result.edges.append(edge)
            walk_children(node, parent_id, scope_id)
        else:
            walk_children(node, parent_id, scope_id)

    def walk_children(node: Any, parent_id: str | None, scope_id: str) -> None:
        for child in node.children:
            walk(child, parent_id, scope_id)

    walk(root, file_id, file_id)
    return result


def _extract_rust(
    file_id: str,
    rel_path: str,
    source: bytes,
    tree: Any,
    source_index: SourceIndex | None = None,
) -> ExtractionResult:
    """Heuristic Rust extraction: fns, impl methods, types, use decls, calls.

    `x.method()` (field_expression) and `Type::assoc()` (scoped_identifier)
    calls carry `_member` so the method-dispatch post-pass links them to impl
    functions (tagged is_method); unresolved ones (.clone(), String::from, ...)
    are dropped by the phantom filter. Macro invocations (println!, vec!) are a
    different node type and are never extracted as calls.
    """
    result = ExtractionResult()
    root = tree.root_node

    def _line(node: Any) -> int:
        return node.start_point[0] + 1

    def _text(node: Any) -> str | None:
        return node.text.decode("utf-8", errors="ignore") if node is not None and node.text else None

    result.nodes.append(_node(file_id, "file", Path(rel_path).name, rel_path))

    def _use_target(node: Any) -> str | None:
        # `use a::b::{c, d};` -> record the common prefix `a::b`; `use x as y` -> `x`.
        raw = _text(node.child_by_field_name("argument"))
        if not raw:
            return None
        raw = raw.split("{")[0].split(" as ")[0].strip().rstrip(":").strip()
        return raw or None

    def _inline_mod_depth(node: Any) -> int:
        """How many inline `mod { ... }` blocks enclose this node.

        `super::` inside an inline module still refers to *this* file, at any
        nesting depth, so a `#[cfg(test)] mod tests { use super::X; }` must not
        be resolved against the parent directory. Read from the ancestor chain
        rather than threaded through walk(), which would touch every recursive
        call site for one rarely-needed number.
        """
        depth = 0
        current = node.parent
        while current is not None:
            if current.type == "mod_item" and current.child_by_field_name("body") is not None:
                depth += 1
            current = current.parent
        return depth

    def walk(node: Any, parent_id: str | None, scope_id: str, in_impl: bool) -> None:
        t = node.type
        if t == "function_item":
            name = _short_name(_text(node.child_by_field_name("name")))
            if name:
                mid = _make_id(file_id, name)
                extra = {"is_method": True} if in_impl else None
                result.nodes.append(_node(mid, "function", name, rel_path, _line(node), extra=extra))
                if parent_id:
                    result.edges.append(_edge(parent_id, mid, "contains", rel_path, _line(node)))
                walk_children(node, mid, mid, in_impl)
            else:
                walk_children(node, parent_id, scope_id, in_impl)
        elif t in ("struct_item", "enum_item", "trait_item"):
            name = _short_name(_text(node.child_by_field_name("name")))
            if name:
                cid = _make_id(file_id, name)
                result.nodes.append(_node(cid, "class", name, rel_path, _line(node)))
                if parent_id:
                    result.edges.append(_edge(parent_id, cid, "contains", rel_path, _line(node)))
                walk_children(node, cid, scope_id, in_impl)
            else:
                walk_children(node, parent_id, scope_id, in_impl)
        elif t == "impl_item":
            impl_type = _text(node.child_by_field_name("type"))
            impl_parent = _make_id(file_id, impl_type.split("<")[0]) if impl_type else parent_id
            walk_children(node, impl_parent, scope_id, True)
        elif t == "mod_item":
            body = node.child_by_field_name("body")
            if body is None:
                # `mod foo;` -- a file module. This is Rust's file-inclusion
                # mechanism and the only structural link between the files of a
                # multi-file crate, so without it such a crate has no
                # module-structure edges at all.
                mod_name = _short_name(_text(node.child_by_field_name("name")))
                if mod_name and source_index is not None:
                    resolved = source_index.resolve_rust_mod(rel_path, mod_name)
                    if resolved is not None and resolved != rel_path:
                        result.edges.append(
                            _edge(
                                file_id,
                                _file_node_id(resolved, source_index),
                                "imports",
                                rel_path,
                                _line(node),
                            )
                        )
            else:
                # Inline `mod foo { ... }` -- same file, no edge. Nesting depth
                # is read from the ancestor chain by _inline_mod_depth.
                walk_children(node, parent_id, scope_id, in_impl)
        elif t == "use_declaration":
            target = _use_target(node)
            if target:
                resolution = (
                    source_index.resolve_rust_use(rel_path, target, _inline_mod_depth(node))
                    if source_index is not None
                    else None
                )
                if resolution is not None and resolution.rel_path is not None:
                    # _file_node_id, NOT _make_id: the target must be the id the
                    # file node was created under, or the edge stays unbound.
                    if resolution.rel_path != rel_path:
                        # A file importing itself carries no dependency.
                        result.edges.append(
                            _edge(
                                file_id,
                                _file_node_id(resolution.rel_path, source_index),
                                "imports",
                                rel_path,
                                _line(node),
                            )
                        )
                elif resolution is not None and resolution.external:
                    # Confirmed external (allowlisted root or declared Cargo
                    # dependency) -- excluded from the imports ratio.
                    result.edges.append(
                        _edge(
                            file_id,
                            _make_id(target),
                            "imports",
                            rel_path,
                            _line(node),
                            confidence="EXTERNAL_IMPORT",
                        )
                    )
                else:
                    # Unresolved, or no index at all: default confidence, so the
                    # miss stays visible to resolution_health rather than being
                    # laundered as external.
                    result.edges.append(
                        _edge(file_id, _make_id(target), "imports", rel_path, _line(node))
                    )
        elif t == "call_expression":
            func = node.child_by_field_name("function")
            if func is not None:
                called: str | None
                member: str | None = None
                # False when `called` degrades to the bare method name because the
                # receiver could not be named -- `build().format()`, `(a + b).test()`.
                # Such a name says nothing about where the call goes, so classifying
                # it against _EXTERNAL_GLOBALS produces a false external (#14
                # mechanism A, threaded for Python at :1414 and TS/JS at :474 and
                # missed here until #56).
                attributable = True
                if func.type == "field_expression":
                    value = _simple_rust_value(func.child_by_field_name("value"), _text)
                    field = _text(func.child_by_field_name("field"))
                    attributable = bool(value and field)
                    called = _short_name(f"{value}.{field}" if value and field else field)
                    member = field
                elif func.type == "scoped_identifier":
                    name = _text(func.child_by_field_name("name"))
                    called = _short_name((_text(func) or "").replace("::", "."))
                    member = name
                elif func.type == "generic_function":
                    inner = func.child_by_field_name("function")
                    called = _short_name((_text(inner) or "").replace("::", "."))
                    member = _text(inner.child_by_field_name("name")) if inner is not None and inner.type == "scoped_identifier" else None
                else:
                    called = _call_target_name(func, source)
                if called and called not in _LANGUAGE_BUILTIN_GLOBALS and should_keep_call_target(called):
                    edge = _edge(
                        scope_id, _resolve_call(file_id, called), "calls", rel_path, _line(node),
                        confidence=_call_confidence(called, attributable=attributable),
                    )
                    if member:
                        edge["_member"] = member
                    result.edges.append(edge)
            walk_children(node, parent_id, scope_id, in_impl)
        else:
            walk_children(node, parent_id, scope_id, in_impl)

    def walk_children(node: Any, parent_id: str | None, scope_id: str, in_impl: bool) -> None:
        for child in node.children:
            walk(child, parent_id, scope_id, in_impl)

    walk(root, file_id, file_id, False)
    return result


def _simple_rust_value(node: Any, _text: Any) -> str | None:
    """Short receiver name for a Rust field_expression value, or None if complex."""
    if node is None:
        return None
    if node.type in ("identifier", "self"):
        return _text(node)
    return None


def _resolve_import(rel_path: str, source_lit: str, source_index: SourceIndex | None = None) -> Any | None:
    """Best-effort resolve relative/local imports to a known project file path."""
    if source_index is not None:
        return source_index.resolve_ts_import_detail(rel_path, source_lit)
    return None


def _resolve_call(
    file_id: str,
    called: str,
    import_symbols: dict[str, str] | None = None,
    namespaces: dict[str, str] | None = None,
) -> str:
    """Convert a call target string into a node id.

    A plain identifier that was imported into this file resolves to the
    definition node in the file that exports it (cross-file). A single-segment
    member call whose receiver is a whole-module binding -- `import * as ns` or
    `const m = require('./x')` -- resolves to that export in the module's file.
    Otherwise the call is attached to the current file's namespace (same-file
    resolution).
    """
    if import_symbols and called and "." not in called:
        mapped = import_symbols.get(called)
        if mapped:
            return mapped
    if namespaces and called and called.count(".") == 1:
        receiver, member = called.split(".")
        module_file_id = namespaces.get(receiver)
        if module_file_id:
            return _make_id(module_file_id, member)
    # Local call: if called starts with lowercase or is relative, attach to file namespace.
    if called and not called.startswith(".") and not called.startswith("node_modules"):
        # Try namespaced under file first; fallback to bare id.
        return _make_id(file_id, called)
    return _make_id(called)


def _extract_generic(file_id: str, rel_path: str, source: bytes, language: str) -> ExtractionResult:
    """Fallback for languages we can't parse structurally yet."""
    result = ExtractionResult()
    result.nodes.append(_node(file_id, "file", Path(rel_path).name, rel_path))
    # TODO: add comment extraction, markdown headings, JSON keys, etc.
    return result


def _extract_html(file_id: str, rel_path: str, source: bytes, source_index: SourceIndex | None) -> ExtractionResult:
    """A page, and an `imports` edge to each script and stylesheet it loads by tag.

    Channel round 355. In a site of static pages these tags are the only place
    "which pages load this file" is written, and with no edge `impact` on a
    browser script answered "none found".

    Only a reference that names exactly one file of the repository is an edge.
    One that could be local but names no single file (a file that is not there,
    or a root-absolute path two folders answer to) makes none, and its last
    segment is kept on the page's node as `unresolved_assets`: an answer about a
    file of that name then says its absence is not proof
    (`answer_contract.unresolved_asset_touches`). It is not a placeholder edge,
    so it is in no resolution ratio; the ratio could not carry it anyway.
    """
    result = ExtractionResult()
    unresolved: set[str] = set()
    targets: set[str] = set()
    if source_index is not None:
        for url, line in asset_references(source):
            target, name = resolve_asset(rel_path, url, source_index.rel_paths)
            if name is not None:
                unresolved.add(name)
            elif target is not None and target != rel_path and target not in targets:
                targets.add(target)
                result.edges.append(
                    _edge(file_id, _file_node_id(target, source_index), "imports", rel_path, line, confidence="EXACT_IMPORT")
                )
    extra = {"unresolved_assets": sorted(unresolved)} if unresolved else None
    result.nodes.append(_node(file_id, "file", Path(rel_path).name, rel_path, extra=extra))
    return result


def extract_file(entry: FileEntry, cfg: Config, cache: Cache | None = None, source_index: SourceIndex | None = None) -> ExtractionResult:
    """Extract nodes and edges from a single file, using cache if available."""
    compiler_resolver_active = bool(
        source_index
        and source_index.typescript.available
        and entry.language in ("javascript", "typescript", "tsx", "jsx")
    )
    cache_language = f"{entry.language or 'unknown'}:{'tsc' if compiler_resolver_active else 'ast'}"
    if source_index is not None and entry.language in _RESOLVER_LANGUAGES:
        # Import resolution happens at extraction time, so a cached result
        # embeds which sibling modules existed when it was written. Keying on
        # content_hash alone let an unchanged importer keep stale EXACT_IMPORT /
        # EXTERNAL_IMPORT edges after a sibling was added or removed (#2).
        # Only resolver-consulting languages pay this invalidation: Go and Rust
        # extraction is file-local and cannot go stale this way.
        cache_language = f"{cache_language}:fs{source_index.file_set_digest()}"
        if entry.language == "python":
            # A name imported through a package is bound to the file the
            # package's `__init__.py` re-exports it from, and that file's bytes
            # are not the importer's (#87).
            cache_language = f"{cache_language}:rx{source_index.python_reexport_digest()}"
            roots_digest = source_index.python_roots_digest()
            if roots_digest:
                # A declared import root is read from a config file's text, so
                # neither the importer's bytes nor the file set sees it change.
                cache_language = f"{cache_language}:pr{roots_digest}"
    if source_index is not None and source_index.file_ids:
        # A file node id is the plain one unless another path shares it, and an
        # import edge names its target by that id; so a cached extraction is
        # good only for the same set of marked ids (#82). A tree with no such
        # pair adds nothing here, and its keys are what they were.
        marked = "\0".join(f"{path}\0{file_id}" for path, file_id in sorted(source_index.file_ids.items()))
        cache_language = f"{cache_language}:fid{hashlib.blake2s(marked.encode('utf-8'), digest_size=8).hexdigest()}"
    # What is cached names the file: every node id and `source_file` in it is
    # built from the path. Keyed on the bytes and the language alone, two files
    # with the same bytes shared one entry, so one of them was answered with
    # the other's nodes and had none of its own, and a file moved with its
    # bytes unchanged kept its old path (#74).
    cache_key = ("ast", entry.content_hash, cache_language, entry.rel_path)
    if cache is not None and not compiler_resolver_active:
        cached = cache.read(*cache_key)
        if cached is not None:
            return _result_from_dict(cached)

    rel_path = entry.rel_path
    file_id = _file_node_id(rel_path, source_index)

    try:
        with open(entry.abs_path, "rb") as f:
            source = f.read()
    except Exception as e:
        return ExtractionResult(error=f"read_error: {e}")

    if entry.language in ("javascript", "typescript", "tsx", "jsx"):
        parser = _LOADER.parser(entry.language)
        if parser is None:
            return _extract_generic(file_id, rel_path, source, entry.language)
        try:
            tree = parser.parse(source)
        except Exception as e:
            return ExtractionResult(error=f"parse_error: {e}")
        result = _extract_ts_js(file_id, rel_path, source, tree, source_index)
    elif entry.language in ("python", "go", "rust"):
        parser = _LOADER.parser(entry.language)
        if parser is None:
            return _extract_generic(file_id, rel_path, source, entry.language)
        try:
            tree = parser.parse(source)
        except Exception as e:
            return ExtractionResult(error=f"parse_error: {e}")
        if entry.language == "python":
            result = _extract_python(file_id, rel_path, source, tree, source_index)
        elif entry.language == "rust":
            result = _extract_rust(file_id, rel_path, source, tree, source_index)
        else:
            result = _extract_go(file_id, rel_path, source, tree)
    elif entry.language == "html":
        try:
            result = _extract_html(file_id, rel_path, source, source_index)
        except Exception as e:
            return ExtractionResult(error=f"parse_error: {e}")
    else:
        result = _extract_generic(file_id, rel_path, source, entry.language or "unknown")

    if cache is not None:
        cache.write(_result_to_dict(result), *cache_key)

    return result


def _result_to_dict(result: ExtractionResult) -> dict[str, Any]:
    return {"nodes": result.nodes, "edges": result.edges, "error": result.error}


def _result_from_dict(data: dict[str, Any]) -> ExtractionResult:
    return ExtractionResult(
        nodes=data.get("nodes", []),
        edges=data.get("edges", []),
        error=data.get("error"),
    )


def _error_record(rel_path: str, error: str) -> dict[str, Any]:
    code, _, _rest = error.partition(":")
    return {"code": code.strip() or "extract_error", "subject": rel_path, "detail": error}


def extract_all(entries: list[FileEntry], cfg: Config, cache: Cache | None = None) -> ExtractionResult:
    """Extract all files, optionally in parallel."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    results: list[ExtractionResult] = []
    error_records: list[dict[str, Any]] = []
    source_index = SourceIndex.from_entries(entries, cfg)
    file_ids = _colliding_file_ids(entry.rel_path for entry in entries)
    if file_ids:
        source_index = dataclasses.replace(source_index, file_ids=file_ids)
    if cfg.workers <= 1:
        for entry in entries:
            result = extract_file(entry, cfg, cache, source_index)
            if result.error:
                error_records.append(_error_record(entry.rel_path, result.error))
            results.append(result)
        merged = _merge(results)
        merged.errors = sorted(error_records, key=lambda r: r["subject"])
        return merged

    with ThreadPoolExecutor(max_workers=cfg.workers) as pool:
        futures = {pool.submit(extract_file, entry, cfg, cache, source_index): entry for entry in entries}
        for future in as_completed(futures):
            entry = futures[future]
            try:
                result = future.result()
            except Exception as e:
                result = ExtractionResult(error=f"worker_error: {entry.rel_path}: {e}", nodes=[], edges=[])
            if result.error:
                error_records.append(_error_record(entry.rel_path, result.error))
            results.append(result)
    merged = _merge(results)
    merged.errors = sorted(error_records, key=lambda r: r["subject"])
    return merged


# Cap on how many same-named class methods one `recv.method()` call may link to.
# Method names in real codebases are almost always globally unique, so the common
# path is a 1:1 re-point. A small ambiguous set (2..cap) links to every candidate
# (bounded fan-out that keeps reachability useful). Above the cap the name is too
# generic to guess, so resolution is skipped and the original file-scoped phantom
# edge is left untouched (pre-fix behavior).
_MAX_METHOD_DISPATCH_CANDIDATES = 3


def _python_class_bases(
    node: Any, scope: PyScope, table: ScopeTable, ids: dict[tuple[str, bool], str]
) -> tuple[list[str | None], list[str | None]]:
    """Each base of a class statement, in order: the id of the class it names, or None.

    A base is resolved where the source states it: a bare name that denotes a
    definition of this file or an import that resolved inside the repository.
    Anything else -- a builtin, an attribute (`models.Model`), a call, a
    subscript (`Generic[T]`), a splat -- is None: a base that was not read.
    It may bind any name, and it may derive from a class that was read.
    `object` is left out: it is last in every linearisation and defines no
    method of the repository. Class keywords (`metaclass=...`) are not bases.

    The second list is as long as the first: the name of the builtin class a
    base is, where it is one (a bare name the file does not bind), and None
    elsewhere. Only `super()` reads it (#106): no class of the repository
    stands behind a builtin, so where the method `super()` finds is a
    builtin's, it is none of the repository's. A star import may bind the
    name; `super()` itself is not read beside one (`_is_bare_super`), so the
    list needs no check of its own for it.
    """
    bases: list[str | None] = []
    builtin_bases: list[str | None] = []
    arguments = node.child_by_field_name("superclasses")
    for arg in arguments.named_children if arguments is not None else ():
        if arg.type in ("comment", "keyword_argument", "dictionary_splat"):
            continue
        written = arg.text.decode("utf-8", errors="ignore")
        found = resolve(scope, written) if arg.type == "identifier" else None
        if found is not None and found.kind in ("def", "symbol"):
            bases.append(_python_definition_id(found, ids))
            builtin_bases.append(None)
        elif (
            found is not None and found.kind == "none"
            and arg.text == b"object" and not table.module.star_import
        ):
            continue
        else:
            bases.append(None)
            builtin = (
                found is not None and found.kind == "none"
                and isinstance(getattr(builtins, written, None), type)
            )
            builtin_bases.append(written if builtin else None)
    return bases, builtin_bases


#: What `class_method` answers where the method `super()` finds is a builtin's (#106).
_A_BUILTIN_S_METHOD = "<builtin>"


def _a_builtin_has(builtin_names: Collection[str], method: str) -> bool:
    """Whether a method lookup that reaches these builtin classes finds `method`
    in one of them or in a class they derive from (`object` among them).

    Each class's own namespace is read, not `hasattr`: `hasattr(dict, "mro")`
    is true because `type` defines `mro`, and `super()` never looks there.
    """
    return any(
        method in vars(cls) for name in builtin_names for cls in getattr(builtins, name).__mro__
    )


def _python_class_making(node: Any, scope: PyScope, table: ScopeTable) -> list[str]:
    """What makes a class besides its body and its bases: "decorator",
    "keyword", "rebound".

    Each puts methods on a class that no `def` in its body wrote.

    A decorator is handed the class and returns what the name is bound to:
    `@dataclass` makes `__init__`, and any decorator may set or replace a
    name. Which ones do not is not read here.

    A keyword is `metaclass=M`, or an argument for a metaclass or for an
    `__init_subclass__`. A metaclass makes the class and every class derived
    from it, and may set anything on each. `metaclass=type`, where `type` is
    the builtin, is the one keyword that says nothing: `type` makes every
    class.

    Rebound: the scope the class statement is in binds the class's name more
    than once. `Mid = marks(Mid)` is a decorator under another spelling. A
    class written twice (`if FLAG: class Mid ... else: class Mid ...`) is two
    classes, and one node of the graph. Either way the name does not say
    which class it is.
    """
    made: list[str] = []
    parent = node.parent
    if parent is not None and parent.type == "decorated_definition":
        if any(child.type == "decorator" for child in parent.children):
            made.append("decorator")
    name_node = node.child_by_field_name("name")
    own_name = name_node.text.decode("utf-8", errors="ignore") if name_node is not None and name_node.text else ""
    home = resolving_scope(scope, own_name)
    if home is None or len(home.binders[own_name]) != 1:
        made.append("rebound")
    arguments = node.child_by_field_name("superclasses")
    for arg in arguments.named_children if arguments is not None else ():
        if arg.type == "keyword_argument":
            name, value = arg.child_by_field_name("name"), arg.child_by_field_name("value")
            if (
                name is not None and name.text == b"metaclass"
                and value is not None and value.type == "identifier" and value.text == b"type"
                and resolve(scope, "type").kind == "none" and not table.module.star_import
            ):
                continue
        elif arg.type != "dictionary_splat":
            continue
        made.append("keyword")
        break
    return made


def _c3_linearisation(
    cls: str,
    bases_of: dict[str, list[str | None]],
    memo: dict[str, tuple[str, ...] | None],
    stack: frozenset[str] = frozenset(),
) -> tuple[str, ...] | None:
    """Python's method resolution order (C3) for a class whose every base was read.

    It is Python's order only then: see `_python_class_order` for what a base
    that could not be read does to it. None for classes that derive from each
    other and for bases that admit no order: Python refuses both.
    """
    if cls in memo:
        return memo[cls]
    if cls in stack:
        return None
    parents = [base for base in bases_of[cls] if base is not None]
    sequences: list[list[str]] = []
    for parent in parents:
        line = _c3_linearisation(parent, bases_of, memo, stack | {cls})
        if line is None:
            memo[cls] = None
            return None
        sequences.append(list(line))
    sequences.append(list(parents))
    out = [cls]
    while any(sequences):
        head = next(
            (
                sequence[0] for sequence in sequences
                if sequence and not any(sequence[0] in other[1:] for other in sequences)
            ),
            None,
        )
        if head is None:
            memo[cls] = None
            return None
        out.append(head)
        for sequence in sequences:
            if sequence and sequence[0] == head:
                del sequence[0]
    memo[cls] = tuple(out)
    return memo[cls]


def _python_class_order(
    cls: str, bases_of: dict[str, list[str | None]]
) -> tuple[list[str], dict[Any, set[Any]], set[Any]]:
    """What the source states about the order of `cls`'s linearisation.

    Returns the classes `cls` derives from through bases that were read
    (itself among them), what is certain to come AFTER each, and one marker
    per base that was not read.

    The order of the classes that were read is NOT Python's order when a base
    was not: that base may derive from one of them, and Python then puts that
    one later. `class Child(Left, Right)`, `Left(Top)`, `Right(Unread)` reads
    as Child, Left, Top, Right, and is Child, Left, Right, Unread, Top when
    `Unread` derives from `Top`. Two things do hold whatever was not read,
    because C3 keeps them in a class and in everything derived from it: a
    class comes before each of its bases, and the bases of a class keep the
    order they are written in. `after` is those two, for every class here. A
    base that was not read is in it as a marker of its own, `(class, position)`;
    whatever stands behind that base comes after the marker.
    """
    classes: list[str] = []
    after: dict[Any, set[Any]] = {}
    unread: set[Any] = set()
    pending = [cls]
    while pending:
        current = pending.pop()
        if current in classes:
            continue
        classes.append(current)
        earlier: Any = current
        for position, base in enumerate(bases_of[current]):
            written: Any = base
            if base is None or base not in bases_of:
                written = (current, position)
                unread.add(written)
            else:
                pending.append(base)
            # After the class for its first base, after the base before it for
            # the others: which is after the class as well.
            after.setdefault(earlier, set()).add(written)
            earlier = written
    return classes, after, unread


def _comes_before_all(first: Any, others: Collection[Any], after: dict[Any, set[Any]]) -> bool:
    """Whether `after` puts `first` before every one of `others`."""
    reached: set[Any] = set()
    pending = [first]
    while pending:
        for later in after.get(pending.pop(), ()):
            if later not in reached:
                reached.add(later)
                pending.append(later)
    # A class that comes after itself is one Python refuses to make.
    return first not in reached and all(other in reached for other in others)

# Languages where the reachability gate has been MEASURED. Deliberately just
# Python -- see `_dispatch_is_gated` for why this is not simply "every language
# whose imports bind to a file node".
_DISPATCH_GATED_LANGUAGES = frozenset({"python"})

# Languages that share one runtime and can therefore hold one another's objects.
# Dispatch may cross freely INSIDE a family and never BETWEEN two of them.
#
# Only entries that MERGE distinct `LANGUAGE_BY_EXT` labels belong here; anything
# absent is its own family (see `_interop_family`), so a new extractor is isolated
# by default rather than silently pooled with an existing ecosystem.
_INTEROP_FAMILY_BY_LANGUAGE: Final = {
    "javascript": "ecmascript",
    "typescript": "ecmascript",
    "jsx": "ecmascript",
    "tsx": "ecmascript",
}


def _interop_family(source_file: str | None) -> str | None:
    """Which call-compatible ecosystem this file belongs to, or None if unknown.

    An EXACT invariant, unlike the reachability proxy in `_dispatch_is_gated`:
    graphite models no FFI, so a JavaScript call site cannot reach a Python `def`
    under any typing discipline. That is why this gate needs no per-language
    measurement before being applied everywhere -- it removes only bindings that
    are impossible, never ones that are merely unlikely.

    Scoped to a FAMILY rather than to the raw language label because
    `LANGUAGE_BY_EXT` maps `.ts -> typescript` and `.tsx -> tsx`: a plain label
    comparison would delete every call from a `.ts` module into a `.tsx`
    component, which is ordinary code in every React repo graphite is pointed at.

    Resolved through `LANGUAGE_BY_EXT` for the same reason `_dispatch_is_gated` is
    -- a private suffix list would agree with the extractor only by coincidence.

    FAILS OPEN on `None`: a file whose extension the extractor does not classify
    has no family, and dispatch from or to it is left exactly as it was.
    """
    if not source_file:
        return None
    language = LANGUAGE_BY_EXT.get(Path(source_file).suffix.casefold())
    if language is None:
        return None
    return _INTEROP_FAMILY_BY_LANGUAGE.get(language, language)


def _dispatch_is_gated(source_file: str | None) -> bool:
    """Whether method dispatch from this file is restricted to reachable definitions.

    ONE OF THREE FILTERS, and the only optional one. Do not read "not gated here"
    as "dispatch from this file is unconstrained": the evidence gate (never
    re-point a proven-EXTERNAL_CALL) and the interop-family gate (never re-point
    across `_interop_family`) both apply in EVERY language, gated or not. They are
    exact -- an externality proof and a "no FFI is modelled" invariant -- so they
    needed no per-language measurement. This one is a proxy, which is why it does.

    Resolved through `LANGUAGE_BY_EXT` -- the same table `collect_files` uses to pick
    an extractor -- so the gate cannot disagree with the walk that produced the edge.
    A private suffix list here would agree with that table only by coincidence: `.py`
    happens to be the sole extension mapping to `python` today, and a `.pyw` or `.pyi`
    entry added there would silently escape a hardcoded list while still being
    extracted as Python.

    FAILS OPEN, and the allowlist is narrower than the mechanism can support.

    The gate rests on a proxy: "the caller does not import the definer" standing in
    for "the caller cannot be holding one of those". That proxy is never exact --
    every language here is duck-typed or structurally typed, so a function can be
    handed an instance of a class it never mentions. It is admitted for Python
    because it was MEASURED there (#54): on this repo it removed 1400+ edges whose
    every sampled member was a false binding, and added back ~350 real ones that the
    ambiguity cap had been abandoning.

    TypeScript/JavaScript are NOT gated BY THIS FILTER, on evidence rather than
    caution. `test_member_call_ambiguous_small_set_links_to_all` pins the documented
    small-ambiguous-set fan-out using `x: any` and no import at all -- a shape that
    is idiomatic in TS and that this gate would delete. Rust is ungated for the
    duller reason that this repo contains none, so nothing here could measure it.
    Extending the allowlist is a per-language measurement, not a one-line edit.
    (The two exact filters above still constrain TS/JS dispatch -- #56 removed a
    `.mjs` call bound to a Python `def` without any help from this gate.)

    Go could not be gated even with evidence: its in-repo imports target a
    synthesized PACKAGE id (`example_com_repo_store`) that never equals the file
    node id of any file in that package, and files within one package see each
    other with no import statement at all.
    """
    if not source_file:
        return False
    language = LANGUAGE_BY_EXT.get(Path(source_file).suffix.casefold())
    return language in _DISPATCH_GATED_LANGUAGES


def _follow_python_reexports(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> None:
    """Re-point each id of a name a Python module only imports to its definition (#107).

    `front.target(x)`, where `front.py` binds `target` only by `from pkg.impl
    import target`, was extracted as a call of `pkg_front_py_target`, which no
    file defines; so were `t = front.target; t(x)`, `from pkg.front import
    target` and a base class or receiver named that way. Each module's own
    imports are on its file node (`_reexports`); here they are followed across
    files, for as many hops as the source states, to the id the last module
    names. A definition is never moved: a module that defines a name binds it
    twice, and such a name is not recorded. A cycle stops at
    `MAX_REEXPORT_HOPS`, on an id no file defines.

    Edge targets of every relation are re-pointed, and so are ``_receiver``
    on an edge and ``_bases`` on a class node, the other two places a
    definition id is read; ``_reexports`` is taken off every node.
    """
    hops: dict[str, str] = {}
    for n in nodes:
        hops.update(n.pop("_reexports", None) or {})
    if not hops:
        return

    def follow(target: str) -> str:
        for _ in range(MAX_REEXPORT_HOPS):
            hop = hops.get(target)
            if hop is None:
                break
            target = hop
        return target

    for e in edges:
        e["target"] = follow(e["target"])
        if e.get("_receiver") is not None:
            e["_receiver"] = follow(e["_receiver"])
    for n in nodes:
        if n.get("_bases") is not None:
            n["_bases"] = [None if base is None else follow(base) for base in n["_bases"]]


def _resolve_method_dispatch(
    nodes: list[dict[str, Any]], edges: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Re-point `recv.method(...)` member-call edges to class method definitions.

    NAME-BASED heuristic (full TS type inference is out of scope). Each member call
    carries the bare method name in ``_member`` (set during the TS/JS walk); the
    call target as extracted is only a file-scoped phantom (``<file>_<recv>_<method>``).
    Here we map the method name to every class-method definition node (tagged
    ``is_method``) sharing that name and re-point the edge accordingly, which is what
    makes ``store.X()`` / ``cj.X()`` / ``this.X()`` dispatch visible to callers/calls/
    reaches, including across files.

    Ambiguity policy (``_MAX_METHOD_DISPATCH_CANDIDATES``): a unique name re-points to
    the single definition; 2..cap candidates each get an edge; with more than cap (or
    zero) candidates the original edge is kept only if its target is a real node or it
    is EXTERNAL_CALL, and is otherwise DROPPED -- the site leaves the graph and the
    `calls` denominator (caveat `python-member-call-over-dispatch-cap`). Arrow-valued class fields
    (``foo = () => {}``) parse as ``public_field_definition`` rather than
    ``method_definition``; they are tagged ``is_method`` at extraction so they are
    indexed here on equal terms (#19).

    A Python member call whose receiver the source STATES also carries
    ``_receiver``, the id of the class it names (#79). Where that class has a
    method of the name itself, the call is bound to it and to nothing else; the
    name is not consulted. Where it has none (the method is inherited, or the id
    is not a class at all) the call is bound by name as above.

    A call on `self` or on a bare `super()` carries ``_walk`` as well, and
    ``_receiver`` is then the class the call is WRITTEN in (#73). Python says
    which method runs for an object of that class: the first one in the
    class's linearisation, from the class for `self` and after it for
    `super()`. It is read off what the Python extractor left on each class
    node -- ``_bases``, ``_stops``, ``_self_binds``, ``_class_binds``,
    ``_made``:

    * where every base of the class and of its bases was read, the
      linearisation is computed as Python computes it;
    * where one was not, a method is bound only if what is written puts its
      class before every other class that binds the name and before every
      base that was not read (`_python_class_order`);
    * a class that binds the name some other way than one `def` can be the
      first, and then nothing is bound; so can a method that assigns
      `self.<name>`, for a call on `self`;
    * a class is not only the `def`s in its body. A decorated class may have
      any name, so it too can be the first, and then nothing is bound.
      Nothing is bound at all where a class among those read is made with a
      keyword (a metaclass), where one above the class has an
      `__init_subclass__`, where the name is set on one of them from outside
      its body or by a class method, or, for a call on `self`, where one has
      a `__getattribute__`;
    * a class whose NAME its scope binds more than once (`Mid = marks(Mid)`,
      or the class written twice under an `if`) is not read: nothing is bound
      in it, and for a class derived from it, it is a base that was not read.

    Everywhere else the call is bound by name as above. The reachability gate
    and the cap are not applied to a method found this way: the bases are the
    evidence.

    None of that is read behind a base that was NOT read: a metaclass or an
    `__init_subclass__` there can set a name on the class itself, over its own
    `def`. So "bound" says what the classes that were read state, and not more.

    One case of a base that was not read is read for `super()` alone (#106):
    a builtin class, named in ``_builtin_bases``. No class of the repository
    stands behind a builtin. So where no class that was read binds the name,
    every base that was not read is a builtin, and a builtin (or `object`)
    has the name, what `super()` finds is the builtin's, and the call gets no
    edge, as a call of a builtin gets none. Bound by name, it was a call to
    every method of the name in reach.

    Before any of it, a name a Python module only imports is followed to its
    definition (`_follow_python_reexports`, #107), so the ids read below are
    the definitions' own.

    ``_member``, ``_receiver`` and ``_walk`` are stripped from every returned
    edge, and the six class tags and ``_reexports`` from every node, so none
    leaks into the graph.
    """
    _follow_python_reexports(nodes, edges)
    # method name (casefolded) -> set of definition node ids. A set collapses the
    # same method appearing twice in the pre-dedup node list, so the cap counts
    # distinct definitions.
    methods_by_name: dict[str, set[str]] = {}
    method_names: dict[str, str] = {}
    for n in nodes:
        if n.get("is_method") and n.get("name"):
            methods_by_name.setdefault(n["name"].casefold(), set()).add(n["id"])
            method_names[n["id"]] = n["name"]
    known_ids = {n["id"] for n in nodes}
    # class id -> its OWN methods by name, read off the `contains` edges. A node
    # is tagged `is_method` only where its container is a class, so whatever
    # contains one is a class and no kind needs checking.
    own_methods: dict[str, dict[str, str]] = {}
    for e in edges:
        if e.get("relation") == "contains" and e.get("target") in method_names:
            own_methods.setdefault(e["source"], {})[method_names[e["target"]]] = e["target"]

    # What the Python walk left on each class node (#73), taken off again here.
    bases_of: dict[str, list[str | None]] = {}
    stops_of: dict[str, frozenset[str]] = {}
    instance_binds_of: dict[str, frozenset[str]] = {}
    class_binds_of: dict[str, frozenset[str]] = {}
    made_of: dict[str, frozenset[str]] = {}
    builtin_bases_of: dict[str, list[str | None]] = {}
    for n in nodes:
        bases = n.pop("_bases", None)
        builtin_bases = n.pop("_builtin_bases", None)
        stops = n.pop("_stops", None)
        instance_binds = n.pop("_self_binds", None)
        class_binds = n.pop("_class_binds", None)
        made = n.pop("_made", None)
        if bases is not None:
            bases_of[n["id"]] = bases
            builtin_bases_of[n["id"]] = list(builtin_bases or ())
            stops_of[n["id"]] = frozenset(stops or ())
            instance_binds_of[n["id"]] = frozenset(instance_binds or ())
            class_binds_of[n["id"]] = frozenset(class_binds or ())
            made_of[n["id"]] = frozenset(made or ())
    # A class whose name its scope binds more than once. The name does not
    # say which class it is, and two statements of one name are one node
    # here. Nothing is bound by class in it, and for a class derived from it,
    # it is a base that was not read.
    rebound = {cls for cls, made in made_of.items() if "rebound" in made}
    for cls, written in bases_of.items():
        bases_of[cls] = [None if base in rebound else base for base in written]
    linearisations: dict[str, tuple[str, ...] | None] = {}
    orders: dict[str, tuple[list[str], dict[Any, set[Any]], set[Any]]] = {}

    def body_binds(cls: str, name: str) -> bool:
        return name in stops_of[cls] or name in own_methods.get(cls, {})

    def class_method(cls: str, method: str, walk: str) -> str | None:
        """The `method` that runs for `self.method()` (or `super().method()`)
        written in `cls`, for an object of `cls` itself; None where the source
        does not state it."""
        if cls not in bases_of or cls in rebound:
            return None
        if cls not in orders:
            orders[cls] = _python_class_order(cls, bases_of)
        classes, after, unread = orders[cls]
        # A class is not only the `def`s in its body. Where the source shows
        # one of the roads by which a class gets a method no `def` wrote, the
        # `def`s do not say which method runs.
        # A metaclass makes the class it is named on and every class derived
        # from it, and may set anything on each.
        if any("keyword" in made_of[current] for current in classes):
            return None
        # `__init_subclass__` runs when a class BELOW the one that has it is
        # made, and may set anything on that class.
        if any(body_binds(current, "__init_subclass__") for current in classes if current != cls):
            return None
        # The name is set on a class of the chain from outside its body
        # (`K.name = ...`), or by a class method (`cls.name = ...`), which sets
        # it on its own class or on one derived from it.
        if any(method in class_binds_of[current] for current in classes):
            return None
        if walk == "self":
            # A function is not a data descriptor: an instance attribute of
            # the name, set by any class of the chain, is what `self.name`
            # finds. And every `self.name` goes through `__getattribute__`.
            # `super()` looks on the classes itself: neither applies to it.
            if any(
                method in instance_binds_of[current] or body_binds(current, "__getattribute__")
                for current in classes
            ):
                return None
        # Every class that binds the name, by one `def` or some other way. A
        # decorated class may have any name, whatever its body says. `super()`
        # does not look in the class it is written in. `__name` is mangled
        # with that class, so no other class can provide it.
        private = method.startswith("__") and not method.endswith("__")
        binders = [
            current for current in classes
            if (walk == "self" if current == cls else not private)
            and ("decorator" in made_of[current] or body_binds(current, method))
        ]
        if walk == "super" and not binders and unread:
            # No class that was read binds the name. Where every base that
            # was not read is a builtin, no class of the repository stands
            # behind any of them, and one of them has the name, `super()`
            # finds a builtin's method (#106).
            builtin_names: list[str] = []
            for current, position in unread:
                named = builtin_bases_of.get(current, [])
                builtin = named[position] if position < len(named) else None
                if builtin is None:
                    break
                builtin_names.append(builtin)
            else:
                if _a_builtin_has(builtin_names, method):
                    return _A_BUILTIN_S_METHOD
        if not unread:
            # Every base was read, so the order is Python's own.
            line = _c3_linearisation(cls, bases_of, linearisations) or ()
            first = next((current for current in line if current in binders), None)
        else:
            # Some base was not. What stands behind it may bind the name, and
            # may reorder the classes that were read; so the class must come
            # before every unread base and before every other binder by what
            # is written alone.
            first = next(
                (
                    current for current in binders
                    if _comes_before_all(current, [*unread, *(b for b in binders if b != current)], after)
                ),
                None,
            )
        if first is None or "decorator" in made_of[first] or method in stops_of[first]:
            return None
        return own_methods.get(first, {}).get(method)

    # Which file each definition lives in, and which files each file imports
    # DIRECTLY. Both are needed to answer "could this caller have reached that
    # definition at all" -- see the reachability filter below (#54).
    # The id a path's file node was given is read off that node: a path whose
    # plain id another path has was given another (#82).
    file_node_of_path: dict[str, str] = {
        n["source_file"]: n["id"] for n in nodes if n.get("kind") == "file" and n.get("source_file")
    }

    def file_node_id_of(path: str) -> str:
        return file_node_of_path.get(path) or _file_node_id(path)

    file_of_node: dict[str, str] = {
        n["id"]: file_node_id_of(n["source_file"]) for n in nodes if n.get("source_file")
    }
    # Which interop family each definition belongs to, for the family gate below.
    family_of_node: dict[str, str | None] = {
        n["id"]: _interop_family(n["source_file"]) for n in nodes if n.get("source_file")
    }
    imports_by_file: dict[str, set[str]] = {}
    for e in edges:
        if e.get("relation") == "imports" and e.get("source") and e.get("target"):
            imports_by_file.setdefault(e["source"], set()).add(e["target"])
    # The definitions of each name by the file they are in, so the reachability
    # gate below reads the caller's file and the files it imports rather than
    # every definition of the name, once per call. That walk was quadratic in a
    # tree where many classes share a method name (`__init__`, `step`): each
    # call bound by name cost one lookup per definition of it.
    methods_by_name_and_file: dict[str, dict[str | None, set[str]]] = {}
    for name, ids in methods_by_name.items():
        by_file = methods_by_name_and_file.setdefault(name, {})
        for node_id in ids:
            by_file.setdefault(file_of_node.get(node_id), set()).add(node_id)
    # The interop-family gate turns on the name and the caller's family alone.
    same_family: dict[tuple[str, str], frozenset[str]] = {}

    # This gate reads import edges literally, which is only sound while they are
    # complete. It once carried its own ancestor-package expansion, because
    # `import pkg.sub` emitted no edge to `pkg/__init__.py` and the gate would
    # otherwise refuse `pkg.build()` -- a call on the very name that statement
    # binds. #55 emits that edge, so the compensation became unfalsifiable (removing
    # it changed no test) and was deleted rather than left looking like protection.
    # `test_a_dotted_import_reaches_the_package_it_binds` is what now guards the
    # coupling: it fails if those edges ever stop being emitted.

    out: list[dict[str, Any]] = []
    for e in edges:
        method = e.pop("_member", None)  # strip from every edge, resolved or not
        receiver = e.pop("_receiver", None)
        walk = e.pop("_walk", None)
        if not method or e.get("relation") != "calls":
            out.append(e)
            continue
        # The source states the receiver's class and that class defines the
        # method (#79): bound there, with no guess to gate. Bound by name this
        # was also a call to every other method of the name in reach, so
        # `callers Alpha.setup` listed a function that only builds a `Beta`.
        if receiver and walk:
            # `self.m()` / `super().m()`: the first `m` along the bases of the
            # class the call is written in (#73).
            own = class_method(receiver, method, walk)
            if own == _A_BUILTIN_S_METHOD:
                # What runs is a builtin's method: no edge, as a call of a
                # builtin has none (#106).
                continue
        else:
            own = own_methods.get(receiver, {}).get(method) if receiver else None
        if own is not None:
            e["target"] = own
            out.append(e)
            continue
        # Evidence gate (#56), applied BEFORE the name lookup and in every language.
        # `_call_confidence` tags EXTERNAL_CALL only when the call PROVABLY leaves
        # the repo: an attributable receiver root bound by an import that did not
        # resolve in-repo, or an `_EXTERNAL_GLOBALS` name no in-repo binding shadows.
        # An unnameable receiver returns LOCAL_CALL precisely so a bare method name
        # can never be classified external (#14 mechanism A). Re-pointing such an
        # edge by bare method name overrules evidence with a guess -- and did, 52
        # times on graphite's own graph: `os.close(fd)` bound to an in-repo `close`,
        # `sys.stdin.read()` to `cache.py::read`, `os.kill(pid, 0)` to three
        # different in-repo `kill`s, `path.resolve()` in a .mjs file to a `resolve`
        # defined in a PYTHON test.
        #
        # The #54 gate below cannot catch these: the import that makes the
        # definition "reachable" is real and irrelevant, because the receiver is
        # `os`. Externality is evidence that gate never consults.
        name = method.casefold()
        if e.get("confidence") == "EXTERNAL_CALL":
            candidates: Collection[str] | None = None
        else:
            candidates = methods_by_name.get(name)
        # Interop-family gate (#56). An EXACT invariant rather than a proxy:
        # graphite models no FFI, so a JavaScript call site cannot reach a Python
        # `def` under any typing discipline. Measured live before this existed --
        # `path.resolve(input.root)` in `src/graphite/ts_resolver.mjs` bound to a
        # `resolve` defined in `tests/test_git_security.py`, and reported at
        # decision_grade.
        #
        # Applies in EVERY language, gated or not, because it removes only bindings
        # that are impossible; the per-language census the reachability gate below
        # still waits on is about bindings that are merely unlikely. Fails open on
        # either side: an unclassified extension has no family and is left alone.
        if candidates:
            caller_family = _interop_family(e.get("source_file"))
            if caller_family is not None:
                if (name, caller_family) not in same_family:
                    same_family[name, caller_family] = frozenset(
                        c for c in candidates
                        if family_of_node.get(c) in (None, caller_family)
                    )
                candidates = same_family[name, caller_family]
        # Reachability gate (#54). A name-only match let `Path(...).resolve()` bind
        # to a test double's `resolve`, and `f.write(text)` to a `write` defined in
        # a test file -- 232 and 30 false callers respectively, graded
        # decision_grade, with the mis-bindings counted as `bound` so the health
        # ratio rose as the defect got worse. A definition the caller neither
        # declares nor imports cannot be the receiver's method, whatever its name.
        # Filtering BEFORE the cap is deliberate: reachability is exactly the
        # disambiguation the cap was standing in for, so a common name with one
        # reachable definition now resolves instead of being abandoned as
        # "too generic to guess".
        if candidates and _dispatch_is_gated(e.get("source_file")):
            caller_file = file_node_id_of(e["source_file"])
            reachable: set[str] | frozenset[str] = imports_by_file.get(caller_file, frozenset())
            in_file = methods_by_name_and_file[name]
            candidates = {
                c
                for file in (caller_file, *reachable) if file in in_file
                for c in in_file[file] if c in candidates
            }
        if not candidates or len(candidates) > _MAX_METHOD_DISPATCH_CANDIDATES:
            # Member call that resolves to no known definition -- or one the
            # evidence gate above refused to resolve. Keep it when the target
            # is a real node, or when the call was classified EXTERNAL_CALL.
            #
            # The EXTERNAL_CALL arm is what makes the evidence gate a REFUSAL TO
            # RE-POINT rather than a deletion: the edge stays, pointing where it
            # already pointed, so health.py can go on excluding it from the
            # resolution denominator. It can only exclude what is present.
            #
            # (This comment used to justify that arm by saying EXTERNAL_CALL "does
            # NOT require an attributable receiver". That was already false when it
            # was written: _call_confidence:139 returns LOCAL_CALL when
            # `attributable` is False, which is #14 mechanism A. The Rust site was
            # the one place the argument still held, and it was threaded in fefe350.)
            #
            # Everything else still DROPS: `c.json()`, `db.prepare()`,
            # `stmt.bind()` -- unattributable receivers whose bare method name
            # does NOT collide with _EXTERNAL_GLOBALS -- are the
            # framework/runtime noise this filter exists to remove.
            if e.get("target") in known_ids or e.get("confidence") == "EXTERNAL_CALL":
                out.append(e)
            continue
        # Unique -> single re-point; small set -> one edge per candidate (sorted
        # for determinism). Duplicates are absorbed by the dedup in _merge.
        for target in sorted(candidates):
            re_pointed = dict(e)
            re_pointed["target"] = target
            out.append(re_pointed)
    return out


#: Most site lines an edge lists; `sites_total` gives the count past it (#182).
SITES_CAP = 20
#: Relations whose edges list their sites: what `callers` and `calls` read.
_SITE_RELATIONS = frozenset({"calls", "references"})


def _location_order(location: str | None) -> tuple[int, str]:
    """Sort key for an edge's `source_location`: the line NUMBER first (§4.5).

    As a string `L12` sorts before `L9`, so the edge `_merge` kept for a
    (source, target, relation) triple named an arbitrary site rather than the
    first one. A missing or non-`L<digits>` location sorts after every line.
    """
    if location and location[0] == "L" and location[1:].isdigit():
        return int(location[1:]), location
    return sys.maxsize, location or ""


def _merge(results: list[ExtractionResult]) -> ExtractionResult:
    merged = ExtractionResult()
    # Collect all nodes/edges, then sort deterministically before dedup.
    all_nodes: list[dict[str, Any]] = []
    all_edges: list[dict[str, Any]] = []
    for r in results:
        all_nodes.extend(r.nodes)
        all_edges.extend(r.edges)
        if r.error:
            merged.error = r.error

    # Resolve `recv.method()` member calls against the global set of class-method
    # definitions. Done here (post-merge, pre-dedup) because it needs every file's
    # methods at once, and because re-pointing can create duplicate edges (e.g.
    # `a.foo()` and `b.foo()` both -> the real `foo`) that the dedup below merges.
    all_edges = _resolve_method_dispatch(all_nodes, all_edges)

    # A Python value reference is kept only where it ends at a function that
    # is not a method. The resolver names an id, not a kind: the name may be
    # a class, a method, or a name its module does not define. An edge to any
    # of those would list a caller that is none, or invent a node. A value
    # use that is dropped leaves nothing: references are not in the health
    # ratio, so there is no denominator to keep it in. Nor is one kept to a
    # function whose module binds its name again: inside that module the
    # resolver already reads the name as a value, and an importer of it gets
    # the same value.
    functions = {
        n.get("id") for n in all_nodes
        if n.get("kind") == "function" and not n.get("is_method") and not n.get("_rebound")
    }
    # Taken off a copy: an extraction read again from the cache keeps its mark.
    all_nodes = [
        {k: v for k, v in n.items() if k != "_rebound"} if "_rebound" in n else n
        for n in all_nodes
    ]
    all_edges = [
        e for e in all_edges
        if e.get("confidence") != PY_VALUE_REFERENCE or e.get("target") in functions
    ]

    all_nodes.sort(key=lambda n: (n.get("id", ""), n.get("source_file", "")))
    seen_nodes: set[str] = set()
    for n in all_nodes:
        if n["id"] not in seen_nodes:
            merged.nodes.append(n)
            seen_nodes.add(n["id"])

    all_edges.sort(
        key=lambda e: (
            e.get("source", ""),
            e.get("target", ""),
            e.get("relation", ""),
            e.get("source_file", ""),
            _location_order(e.get("source_location")),
        )
    )
    # Duplicate (source, target, relation) triples collapse to one edge, but the
    # duplicate's weight is folded into the survivor rather than discarded — two
    # distinct call sites reaching the same target (e.g. `tdd.auto_resolve_tdd(...)`
    # and an aliased `art(...)` both binding to the same def) is a real multiplicity
    # signal, not noise, and dropping it silently understated call weight for every
    # language before this fix.
    #
    # The survivor is a COPY: these dicts may be an extraction read again from
    # the cache, and a survivor changed in place would gather its weight and its
    # sites again on every build. A call or reference keeps the line of every
    # site it folds (#182), so an answer can say where each one is.
    seen_edges: dict[tuple[str, str, str], dict[str, Any]] = {}
    site_lines: dict[tuple[str, str, str], set[int]] = {}
    for e in all_edges:
        key = (e["source"], e["target"], e["relation"])
        survivor = seen_edges.get(key)
        if survivor is None:
            survivor = seen_edges[key] = dict(e)
            merged.edges.append(survivor)
        else:
            survivor["weight"] = survivor.get("weight", 1.0) + e.get("weight", 1.0)
        line = _location_order(e.get("source_location"))[0]
        if e["relation"] in _SITE_RELATIONS and line != sys.maxsize:
            site_lines.setdefault(key, set()).add(line)
    for key, lines in site_lines.items():
        ordered = sorted(lines)
        seen_edges[key]["sites"] = ordered[:SITES_CAP]
        if len(ordered) > SITES_CAP:
            seen_edges[key]["sites_total"] = len(ordered)
    return merged







