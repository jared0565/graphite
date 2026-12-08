# Agent integration guide

How a coding agent (or any script) should drive graphite's query interface.
Everything on this page is canonical: deterministic, offline, inference-free.
The JSON contracts referenced here are published in [`docs/schemas/`](schemas/).
From 1.0.0 every output that carries `schema_version` is part of the
[compatibility promise](compatibility.md): a field is removed, renamed or
changes meaning only with a `schema_version` bump. Before acting on any
answer, read its `answer.grade` (section "The answer block" below).

## 1. Discover, don't guess

```bash
graphite capabilities --json
```

Returns the machine-readable contract
([capabilities.v1](schemas/capabilities.v1.schema.json)): canonical commands,
every query verb with aliases/target roles/limits, search limits, plan flags,
and the complete natural-language grammar. Read this once per session instead
of guessing verbs or phrasings.

## 2. Locate nodes with search

```bash
graphite search "acceptPairing" --json
graphite search "web/sync.js" --json
```

Deterministic ranked search
([search-result.v1](schemas/search-result.v1.schema.json)) over ids, names,
paths, and concept tokens. `match_type` explains each hit (`exact-id`, `name`,
`path-suffix`, `id-substring`, `name-substring`, `tokens`); results are bounded
(`--limit`, default 20, max 100) with `truncated`/`total_matches` reported.
A row for a Python method or nested definition carries `qualname`
(`Worker.run`, `test_one.fake_build`) when it differs from `name`.
Exit code is 0 even for zero matches — branch on the JSON.

## 3. Query the graph

```bash
graphite query "callers acceptPairing"
graphite query "reaches handler -> db.write"
```

Responses follow the [query-result.v1](schemas/query-result.v1.schema.json)
envelope:

- Branch on the presence of `error_code` first. Stable codes: `empty_query`,
  `unknown_query_verb` (with `suggestions`), `invalid_query_format`,
  `node_not_found` (with `candidates`), `no_path`, `invalid_plan`.
- On success, and on a `no_path`, `resolution` lists how every input resolved
  (`role`/`input`/`node`/`type`, plus `alternates` and `alternates_total`
  when a token was ambiguous). `type` is `exact-id`, `qualname` (a dotted
  Python qualified name such as `Worker.run`), `name`, `path-suffix` or
  `fuzzy`. Among same-named definitions at equal path depth a bare name picks
  the module-level one, then a method, then a nested definition; name a nested
  one by its qualname. `alternates` lists at most three (four for
  `path-suffix`); `alternates_total` says how many there were. Check it before
  trusting results — a `fuzzy` resolution with alternates may mean the wrong
  node was picked.
- Matching ignores case. When a name matched more than one spelling and the
  node chosen is not spelled as you typed it (`Verdict` typed, a function
  `verdict` chosen because it sits in a shallower directory), the resolution
  entry carries `case_ambiguous: true`, the answer grades `advisory` at most,
  and it carries the caveat `target-resolved-to-another-spelling`. Ask again by
  node id. `context` reports the same field on its `matched` entries, and
  `impact` and `context` print the `answer health:` line for it. A `no_path`
  says it the same way: the field on the end that was picked, and the caveat.
- Traversal is bounded with generous defaults (path/reaches `max_depth` 32,
  neighbor listings `max_results` 200). Results report `truncated` and
  `limits`. Important nuance: a `no_path` error with `truncated: true` means
  the depth bound was hit — a longer path may exist. `truncated: false` means
  only that the walk was not cut short. It is not proof of absence.
- A `no_path` is the empty answer of `reaches` and `path`, and it is graded
  like one. Besides `error_code` it carries `resolution`, an `answer` block
  scoped to the languages of the two nodes it resolved, and `inconclusive`.
  The grade is `inconclusive` where a cell it used is degraded or was not
  measured, and `advisory` otherwise. It is never `decision_grade`: a call the
  graph did not bind, or a caller registered as a callback, leaves a real path
  out of the graph. Between two files that are not code there is nothing to
  grade by, and the result carries neither `answer` nor `inconclusive`.
- `query` always exits 0; errors live in the JSON (documented contract).

## 4. Validate before you spend

Every query executes through a canonical plan
([query-plan.v1](schemas/query-plan.v1.schema.json)):

```bash
graphite query "callers acceptPairing" --plan-only   # validate offline, no graph load
graphite query "callers acceptPairing" --show-plan   # execute and include the plan
```

`--plan-only` is a free syntax check: it never loads the graph, so agents can
verify a query (or a `--natural` translation) before paying for execution.

