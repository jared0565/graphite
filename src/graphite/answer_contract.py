"""Answer-scoped confidence contract (spec 2026-07-26).

Every canonical graph answer carries an `answer` block: the relations the
verb walked, the languages in scope, per-relation per-language health
cells, a derived grade, applicable caveat codes, and — when the primary
result is empty — what the emptiness means.

Fail-open: build_answer_block returns None on any internal failure and
callers omit the key; the block may be dropped, never wrong.
"""
from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any, Iterable, Sequence

import networkx as nx

from .graph import relation_attrs
from .health import RESOLUTION_HEALTHY_RATIO, _edge_language, is_placeholder, resolution_health

ANSWER_SCHEMA = 1

GRADE_DECISION = "decision_grade"
GRADE_ADVISORY = "advisory"
GRADE_INCONCLUSIVE = "inconclusive"

CASE_AMBIGUOUS_CODE = "target-resolved-to-another-spelling"

#: Why an empty answer under that caveat is not proof. Leads the listing line.
CASE_AMBIGUOUS_REASON = (
    "the name matched more than one spelling and this answer is for one not "
    "spelled as typed (ask again by node id)"
)

UNRESOLVED_IMPORT_CODE = "python-import-unresolved-in-repo"

#: Why an empty answer under that caveat is not proof.
UNRESOLVED_IMPORT_REASON = (
    "a Python import that may be of this file is bound to no file (no stated "
    "import root reaches it)"
)


INDIRECT_INVOCATION_CODE = "python-indirect-invocation-unmodelled"

UNRESOLVED_ASSET_CODE = "html-asset-reference-unresolved"

#: Why an empty answer under that caveat is not proof.
UNRESOLVED_ASSET_REASON = (
    "an HTML page names a script or stylesheet of this file's name by a path "
    "that is bound to no single file"
)


def unresolved_asset_touches(g: nx.DiGraph, targets: Iterable[str | None]) -> bool:
    """Does an HTML page load, by a path bound to no file, something named like a target's file?

    A `<script src>` or stylesheet `<link href>` that could be local but names
    no single file makes no edge; the page's node keeps the path's last segment
    (`unresolved_assets`). The name is all that is known of what the tag meant,
    so a target file of that name may be what the page loads.
    """
    names = set()
    for target in targets:
        if target is None or target not in g:
            continue
        source_file = g.nodes[target].get("source_file")
        if isinstance(source_file, str) and source_file:
            names.add(PurePosixPath(source_file).name)
    if not names:
        return False
    for _node, data in g.nodes(data=True):
        unresolved = data.get("unresolved_assets")
        if isinstance(unresolved, (list, tuple)) and names.intersection(unresolved):
            return True
    return False