## 5. Natural-language questions (fixed grammar, no inference)

```bash
graphite query --natural "who calls acceptPairing?"
graphite query --natural "what breaks if I change db.ts"
```

`--natural` is a fixed deterministic grammar — anchored patterns, first match
wins, published in full under `natural_language.intents` in capabilities. It
is not an LLM and never touches the network. The grammar ignores case, and a
name or path in the question reaches the matcher in the case you typed it.
Three outcomes:

1. **Recognized query question** → translated to a plan and executed; the
   response includes `natural` (matched pattern) and `plan` for transparency.
2. **impact / tests / context question** → a `suggestion` with the exact
   canonical command to run instead (e.g. tests questions point at
   `graphite impact`, whose `likely_tests` field answers them).
3. **Anything else** → deterministic search fallback: the response embeds
   ranked `search` results as clarification candidates plus the
   `graphite search` command to refine. (`natural_no_terms` if nothing usable
   remains after stopword stripping.)

Unmatched questions never guess a verb — they fail closed to search.

## 6. Validating outputs yourself

The published schemas deliberately stay inside graphite's zero-dependency
subset validator (`graphite.routing.schema_validation`): no combinator
keywords (`anyOf`/`oneOf`/`$ref`/...), so you can validate with that module
verbatim — or with any standard JSON Schema validator. One semantic to know:
the subset validator treats an *absent* `additionalProperties` as closed,
which is why every deliberately open object in the published files carries
`additionalProperties: true` explicitly.

`tests/test_published_schemas.py` keeps these files honest: live outputs of
every verb, every error shape, natural-language answers, search, and
capabilities are validated against them in CI.

## 7. Resolution health (trust signal)

Every graph carries a measured resolver-health block; consumers must use it
to distinguish "no results" from "the resolver could not bind".

- Shape (in `stats`, `impact`, `context`, relation-verb JSON, `check --json`,
  and persisted in `graph.json` under `analysis.resolution_health` and in
  `graph-out/.graphite_analysis.json`):

```json
{
  "schema": 3,
  "placeholder_nodes": {"total": 4519, "unknown": 2463, "share": 0.545},
  "by_relation": {
    "calls":   {"total": 6631, "bound": 1730, "ratio": 0.261, "external": 412},
    "imports": {"total": 1920, "bound": 1918, "ratio": 0.999, "external": 127}
  },
  "by_language": {"python": {"calls": {"total": 6631, "bound": 1730, "ratio": 0.261, "external": 412},
                              "imports": {"total": 1920, "bound": 1918, "ratio": 0.999, "external": 127}}},
  "healthy": false,
  "threshold": 0.8
}
```

- `healthy` is `true` iff every non-null `by_relation` ratio is `>= threshold`
  (0.8). A cell reports `ratio: null` whenever it has no *counted* edges —
  either it genuinely carries zero edges, or (schema 3) every edge it carries
  is external and therefore excluded from `total`/`bound` (e.g. a `calls` cell
  that is 100% `expect`/`describe`/package calls reports `{"total": 0,
  "bound": 0, "ratio": null, "external": N}` for `N > 0`). Either way a
  null-ratio cell does not count against `healthy` — check `external` to tell
  a truly-empty relation from an all-external one.
- **schema 3**: BOTH `calls` and `imports` cells carry an `external` count of
  edges that leave the repo. For `imports` these are stdlib/pip/node_modules
  modules (`confidence="EXTERNAL_IMPORT"`); for `calls` they are calls to
  external-package symbols and never-imported runtime globals
  (`confidence="EXTERNAL_CALL"`) — but this classification is **best-effort,
  not proof**: a member call whose receiver is not a simple identifier (a
  regex/string literal, a call result, ...) is classified by its bare method
  name alone, so a same-file, genuinely in-repo call can be wrongly tagged
  external merely because that bare name collides with the global list (e.g.
  `/re/.test(x)`, `"{}".format(x)`) — see the
  `calls-unattributable-receiver-false-external` caveat. Ratios count only
  should-bind-in-repo edges and exclude externals. An edge counts as external only when it ALSO failed to
  bind — externality never removes a bound edge from the ratio. `total` and
  `external` are disjoint counts: an external edge is never included in
  `total` (or `bound`), so `ratio == bound / total` already reflects the
  exclusion — do not subtract `external` again (do not compute
  `bound / (total - external)`).
  Ratios are **not comparable across schemas**: schema 1 includes all externals,
  schema 2 excludes only import externals, schema 3 excludes both. Branch on
  `schema` when reading ratios. Consumers reading only `healthy` need no change.
- On a post-resolver-binding graph, in a language with an import resolver
  (Python, TypeScript/JavaScript), an unresolved import edge is tagged
  `EXTERNAL_IMPORT` (and excluded) rather than left unbound, so `imports`
  `total` tends to converge on `bound` and the ratio trends toward 1.0 by
  construction (the `0.999` above, not `1.0`, reflects the rare edge whose
  target module resolved to an in-repo path but that file itself never
  emitted a node — e.g. it hit a read/parse error during extraction — so the
  import edge still counts as unbound even though it wasn't external).
  Because imports is structurally near-saturated on a healthy graph in one of
  those resolver languages, it stops being the signal that tells healthy
  repos apart from unhealthy ones there. Go and Rust have no import resolver
  and never emit `EXTERNAL_IMPORT`: their unresolved imports stay counted as
  unbound in `total`, so their `imports` ratio does not trend toward 1.0 even
  on a genuinely healthy repo — a lower ratio there is honest counting, not a
  resolver defect. Under schema 3 the `calls` ratio also rises once externals
  are excluded, so a high `calls` ratio no longer implies deep binding
  coverage on its own — read it alongside the `external` count and
  `placeholder_nodes.share`, and prefer the answer-scoped `answer.grade` over
  any aggregate ratio for a specific question.
- `impact`, `context`, and the relation verbs (`callers`, `calls`,
  `imported-by`, `depends-on`) additionally return `"inconclusive": true` when
  the result is EMPTY and the graph is unhealthy. So does a `no_path` from
  `reaches` or `path` (section 3). **An inconclusive empty
  answer means "unknown", never "safe"** — fall back to grep and say so.
- ABSENT block (graphs built before 2026-07-25): treat exactly like
  `inconclusive` on empty results — fail open, never assume health.
- `check --json` reports `"resolution_health": null` when no persisted block exists.

## The answer block: acting on graph answers

Every query/impact/context answer carries `answer` — trust scoped to what
this answer actually walked, not the whole graph:

- `grade: "decision_grade"` — every relation×language cell this answer used
  is healthy. A non-empty result is decision-grade evidence; an EMPTY
  result is a trustworthy absence (subject to `caveats`).
- `grade: "advisory"` — a used cell is below threshold and the result is
  non-empty. Treat the list as incomplete: verify with grep and say so.
  Two healthy answers also grade `advisory`, and `caveats` says which
  applies: an empty answer over a relation where a real edge can go
  undetected (`calls`; `imports` for JavaScript and TypeScript), which
  includes every `no_path`, and an
  answer about a node not spelled as you typed it while another spelling
  matched (`target-resolved-to-another-spelling`; see `case_ambiguous`
  under section 3).
- `grade: "inconclusive"` — a used cell is below threshold and the result
  is empty. Unknown, not safe. The legacy `inconclusive` boolean mirrors
  this grade (its derivation is scoped since answer-contract v1; it used
  to consult only the aggregate `healthy`).
- `caveats` — known blindspot classes applying to this answer's
  relations×languages, from `capabilities.answer_contract.caveats`. They
  apply even at decision_grade.
- `empty_meaning` — what an empty primary result asserts ("no bound
  callers found"): a measurement statement, not proof of absence.
- `via`, on each row of `callers` and `calls` — how the row is reached:
  `["calls"]`, `["references"]`, or both. A Python function that passes
  another as a VALUE (`partial(f, x)`, `Timer(5, f)`, `run(f, x)`, an
  assignment, a return, a container element) is a `references` row: it
  hands `f` on and does not run it at that site.
- `sites`, on each row of `callers` and `calls` — the line numbers of the
  sites, per way the row is reached: `{"calls": [12], "references": [40, 41]}`.
  The lines are in the file of the function that makes the call or passes
  the value: on `callers`, the row's own `source_file`; on `calls`, the
  queried function's file, NOT the row's (the row is the callee). Numerically ordered, at most
  20 per relation; `sites_total` (`{"references": 57}`) is present only for
  a relation whose list stops at 20, and gives the full count. A graph built
  by 1.10 or earlier records no lines, and its rows list none
  (`{"calls": []}`): rebuild it to get them.
- `via`, on each hop of a `reaches` path after the first — how that hop is
  reached from the one before it, as on a `callers` row.
- `relations` of a `callers`, `calls` or `reaches` answer is
  `["calls", "references"]`: what the verb walked. `references` has no
  health cell, so it does not move the grade.
- `value_references`, on a Python `callers`, `calls` or `reaches` answer —
  for `callers` and `calls`, how many rows of the whole answer (not of the
  `max_results` slice) are reached through `references`; for `reaches`, how
  many hops of the path are reached ONLY through `references`. `null` means the count could not be taken. The
  `python-value-reference` caveat is present whenever it is not 0. It does
  not lower the grade: the rows are correct. Not modelled, and so still
  missing from an answer: `self.method` and `obj.method` passed as values,
  decorator registration (`@app.route(...)`), and classes passed as values.
- `unmodelled_invocations`, on a Python `callers` answer about a function
  that may be invoked in a way that makes no edge — how many of the answered
  functions carry each reason: `decorator` (decorated by anything other than
  `staticmethod`, `classmethod`, `property` and its accessors,
  `abstractmethod`, `abstractproperty`, `overload`, `override`, `final`,
  `functools.wraps`, `cache`, `lru_cache`, `cached_property` or a
  context-manager decorator; a bare
  name counts as one of these only when it is the builtin or comes from
  `functools`, `abc`, `typing`, `typing_extensions` or `contextlib`, so a
  `wraps` imported from anywhere else is a decorator that may register), and
  `method-value` (passed on as `self.X`, `cls.X` or `C.X` inside its own
  class), and `refused-value` (a value use of it that could not be kept as
  an edge, such as `x = partial(x, ...)`). `null` means it could not be
  counted. Where it is present, and on every EMPTY Python answer over
  `calls`, the caveat `python-indirect-invocation-unmodelled` says the list
  may be short. It does not lower a non-empty answer's grade. It replaces
  `python-callback-registration`, retired on 2026-12-08: a function passed by
  its bare name to a registrar is now a `references` row, so that summary is
  no longer true. A retired code is never emitted again and never reused.

The block may be absent (fail-open); treat absence as "no scoped signal —
fall back to resolution_health".

## 8. Incidents

Graphite keeps a durable, machine-local record of its own failures so an
agent (or a human) can triage them instead of re-discovering the same break
every session.

- What gets recorded — eight codes across three classes:
  - `build`: `parse_error`, `read_error`, `worker_error` (extraction failures
    surfaced per-file during `build`/`scan`), `graph_load_failed` (a
    persisted graph bundle failed to load/validate), `artifact_malformed`
    (`graph-out/.graphite_analysis.json` or another artifact is not valid
    JSON / unparseable content, e.g. surfaced by `check`; a merely absent or
    unreadable artifact stays silent — OSError is not malformation, only
    ValueError/RecursionError fire this code).
  - `query`: `query_inconclusive` (a structured or `--natural` query
    returned `"inconclusive": true`, a `no_path` included — see the
    resolution-health section above).
  - `daemon`: `daemon_build_failed` (a daemon-triggered build failed),
    `provider_probe_failed` (a daemon observer cycle raised).
- Fingerprint stability: `fingerprint = sha256(f"{class}|{code}|{subject}")[:16]`.
  It is a function of class/code/subject only — detail text and timestamps
  never affect it, so the same failure recurring folds into the same
  incident instead of piling up duplicates.
- Fold/lifecycle semantics: writes are append-only occurrences plus `ack`/
  `resolve` lifecycle entries; triage state is computed at read time, never
  mutated in place.
  - No lifecycle entry → `open`.
  - `ack` → `acked`, and it **stays** `acked` across further occurrences of
    the same fingerprint (an ack means "seen", not "fixed"; new occurrences
    don't silently reopen it).
  - `resolve` → `resolved`, unless a strictly newer occurrence exists, in
    which case the incident **reopens** to `open` (the failure came back
    after being marked fixed).
- `incidents list --json` envelope + schema pointer
  ([incidents.v1](schemas/incidents.v1.schema.json)):

```bash
graphite incidents list [path] --json [--all] [--global] [--daemon-base BASE] [--state-dir DIR]
graphite incidents ack <fingerprint> [path] [-m MESSAGE] [--global] [--daemon-base BASE] [--state-dir DIR]
graphite incidents resolve <fingerprint> [path] [-m MESSAGE] [--global] [--daemon-base BASE] [--state-dir DIR]
```

  `path` is the repository, and in a repository graphite is set up in, and
  whose root and `.git` the user owns, a folder below its root stands for
  it: the ledger read is the one at the root, which is where a query typed
  in a subfolder records (#81).

  `--global` reads the daemon-wide ledger instead of the current repo's; it
  resolves from `--state-dir` (a custom daemon `--state-dir`, taking
  precedence) or else `--daemon-base`/auto-detected base + `.graphite-daemon`
  — the same resolution the `daemon`/`daemon-status`/`daemon-health`
  subcommands use for their own `--state-dir`.

  `{"schema_version": 1, "incidents": [...], "skipped": int}`. Each incident
  carries `fingerprint`, `class`, `code`, `subject`, `state`, `first_seen`,
  `last_seen`, `count`, `last_detail`, plus a nullable `last_note` (present
  in output, intentionally outside the schema's `properties`/`required` —
  it rides under `additionalProperties`). `list` shows `open`+`acked` by
  default; pass `--all` to include `resolved`. `skipped` counts corrupt
  ledger lines encountered while reading, never a fatal condition.
- Recording is fail-open by design: a ledger write failure never breaks the
  operation being recorded. `doctor` and the daemon-health report both
  surface open-incident counts as a trust signal, the same way they surface
  resolution health.

A single incident, or a handful, is routine noise to triage with `ack`/
`resolve` as part of normal work. A *recurring* incident — the same
fingerprint reopening after resolution, or a code that keeps showing up
across builds — is evidence of a real, unaddressed defect and belongs in a
governed spec round, not an ad-hoc fix squeezed into an unrelated change.

## Scope: the graph does not model time

Raised by aramid's agent (2026-07-29) after it answered "what changed since
commit X" and "does file Y exist yet" with `git log` / `ls` instead of the
graph, and correctly declined to decide graphite's scope boundary on its own.
Settled here so no consuming agent has to re-derive it.

**The graph is a point-in-time structural model of one working tree.** Nodes
are functions, classes and files; edges are calls, imports and contains. There
is no temporal dimension and no notion of a commit. Freshness machinery
(`check`, the manifest, engine identity) knows only *whether* the graph lags
the tree — never *what changed semantically*.

Route by the **question**, not by whether git is involved:

| Question | Tool | Is it a "fallback"? |
|---|---|---|
| Who calls X, what's the blast radius of file Y, where is Z defined, structure | `query` / `impact` / `context` / `search` | — graph-first applies |
| What's the blast radius of **what I changed** | `review-changes` | — graph-first applies; it discovers changed paths from git itself and traverses reverse dependencies |
| What commits landed since X; does file Y exist; what does line N say | `git` / filesystem / literal search | **No.** These are outside the model by design. Using git here is the correct tool, not a deviation, and needs no announcement |

So "involves git" does **not** imply "outside graph-first" — `review-changes`
is the git-aware bridge and is squarely inside it. What sits outside is
*history and existence*, which the model has no representation for.

**Known gaps, named rather than implied.** Neither is built, and nothing has
needed them yet: querying a *historical* graph ("as of commit X"), and diffing
two builds to get a structural changelog. If either becomes necessary they are
additions to this model, not corrections to it.

**On the strict hook.** `graphite-first (strict)` denies a cross-file grep when
the search term names something this repo defines. That is a heuristic on the
*term*, not on the question, so it can fire on a history or existence question
that merely mentions a symbol name. It does not fire when:

- the search names only existing files, or only paths outside the repository
  (a directory above the repository holds it, so it is not outside);
- no directory it names holds code the graph models, such as a `docs/` of
  Markdown and JSON;
- the term matches only a placeholder, such as an imported standard-library
  module;
- the term differs in case from the symbol and the search matches case exactly;
- the term is one piece of a hyphenated name, a path or a filename
  (`graph-out`, `src/pkg`, `graph\.json`);
- the term is one word of a phrase the search must match. A literal space in
  a pattern is part of the text the search finds, so `email you` is a search
  for that phrase and cannot be finding the symbol `email` — the same rule
  that applies to a path, a filename and a hyphenated option. The space must
  be **required** (a quantifier or an escape after it may make the space
  absent — `?`, `*`, `{0}`, and BRE's escaped `\?` — and an absent space can
  still find the bare term; where the engine's dialect cannot be read the
  term is judged rather than excused) and **interior** (text on both sides,
  within the same branch and group, so a space at the edge of either cannot
  be added to any pattern to get past the gate). A regex escape is not a
  space: `^\s*def\s+name\b` still names the symbol, and is still refused.
  Nor is a **definition** a phrase: a term that follows `def`, `class`,
  `function`, `fn`, `func`, `struct`, `enum`, `trait`, `impl`,
  `interface`, `type`, `const`, `let` or `var` across that space is the
  name being defined, so `def name` asks where `name` is defined and is
  judged like the bare term. The keyword is the whole word before the space
  (`undef name` is prose), matched as written unless the search folds case;
- the term is a **qualified member** of something this repo does not define,
  and nothing in this repo calls anything of that name.
  `RUNTIME\.put\(` is a call on a runtime binding the graph does not
  model; the node the word happens to match is a test double that nothing
  calls, so the route the refusal offers (`callers put`) would answer with an
  empty list. **Both** conditions are needed: the receiver alone would
  excuse `self.check(`, where the graph does know who calls the method, and
  the callers alone would excuse `graph.jsonify`, where the receiver is a
  symbol this repo defines. A bare word is still refused, including one
  nothing calls.

A command line that holds several searches is refused if any one of them is.
A search is read wherever the command runs one: on any line of a multi-line
command, inside a subshell or a command substitution, behind a word that only
runs the next command (`sudo`, `env`, `time`, `command`, `nice`, `nohup`,
`timeout`, `if`, `do`), in what `xargs` and `find -exec` run, and with a regex
escape fused to the name (`\bname`). The body of a heredoc, a PowerShell
here-string, quoted text and comments are not commands, so a commit message
that quotes a search is not one. A comment starts at a `#` that starts a word;
a `#` inside one (`a#b`, `$#`) is part of it. After a pipe a search filters
the output of the command before it and is not refused; `xargs` is an
exception, because what it reads from the pipe is a list of files to search.
So is `Select-String` in PowerShell, when the command before it lists files
(`Get-ChildItem`, `gci`, `ls`, `dir`, with or without `-Recurse`; not with
`-Name`, which makes text) and only `Where-Object`, `Select-Object` or
`Sort-Object` stand between them: it is judged as a search of the paths
listed. Every stage of a pipeline is read in the directory the pipeline started in.

A subshell or a substitution is read in the shell of the command that holds
it: in the directory that command runs in, with the variables set before it.
Where it moves and what it sets stay inside it, so the commands after it are
read as if it had not run.

Some of this rests on what the hook can see. It reads the command, not the
shell that runs it: a `cd` is followed only as `cd <dir> && <search>`, and a
search tool is taken to ignore case while `GREP_OPTIONS` or
`RIPGREP_CONFIG_PATH` is set in the hook's own environment. That environment
is not the shell's. The shell loads the user's profile and the hook does not,
so an alias or a variable set there is invisible to it. A `cd` behind a
wrapper (`env cd docs`, `! cd docs`) is not followed either: it moves a
program that then exits, or the search after it runs only when it failed.

A variable is read only where the same command assigns it
(`P=name; grep -rn $P src/`, or `$p = 'name'` in PowerShell), one assignment
through another included. Its text is judged as it would be if it were written
where the variable is used. The value is dropped once something the hook does
not model may have set the variable again: a command that names it (`read P`,
`for P in ...`), `source`, `.` and `eval`, or an assignment after `&&` or
`||`, which runs or does not. A variable set in the profile, by an earlier
command, from a command's output, or as a prefix to the search itself
(`P=name grep $P`) is not expanded. A pattern in such a variable is not
refused, since the hook has no name to check. A path in one is a path the hook
cannot read, and a search for a symbol there is refused like any other search
whose place is unknown.

Some shapes are not seen at all, and a search in them is not refused:

- a wrapper flag that takes a word of its own (`sudo -u someone grep ...`),
  and a tool named by a substitution (`$(which grep) ...`);
- a command handed to another shell as a string (`bash -c 'grep ...'`,
  `eval`);
- a shell function written on one line (`f() { grep ...; }`). A body on lines
  of its own is read, whether or not the function is called;
- a substitution inside the body of a heredoc. The body is text to the hook,
  and where the delimiter is not quoted the shell runs a `$(...)` in it;
- in PowerShell, files that reach `Select-String` through a stage other than
  `Where-Object`, `Select-Object` or `Sort-Object`
  (`Get-ChildItem src | ForEach-Object { $_ } | Select-String name`), which is
  read as the filter any other command after a pipe is.

A command the hook cannot read at all, such as one with a quote that never
closes, is not refused either.

When a genuine history/existence question is still denied, that is the
heuristic misfiring, not a scope violation.

## Non-goals (governance)

Canonical commands are inference-free by contract: `--llm` flags are rejected
with exit 2, and there is no provider-backed natural-language mode — by
design, not omission. Any future provider translation would live outside the
canonical surface, in the governed overlay boundary.