def _module_runs(source_file: str) -> set[str]:
    """Every dotted name `source_file`, or a package above it, could be imported as.

    The root an unresolved import is looked up from is not known, so any
    directory may be it: `a/b/c.py` is `c`, `b.c` or `a.b.c`, and an import of
    `b` or `a.b` runs a package it sits in. An over-approximation on purpose;
    what it costs is an `advisory` where `decision_grade` was earned.
    """
    parts = list(PurePosixPath(source_file).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return {
        ".".join(parts[start:end])
        for start in range(len(parts))
        for end in range(start + 1, len(parts) + 1)
    }


def unresolved_import_touches(g: nx.DiGraph, targets: Iterable[str | None]) -> bool:
    """Is an unresolved in-repo Python import written in, or possibly of, a target's file?

    Such an import (`unresolved_module` on the edge) is one the extractor could
    not bind though a file of the repository answers to its name. An answer
    about a file it is written in is missing that dependency and the calls
    through it; an answer about a file it may name is missing that importer
    and its callers.
    """
    files = set()
    for target in targets:
        if target is None or target not in g:
            continue
        source_file = g.nodes[target].get("source_file")
        if isinstance(source_file, str) and _edge_language(source_file) == "python":
            files.add(source_file)
    if not files:
        return False
    runs: set[str] = set()
    for source_file in files:
        runs |= _module_runs(source_file)
    for _u, v, data in g.edges(data=True):
        # The import's own attributes: merged under a `calls` on the same pair,
        # the top-level ones are the call's (#182).
        own = relation_attrs(data, "imports")
        module = own.get("unresolved_module")
        if not isinstance(module, str) or not module or not is_placeholder(g.nodes[v]):
            continue
        if own.get("source_file") in files:
            return True
        segments = module.split(".")
        if any(".".join(segments[:end]) in runs for end in range(1, len(segments) + 1)):
            return True
    return False


# Confirmed blindspot classes. Process rule (spec §5): a confirmed class
# gets an entry the day it is confirmed, decoupled from its fix; fixed
# classes get retired_by and are never emitted again.
CAVEAT_REGISTRY: tuple[dict[str, Any], ...] = (
    {
        "code": UNRESOLVED_IMPORT_CODE,
        "relations": ("calls", "imports"),
        "languages": ("python",),
        "summary": (
            "a Python import names a module of this repository that no stated import "
            "root reaches (not the repository root, src/, a nested project file, or "
            "pytest's pythonpath), so it is bound to no file: this answer may be missing "
            "that importer and every call made through it -- confirm with grep"
        ),
        "since": "2026-12-04",
        # Channel rounds 344 and 349. An absolute import that did not resolve
        # under the repository root or `src/` was tagged EXTERNAL_IMPORT, and
        # calls through it EXTERNAL_CALL, so both left the denominator: a
        # package beside its own setup.py one directory down read imports
        # `total 15, bound 15, ratio 1.0, external 2466`, and `imported-by` on
        # a module with two importers answered 0 at decision_grade.
        #
        # Stated roots now bind. What is left is a root nothing states (a
        # script's own directory, a path entry set at run time), and that
        # import is kept as a counted miss. One miss among a thousand imports
        # does not move a ratio past the threshold -- measured on graphite
        # itself, 1 in 1031 -- so the ratio cannot be what guards the answer.
        #
        # CONDITIONAL, and exact rather than a census: emitted only where such
        # an import is written in the target's own file, or names a module
        # path that the target's file could be imported under. `build_answer_block`
        # emits it on the flag alone, as it does the entry below, so the grade
        # is never capped with no caveat to say why.
        "only_when_import_unresolved": True,
    },
    {
        "code": UNRESOLVED_ASSET_CODE,
        "relations": ("calls", "imports"),
        "languages": ("python", "typescript", "javascript", "go", "rust"),
        "summary": (
            "an HTML page loads a script or stylesheet with this file's name by a path "
            "that names no single file of the repository (a root-absolute path more than "
            "one folder answers to, or a file that is not where the path says), so that "
            "page is not linked to this file and may be missing from this answer -- "
            "confirm with grep for the file name in the HTML"
        ),
        "since": "2026-12-05",
        # Channel round 355. `<script src>` and `<link rel="stylesheet" href>`
        # made no edge, so `impact` on a browser script answered "none found"
        # with limits that named require() and dynamic import only. A tag that
        # names exactly one file is now an `imports` edge from the page.
        #
        # What is left is a tag that names none or several. It makes no edge
        # and is in no ratio, so the ratio cannot guard the answer: the page
        # keeps the path's last segment and this entry reads it.
        #
        # CONDITIONAL, and exact rather than a census: emitted only where a
        # target's own file name is one a page failed to bind. About the
        # target's file, so `build_answer_block` emits it on the flag alone.
        "only_when_asset_unresolved": True,
    },
    {
        "code": CASE_AMBIGUOUS_CODE,
        "relations": ("calls", "imports"),
        "languages": ("python", "typescript", "javascript", "go", "rust"),
        "summary": (
            "the name matched definitions in more than one spelling and the one chosen "
            "is not spelled as typed, so this answer may be about a different symbol -- "
            "see `alternates` in the resolution, or ask again by node id"
        ),
        "since": "2026-10-10",
        # Channel round 317. Matching ignores case, so `Verdict` and `verdict`
        # are both hits for either spelling and path depth and scope choose
        # between them; exact case only breaks what is still tied. The answer
        # was graded like any other, the other spelling visible only in
        # `alternates`, which a reader gating on the grade does not consult.
        #
        # Ranking exact case FIRST was measured and not taken. On Django 5.2.7
        # it ends all 128 of 330 exact-case queries answered about another
        # spelling, and moves 78 of 163 all-lowercase queries to a different
        # node, 20 of them from one test definition to another. Lowercase is
        # what people type; this entry costs those queries nothing they had.
        #
        # CONDITIONAL, like `python-callback-registration`, and for its reason:
        # emitted only where the matcher made that pick, which is 2 of 10 such
        # queries on graphite and 128 of 330 on Django. First in the tuple so it
        # leads `known limits:`, where the scope disclosures would bury it.
        #
        # Its scope is every relation and language because it describes how the
        # TARGET was chosen, not what a relation can see; `build_answer_block`
        # emits it on the flag alone.
        "only_when_case_ambiguous": True,
    },
    {
        "code": "python-dynamic-dispatch",
        "relations": ("calls",),
        "languages": ("python",),
        "summary": "dynamically dispatched calls (getattr, decorator rebinding) are not modeled",
        "since": "2026-07-26",
    },
    {
        "code": "python-callback-registration",
        "relations": ("calls",),
        "languages": ("python",),
        "summary": (
            "a function passed as a VALUE to a registrar (threading.Timer, atexit.register, "
            "Thread(target=), signal.signal) produces no call edge, so an empty callers "
            "result may be wrong -- confirm with grep before treating it as dead"
        ),
        "since": "2026-08-06",
        # Retired by #182: bare-name registrations (`Timer(5, f)`,
        # `atexit.register(f)`, `Thread(target=f)`) are `references` edges
        # since 1.10.0, so the summary is no longer true. A published code's
        # meaning never changes, so the residual has a code of its own:
        # `python-indirect-invocation-unmodelled`, below.
        "retired_by": "2026-12-08",
        # The first CONDITIONAL caveat. Every other entry is a scope
        # disclosure -- true of the relation x language, regardless of what
        # this particular answer found -- which means it cannot discriminate a
        # sound answer from an unsound one. aramid measured
        # `python-dynamic-dispatch` byte-identical across six `callers`
        # queries, five with non-zero counts (round 55). An always-on caveat
        # trains readers to ignore caveats, so a hedge that is meant to be
        # ACTED on has to be absent when it does not apply.
        "only_when_empty": True,
    },
    {
        "code": INDIRECT_INVOCATION_CODE,
        "relations": ("calls",),
        "languages": ("python",),
        "summary": (
            "this function may be invoked in ways that make no edge -- a decorator that "
            "registers it, a `self.method` value, a value use that could not be bound, "
            "`getattr` or a dynamic import -- so its callers may be missing from this "
            "answer; see `unmodelled_invocations` and confirm with grep"
        ),
        "since": "2026-12-08",
        # #182, the successor of `python-callback-registration`. CONDITIONAL:
        # emitted on an EMPTY answer, where these are the likely reasons for
        # "none", AND on a `callers` answer about a function the extractor
        # marked `unmodelled_invocation` (a registering decorator, a method
        # handed on as `self.X`, a value use it refused), where the list may
        # be short however healthy its cells. The counts per reason are in
        # `answer.unmodelled_invocations`, so this summary stays fixed.
        #
        # A blind spot, not a disclosure: what it describes is missing, so
        # `graphite debt` lists it. It does not cap a non-empty answer; the
        # empty-answer `advisory` cap of `NON_DETECTION_RELATIONS` stays.
        "only_when_indirect_invocation": True,
    },
    {
        "code": "python-value-reference",
        "relations": ("calls",),
        "languages": ("python",),
        "summary": (
            "some of these rows pass the function as a VALUE (an argument, an assignment, "
            "a return or a container element) instead of calling it -- see `via` on each "
            "row; it runs wherever that value is later invoked, which may not be the "
            "listed function"
        ),
        "since": "2026-12-04",
        # Channel rounds 303 and 362. A function passed as a value made no
        # edge, so `callers` listed the direct calls alone and a non-empty
        # list at decision_grade read as complete: four `functools.partial`
        # sites missing in one repository, every MCP handler in another. The
        # value use is now a `references` edge and a row of the answer.
        #
        # CONDITIONAL: emitted only where the answer holds such a row
        # (`answer.value_references`, counted over every row and not the
        # `max_results` slice), or where the count could not be taken.
        #
        # A DISCLOSURE, not a blind spot: the rows it describes are correct.
        # The grade is not capped for it, since that would grade the more
        # complete answer below one whose value uses went undetected, and
        # `graphite debt` does not list it, since nothing is owed.
        "kind": "disclosure",
        "only_when_value_reference": True,
    },
    {
        "code": "python-nested-name-shared-id",
        "relations": ("calls",),
        "languages": ("python",),
        "summary": (
            "nested functions and methods share one node per file and short name, so a "
            "call to or from one may be attributed to another definition of the same name"
        ),
        "since": "2026-10-04",
        "retired_by": "2026-10-05",
        # #70. Every Python def and class gets `_make_id(file_id, name)` at
        # every depth, so same-named nested helpers, methods of different
        # classes, or a method and a module function are ONE node, and the
        # first one walked keeps it. Measured with the real extractor against
        # CPython `symtable`: 115 bare-name calls on graphite's own code (27 on
        # Django 5.2.7) bound to a different same-named definition, and 1,345
        # call sites (6,614) credited to the wrong CALLER. A scope disclosure,
        # not a conditional one: the merge happens at extraction, so no answer
        # can tell whether it is affected. Retires with the scope-identity
        # release (docs/superpowers/specs/2026-10-04-python-scope-identity-design.md).
        # RETIRED by the phase 1 scope-identity engine: measured 0 wrong-target
        # bare-name calls on graphite and on Django 5.2.7 (scripts/pyscopeoracle.py).
    },
    {
        "code": "python-bare-call-ignores-scope",
        "relations": ("calls",),
        "languages": ("python",),
        "summary": (
            "a bare call through a local binding (a parameter, an assignment) or inside a "
            "method body may be bound to a same-named module function or sibling method"
        ),
        "since": "2026-10-04",
        "retired_by": "2026-10-05",
        # #71. Bare-name resolution reads file-wide maps and same-file ids with
        # no view of local bindings: `def route_c(generate): generate()` is
        # recorded as a call to the module's `generate`, and a bare `run()` in
        # a method body as a call to the sibling method `run`, which Python
        # never resolves to. Measured: 3 sites on graphite, 49 on Django, all
        # wrong callers at decision_grade. Same retirement as the entry above.
        # RETIRED by the phase 1 scope-identity engine: measured 0 wrong-target
        # bare-name calls on graphite and on Django 5.2.7 (scripts/pyscopeoracle.py).
    },
    {
        "code": "python-member-call-over-dispatch-cap",
        "relations": ("calls",),
        "languages": ("python",),
        "summary": (
            "a member call (obj.m(), self.m(), super().m()) whose method name has more than "
            "3 definitions in the caller's file and the files it imports gets no edge, so a "
            "callers or impact result on a method may be missing real callers"
        ),
        "since": "2026-10-05",
        # #73. `_resolve_method_dispatch` is name-based; over
        # `_MAX_METHOD_DISPATCH_CANDIDATES` it keeps an edge only when the
        # placeholder is a real node or the call is EXTERNAL_CALL, so the site
        # leaves the graph AND the denominator. Unchanged by phase 1, but phase 1
        # gave every method its own node: same-named methods in one file used to
        # be one candidate. Measured against 1.1.1: over-cap sites 210 -> 436
        # (graphite), 2,889 -> 3,817 (Django 5.2.7); Django lost 1,372 member
        # edges, 743 of them `super().m()` and 259 `self.m()`. Symbol-level
        # `impact` lost a likely test for 8 of 1,803 definitions (graphite) and
        # 236 of 8,439 (Django); file-level `impact` was unchanged for every
        # file. A scope disclosure: the harm is in NON-EMPTY answers. The cap is
        # language-agnostic, but only Python was measured.
        #
        # #73 made `self.`/`super()` dispatch class-aware, and this entry does
        # NOT retire with it: such a call is bound by class only where the
        # classes that were read state which method runs. Behind a base that
        # could not be read (an attribute such as `models.Model`, a re-export,
        # a builtin), and under a decorated class, a metaclass, an
        # `__init_subclass__` or a class whose name is bound twice, it is
        # still bound by name, cap and all. So is every other receiver.
    },
    {
        "code": "python-member-call-bound-by-name",
        "relations": ("calls",),
        "languages": ("python",),
        "summary": (
            "a member call (obj.m()) is bound by the NAME m unless the source states what "
            "obj is: to every method named m (up to 3) in the caller's file and the files "
            "it imports, so a callers or impact result on a method may list callers of a "
            "same-named method of another class"
        ),
        "since": "2026-10-13",
        # #79. The under-cap half of `_resolve_method_dispatch`; the entry above
        # is the over-cap half. A by-name edge counts as bound, so the ratio
        # rises with every one and cannot see any.
        #
        # A STATED receiver no longer comes here. A class called to build the
        # object, the class itself, and a local bound only from such a call are
        # bound to that class's own method; a literal, the result of a builtin
        # that returns a builtin type, and a local bound only from those get no
        # edge. `self.m()` and `super().m()` are bound along the bases of the
        # class they are written in, where the classes that were read state
        # which method runs (#73). What is left is what the source does not
        # state: a parameter, an attribute, the result of any other call, a
        # method the stated class inherits, and a `self` or `super()` call
        # whose classes do not state the method (a base that could not be
        # read, a decorated class, a metaclass).
        #
        # A scope disclosure, like the entry above and for its reason: the harm
        # is a caller that is not one, in a NON-EMPTY answer. It is on every
        # Python `calls` answer because an edge does not record how it was
        # bound, so no answer can tell whether it holds one.
    },
    {
        "code": "python-self-call-bound-for-enclosing-class",
        "relations": ("calls",),
        "languages": ("python",),
        "summary": (
            "self.m() and super().m() are bound to the method that runs for an object of "
            "the class they are written in: an override of m in a subclass, and what "
            "super() reaches when a subclass adds another base, are not listed, so a "
            "callers or impact result on such a method may be missing a real caller"
        ),
        "since": "2026-10-13",
        # #73. `_resolve_method_dispatch` binds a `self.` or `super().` call to
        # the method that is first, for the name, in the linearisation of the
        # class the call is written in. That is what runs for an object of
        # exactly that class. For an object of a subclass Python may run
        # something else: an override below the class, or, through `super()`,
        # a sibling the subclass put into the chain. Neither is followed.
        #
        # A scope disclosure: the harm is a MISSING caller in a non-empty
        # answer, which no ratio can see. Before this entry the same calls were
        # bound by name, which listed an override only where its file happened
        # to be in the caller's reach, beside methods of unrelated classes.
        # Narrows if the binding is ever extended down to subclasses.
    },
    {
        "code": "ts-external-calls-unclassified",
        "relations": ("calls",),
        "languages": ("typescript", "javascript"),
        "summary": "calls to external-package symbols, runtime globals, and destructured locals count as unbound",
        "since": "2026-07-26",
        "retired_by": "2026-07-27",
    },
    {
        "code": "ts-destructured-locals-unbound",
        "relations": ("calls",),
        "languages": ("typescript", "javascript"),
        "summary": "calls through destructured local bindings (const { f } = require(...)) count as unbound",
        "since": "2026-07-27",
        # Fixed by #49: a literal `require()` now binds its destructured names
        # to the exporting file's definitions, measured in both JavaScript and
        # TypeScript. The summary keeps its published wording -- a published
        # code's meaning never changes.
        "retired_by": "2026-08-10",
    },
    {
        "code": "js-require-emits-no-import-edge",
        "relations": ("imports",),
        "languages": ("javascript", "typescript"),
        "summary": (
            "a CommonJS require() is a call expression, not an import statement, so it "
            "emits NO import edge at all -- an empty imported-by or depends-on result "
            "may be wrong, and the imports ratio cannot see the omission"
        ),
        "since": "2026-08-10",
        # Declared the day it was measured, decoupled from the fix. This is the
        # first entry whose relation is `imports`, and it is why `imports`
        # joined NON_DETECTION_RELATIONS: a two-file fixture requiring one
        # module TWICE produced exactly one import edge (the unrelated ESM
        # one), a 1.0 imports ratio, and an empty `imported-by` at
        # decision_grade. A missing SITE cannot lower a ratio computed over
        # sites, so the metric graded its own blind spot healthy.
        #
        # Fixed by #49 for a LITERAL require, which is what this code names.
        # The non-detection class it created is narrowed, not gone -- see
        # `js-dynamic-module-load-unmodelled`, which is why `imports` stays in
        # NON_DETECTION_RELATIONS for these languages.
        "retired_by": "2026-08-10",
    },
    {
        "code": "js-module-object-calls-unbound",
        "relations": ("calls",),
        "languages": ("javascript", "typescript"),
        "summary": (
            "calls through a module object (const m = require('./x'); m.f(), or "
            "import * as ns from './x'; ns.f()) are not bound to the target"
        ),
        "since": "2026-08-10",
        # Distinct from `ts-destructured-locals-unbound`, which covers only
        # `const { f } = require(...)`. A published code's meaning never
        # changes, so the member-access shape gets its own entry rather than a
        # widened summary on that one. Python already binds this shape via
        # its alias bindings (extract/ast.py); JavaScript has no equivalent.
        #
        # Fixed by #49, which gave JavaScript that equivalent: `_ImportBindings
        # .namespaces` maps a whole-module local to its file, and `_resolve_call`
        # turns `m.f()` into that file's `f`. Measured on all four shapes in
        # both JavaScript and TypeScript; the fixture's placeholder share fell
        # 0.143 -> 0.077 as the `m.f` phantoms stopped being invented.
        "retired_by": "2026-08-10",
    },
    {
        "code": "js-shadowed-module-local-unbound",
        "relations": ("calls",),
        "languages": ("javascript", "typescript"),
        "summary": (
            "when a name bound by require() is also bound elsewhere in the same file "
            "(an inner declaration, a parameter), calls through it are left unbound "
            "rather than risk claiming the module's definition"
        ),
        "since": "2026-08-10",
        # The residue of `js-module-object-calls-unbound`, and the reason that
        # retirement is honest rather than tidy. #49's binding maps are
        # FILE-level while calls are walked per scope, so a rebound name cannot
        # be told from the module binding at resolution time. The guard
        # (`_rebound_local_names`) distrusts any name bound twice, which fails
        # CLOSED -- it gives up an edge instead of inventing one, because a
        # wrong caller in `callers f` is worse than a missing one.
        #
        # Measured: a file with `const m = require('./mod')` and an inner
        # `const m = {...}` loses binding for every `m.x()` in it, which is
        # exactly the pre-#49 behaviour for that file and no worse. Retires
        # when scope-aware resolution replaces the blunt count.
    },
    {
        "code": "js-dynamic-module-load-unmodelled",
        "relations": ("calls", "imports"),
        "languages": ("javascript", "typescript"),
        "summary": (
            "a dynamic module load -- require(expr) with a non-literal argument, or an "
            "import() expression -- emits no import edge and binds no callable name, so "
            "an empty imported-by or callers result may be wrong"
        ),
        "since": "2026-08-10",
        # The narrowed successor to `js-require-emits-no-import-edge`. #49 fixed
        # the LITERAL form; this is the residue, and it is why `imports` stays
        # in NON_DETECTION_RELATIONS for these languages. Measured the same day
        # on a file containing `require(name)` and `await import('./mod')`:
        # neither produced an import edge. Note the second still has a string
        # literal -- what defeats it is `import()` being an expression rather
        # than an import statement, so "literal argument" is not the test.
        #
        # Retiring the predecessor without this entry would have removed the
        # honest grade from a class of absence that is still not proof: the
        # concern was mostly gone, not gone.
    },
    {
        "code": "calls-unattributable-receiver-false-external",
        "relations": ("calls",),
        "languages": ("typescript", "javascript", "python"),
        "summary": "a call whose receiver is not a simple identifier is classified by its bare method name and may be wrongly excluded from the ratio as external",
        "since": "2026-07-27",
        # Fixed by #14: an unattributable receiver is no longer classified at
        # all, so it can no longer be excused from the ratio. The entry keeps
        # its original summary -- a published code's meaning never changes.
        "retired_by": "2026-07-27",
    },
)


#: Relations where a real edge can be MISSING ENTIRELY rather than merely
#: unresolved, so an empty answer cannot be a trustworthy absence.
#:
#: `resolution_health` is a RESOLUTION metric, not a COVERAGE one: it measures
#: how many detected sites bound to a target. An invocation that produces no
#: site at all -- a function passed as a value to `threading.Timer`,
#: `atexit.register`, `Thread(target=)` -- never enters `total`, so it cannot
#: lower the ratio. A perfect 1.0 is therefore compatible with an entire class
#: of invocation being unmodelled, and grading an empty answer `decision_grade`
#: on the strength of that ratio reads the denominator as if it excluded
#: nothing. Measured: a file with two ordinary calls and two callback
#: registrations scored `total 2, bound 2, ratio 1.0` while `callers` on both
#: registered functions returned 0 at decision_grade (aramid, round 55).
#:
#: `imports` USED to be excluded here, on the reasoning that "an import is a
#: syntactic construct that extraction either sees or does not". CommonJS
#: falsifies that: `require('./mod')` is a call expression, so the import
#: extractor never sees it and no candidate edge is emitted. Measured on a
#: two-file fixture where `consumer.js` requires `./mod` TWICE -- the graph held
#: exactly one import edge (the unrelated ESM one), the imports cell read
#: `total 1, bound 1, ratio 1.0`, and `imported-by src/mod.js` answered nothing
#: at decision_grade. The rule that governed this entry was "add a relation only
#: with a measured non-detection case, not on suspicion", and that is now met.
#:
#: Scoped BY LANGUAGE rather than added outright. `None` means every language;
#: a frozenset restricts it. Rust `use` and Go imports have no dynamic form
#: graphite models, so their absences are still evidence and must not be
#: downgraded to buy a fix for JavaScript.
NON_DETECTION_RELATIONS: dict[str, frozenset[str] | None] = {
    "calls": None,
    "imports": frozenset({"javascript", "typescript"}),
}

#: Why an absence in this relation is not proof, by relation and then by
#: language (`"*"` for any language not named). Reaches the human listing, so
#: it names the construct a reader can go and grep for. Python's names what is
#: still unmodelled since bare-name registration became an edge (#182); the
#: `"*"` wording is the published shape of round 55 and stays as it is.
NON_DETECTION_REASONS: dict[str, dict[str, str]] = {
    "calls": {
        "*": "a callback-registered caller emits no edge",
        "python": (
            "a caller that invokes it indirectly (a decorator registration, a "
            "`self.method` value, `getattr`, a dynamic import) emits no edge"
        ),
    },
    "imports": {"*": "a dynamic `require(expr)` or `import()` emits no import edge"},
}


def non_detection_reasons(relation: str, languages: Iterable[str]) -> list[str]:
    """The distinct reasons an absence in `relation` is not proof, for these languages."""
    by_language = NON_DETECTION_REASONS[relation]
    reasons: list[str] = []
    for language in sorted(set(languages)) or ["*"]:
        reason = by_language.get(language, by_language["*"])
        if reason not in reasons:
            reasons.append(reason)
    return reasons


def non_detecting_relations(
    relations: Iterable[str], languages: Iterable[str]
) -> list[str]:
    """Relations whose absence cannot be trusted for these languages."""
    language_set = set(languages)
    return sorted(
        relation
        for relation in set(relations)
        if relation in NON_DETECTION_RELATIONS
        and (
            (scope := NON_DETECTION_RELATIONS[relation]) is None
            or language_set & scope
        )
    )


def active_caveats() -> list[dict[str, Any]]:
    """Registry entries that are live (no retired_by), full published shape."""
    return [dict(e) for e in CAVEAT_REGISTRY if not e.get("retired_by")]


INCONCLUSIVE_EMPTY = "none found — INCONCLUSIVE: treat as unverified and confirm with grep"

#: Empty listing under a HEALTHY answer whose absence still cannot be trusted:
#: the cells are measured and fine, but the relation has a known non-detection
#: class (see NON_DETECTION_RELATIONS), so "none" may simply be unmodelled.
#:
#: Distinct wording from INCONCLUSIVE_EMPTY on purpose -- the two say different
#: things and collapsing them would misreport a good measurement as a failed
#: one. Distinct from a bare "none found" for the reason round 55 exists: a
#: grade the human line does not echo is a hedge the reader never sees.
def unverified_empty(reason: str) -> str:
    """The UNVERIFIED listing line for one non-detection reason."""
    return (
        f"none found — UNVERIFIED: {reason}, "
        "so this absence is not proof; confirm with grep"
    )


#: The `calls` wording, kept as a module constant because it is the published
#: shape round 55 introduced and is asserted verbatim.
UNVERIFIED_EMPTY = unverified_empty(NON_DETECTION_REASONS["calls"]["*"])


def is_degraded(block: dict[str, Any] | None) -> bool:
    """True when any scoped health cell in an answer block is below threshold."""
    if not block:
        return False
    return any(
        not cell.get("healthy", True)
        for langs in block.get("health", {}).values()
        for cell in langs.values()
    )


def is_unmeasured(block: dict[str, Any] | None) -> bool:
    """True when an answer block exists but carries no scoped health cells.

    Distinct from a fail-open `None`: the block was built, but nothing was
    measured for the relations x languages the answer used. An empty listing
    under it is unverified, not a trustworthy absence (#12). A `None` block is
    the fail-open path and stays permissive.
    """
    if not block:
        return False
    return not any(langs for langs in (block.get("health") or {}).values())


def is_case_ambiguous(block: dict[str, Any] | None) -> bool:
    """True when the answer is about a node not spelled as the name was typed.

    Read from the caveat rather than a field of its own: the caveat is the
    published statement, so the printed line and the JSON cannot disagree.
    """
    if not block:
        return False
    return any(c.get("code") == CASE_AMBIGUOUS_CODE for c in block.get("caveats") or ())


def has_unresolved_import(block: dict[str, Any] | None) -> bool:
    """True when the answer is about a file an unresolved in-repo import touches."""
    if not block:
        return False
    return any(c.get("code") == UNRESOLVED_IMPORT_CODE for c in block.get("caveats") or ())


def has_unresolved_asset(block: dict[str, Any] | None) -> bool:
    """True when the answer is about a file an unbound HTML script or stylesheet tag may name."""
    if not block:
        return False
    return any(c.get("code") == UNRESOLVED_ASSET_CODE for c in block.get("caveats") or ())


def empty_marker(block: dict[str, Any] | None) -> str:
    """Empty-listing text for an answer surface, scoped to the answer's grade.

    A degraded-and-empty listing is `inconclusive` by this contract's own
    definition, even when the answer as a whole graded `advisory` because its
    other half was non-empty. See spec §5. An unmeasured block gets the same
    treatment: zero cells is zero evidence, so a bare "none found" would claim
    an absence nothing verified.
    """
    if is_degraded(block) or is_unmeasured(block):
        return INCONCLUSIVE_EMPTY
    # Healthy cells, but the grade says the absence is not evidence. Echo that
    # in the human line: a machine-readable grade the printed listing
    # contradicts is exactly the hedge a reader misses (round 55).
    if block and block.get("grade") == GRADE_ADVISORY:
        # Name the construct that went undetected, not just "unverified" -- the
        # reader's next action is a grep, and which one depends on whether the
        # missing edge is a callback registration or a `require()`.
        languages = block.get("languages", ())
        triggered = non_detecting_relations(block.get("relations", ()), languages)
        reasons: list[str] = []
        for relation in triggered:
            for reason in non_detection_reasons(relation, languages):
                if reason not in reasons:
                    reasons.append(reason)
        # The pick leads: an answer for another symbol is the likelier cause of
        # "none", and it is the only cause where the relation has no
        # non-detection class (`imported-by` on Python).
        if has_unresolved_asset(block):
            reasons.insert(0, UNRESOLVED_ASSET_REASON)
        if has_unresolved_import(block):
            reasons.insert(0, UNRESOLVED_IMPORT_REASON)
        if is_case_ambiguous(block):
            reasons.insert(0, CASE_AMBIGUOUS_REASON)
        if reasons:
            return unverified_empty(" and ".join(reasons))
        return UNVERIFIED_EMPTY
    return "none found"


def languages_for_nodes(g: nx.DiGraph, node_ids: Iterable[str]) -> list[str]:
    """Sorted unique languages of the nodes' source files ('other' dropped)."""
    langs: set[str] = set()
    for node_id in node_ids:
        if node_id is None or node_id not in g:
            continue
        language = _edge_language(g.nodes[node_id].get("source_file"))
        if language != "other":
            langs.add(language)
    return sorted(langs)


def build_answer_block(
    g: nx.DiGraph,
    *,
    relations: Sequence[str],
    languages: Sequence[str] | None,
    total: int,
    empty_meaning: str | None = None,
    case_ambiguous: bool = False,
    targets: Iterable[str | None] = (),
    counts_value_references: bool = False,
    value_references: int | None = None,
    counts_unmodelled_invocations: bool = False,
    unmodelled_invocations: dict[str, int] | None = None,
) -> dict[str, Any] | None:
    """The `answer` block for one graph answer, or None (fail-open).

    ``counts_unmodelled_invocations`` says the verb's answer is about who
    invokes its target (`callers`), and ``unmodelled_invocations`` how many of
    the targets carry each `unmodelled_invocation` reason: None where it could
    not be counted. A Python answer with any, or not counted, carries the
    counts and `python-indirect-invocation-unmodelled`; so does every EMPTY
    Python answer over `calls`, counted or not (#182).

    ``counts_value_references`` says the verb lists call/reference rows, and
    ``value_references`` how many of them are Python value references: None
    where the count could not be taken or was not given. The block then carries the count, and
    the `python-value-reference` caveat where it is not 0. Not counted is
    disclosed like a positive count, since saying nothing would read as none.

    ``targets`` are the nodes the answer is about. Where an unresolved
    in-repo Python import is written in, or may be of, one of their files
    (`unresolved_import_touches`), the answer cannot grade `decision_grade`,
    empty or not: an importer, and the calls through it, are bound to nothing.

    ``case_ambiguous`` says a target was resolved to a node not spelled as
    typed while another spelling matched (`NodeMatch.case_ambiguous`). The
    cells then measure the right graph for what may be the wrong symbol, so
    the answer cannot grade `decision_grade`, empty or not.

    ``languages=None`` means "no filter, grade against every language in the
    graph" -- distinct from ``languages=()``/``[]``, which means the caller
    computed the matched nodes' languages and found none apply (e.g. the
    matched nodes are markdown/config files, not code). The two must not
    collapse to the same branch: no real caller passes ``None`` today (every
    call site derives its filter from the matched nodes via
    ``languages_for_nodes``), so treating an empty list as "no filter" meant
    a query about a non-code file silently graded against the WHOLE graph's
    unrelated-language health instead of having nothing to grade at all
    (found via operation-firewall dogfooding, 2026-07-31: a `README.md`
    query inherited Rust's and Python's degraded health and came back
    inconclusive, polluting the incident ledger over a file that structurally
    has no calls or imports). When no language applies, there is nothing to
    grade -- return None (fail-open), the same as the no-relations case just
    above, rather than a spuriously degraded or inconclusive block.
    """
    try:
        if not relations:
            return None
        if languages is not None and not languages:
            return None
        health = resolution_health(g)
        by_language = health.get("by_language") or {}
        threshold = health.get("threshold", RESOLUTION_HEALTHY_RATIO)
        langs = sorted(languages) if languages is not None else sorted(by_language)
        cells: dict[str, dict[str, dict[str, Any]]] = {}
        degraded = False
        for relation in relations:
            for language in langs:
                cell = (by_language.get(language) or {}).get(relation)
                if not cell or cell.get("ratio") is None:
                    continue
                healthy = cell["ratio"] >= threshold
                degraded = degraded or not healthy
                cells.setdefault(relation, {})[language] = {**cell, "healthy": healthy}
        empty = total == 0
        relation_set = set(relations)
        language_set = set(langs)
        # No cells at all means nothing was measured for the relations x
        # languages this answer actually used. That is not evidence of health;
        # it is the absence of evidence, so it cannot grade decision_grade (#12).
        unmeasured = not cells
        # An empty answer over a relation with a known non-detection class is
        # NOT a trustworthy absence, however healthy the ratio -- the ratio is
        # blind to the edges that were never emitted. See
        # NON_DETECTION_RELATIONS. Advisory rather than inconclusive on
        # purpose: the health genuinely IS good, so calling it inconclusive
        # would misreport a measurement. What is unsupported is the absence,
        # and `advisory` already means "use it, and verify".
        undetectable_absence = empty and bool(
            non_detecting_relations(relation_set, language_set)
        )
        targets = list(targets)
        import_unresolved = "python" in language_set and unresolved_import_touches(g, targets)
        asset_unresolved = unresolved_asset_touches(g, targets)
        has_value_references = (
            counts_value_references and "python" in language_set and value_references != 0
        )
        # Not counted (None) is disclosed like a positive count, as above.
        has_indirect_invocations = counts_unmodelled_invocations and unmodelled_invocations != {}
        indirect_invocation = (
            "python" in language_set and "calls" in relation_set
            and (empty or has_indirect_invocations)
        )
        if degraded or unmeasured:
            grade = GRADE_INCONCLUSIVE if empty else GRADE_ADVISORY
        elif undetectable_absence or case_ambiguous or import_unresolved or asset_unresolved:
            # Advisory for the pick as well, and for the same reason: the
            # health is good. What is unsupported is that the answer is about
            # the symbol the reader named.
            grade = GRADE_ADVISORY
        else:
            grade = GRADE_DECISION
        caveats = [
            {"code": e["code"], "summary": e["summary"]}
            for e in active_caveats()
            if (
                # About how the target was chosen, so the flag decides alone.
                # Scoping it by relation and language as well would let the
                # grade be capped with no caveat to say why.
                case_ambiguous
                if e.get("only_when_case_ambiguous")
                # About the target's file, and decided by the flag alone for
                # the same reason.
                else import_unresolved
                if e.get("only_when_import_unresolved")
                else asset_unresolved
                if e.get("only_when_asset_unresolved")
                else has_value_references
                if e.get("only_when_value_reference")
                else indirect_invocation
                if e.get("only_when_indirect_invocation")
                else relation_set.intersection(e["relations"])
                and language_set.intersection(e["languages"])
                # A conditional caveat is emitted only where it applies, so its
                # presence carries signal a reader can act on.
                and (empty or not e.get("only_when_empty"))
            )
        ]
        block: dict[str, Any] = {
            "schema": ANSWER_SCHEMA,
            "relations": sorted(relation_set),
            "languages": langs,
            "health": cells,
            "grade": grade,
            "caveats": caveats,
        }
        if empty and empty_meaning:
            block["empty_meaning"] = empty_meaning
        if counts_value_references and "python" in language_set:
            # Python alone: no other language's value uses are modelled, and a
            # 0 on such an answer would read as "none" where it means "not looked for".
            block["value_references"] = value_references
        if "python" in language_set and has_indirect_invocations:
            block["unmodelled_invocations"] = unmodelled_invocations
        return block
    except Exception:
        return None
