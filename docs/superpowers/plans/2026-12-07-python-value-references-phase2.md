# Python value references, phase 2 remainder (#182) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Finish phase 2 of Python value references: per-row `sites`, `answer.relations` naming `references`, per-hop `via` on `reaches`, `unmodelled_invocation` evidence on function nodes, and the retirement of `python-callback-registration` for `python-indirect-invocation-unmodelled`.

**Architecture:** Five items in two layers. The first layer works on graph and answer shape (Tasks 1–4). `build_graph` keeps each relation's attributes on a merged pair, `_merge` gathers every site line, and the verbs read both. The second layer adds evidence and the caveat swap (Tasks 5–6). The Python extractor marks functions that can be invoked in a way it does not model, and the answer contract discloses that per function. Task 7 measures the whole change.

**Tech Stack:** Python 3.11+, tree-sitter-python, networkx; pytest through the dev venv.

**Spec:** `docs/superpowers/specs/2026-10-04-python-value-references-design.md` (§5.2, §5.3, §6, §7). Issue #182 lists what 1.10.0 lacks.

## Global Constraints

- Test command, always: `F:\Projects\.venvs\graphite-dev\Scripts\python.exe -P -m pytest ...`. The machine `pytest` imports the installed wheel and passes on code it never loaded.
- Work on branch `feat/value-references-phase2` in the main clone. **No worktrees**: a worktree has no aramid hooks. Committing needs no go. Pushing, opening a PR and merging each need the operator's go.
- Never commit while a pre-push gate runs. Never pass `--no-verify`.
- Step 2 of every task runs on the branch base (`main` at `2fe4466`, which equals 1.10.0 plus CI-only changes). Copy each red output into the commit message body: it is #182's "fails on 1.10.0" evidence.
- Spec invariants (§5.2): no new nodes; resolution health unchanged (`references` is not in `health._COUNTED_RELATIONS`); TypeScript `references` keep the same (source, target) set. This plan resolves a conflict inside the spec: §6's "calls edges identical with identical attributes" excludes the new keys `sites`, `sites_total` and `by_relation`, and Task 7 asserts those are the ONLY keys that differ.
- `CHANGELOG.md` `[Unreleased]` and `docs/agent-integration.md` change in the same commit as the behaviour they describe (§7).
- **Decision recorded here:** the spec sets `retired_by` to "the release date", which is not known at commit time. `retired_by` of `python-callback-registration` and `since` of its successor are the UTC date of the Task 6 commit. Correct them in the release-prepare commit if the release falls on a different day.
- Delivery in two PRs (operator's go for each push). PR A is Tasks 1–4 (graph and answer shape). PR B is Tasks 5–7 (evidence, caveat swap, measurements). The pre-push llm-review of a smaller first diff comes back earlier.

## Review Focus

1. **A graph built by 1.10.0** (no `sites`, no `by_relation`), served until the daemon rebuilds. Every row must carry empty site lists and must not raise. Owned by Tasks 1 and 3.
2. **Extraction dicts reused from the cache.** `_merge` must never accumulate `sites` in place, or sites compound across daemon rebuilds. Owned by Task 2 (run `_merge` twice on one input).
3. **A look-alike decorator** (`@app.cache`, `@router.wraps`) read as transparent would hide a real registration. Exact spellings only. Owned by Task 5.
4. **An empty Python answer on every verb** that carried `python-callback-registration` must carry its successor: `callers`, `calls`, a `no_path` `reaches` / `path`, `depends-on`. Owned by Task 6.
5. **A merged pair whose first-sorted relation is not `calls`.** The health calls cell must read the calls edge's own confidence. Owned by Task 1.

---

### Task 1: A merged node pair keeps each relation's attributes

**Files:**
- Modify: `src/graphite/graph.py` (`build_graph`, new `relation_attrs`)
- Modify: `src/graphite/health.py:76-96` (read confidence and source file through `relation_attrs`)
- Modify: `src/graphite/query.py:144-147` (`stats`: count every relation of a merged edge)
- Test: `tests/test_merged_edge_relations.py` (new)

**Interfaces:**
- Produces: `relation_attrs(data: dict[str, Any], relation: str) -> dict[str, Any]` in `graphite.graph`. It returns `data["by_relation"][relation]` when present, else `data` when `relation in edge_relations(data)`, else `{}`. A merged edge carries `by_relation: {relation: {...}}` for EVERY relation of the pair, the first-sorted included. Each slice is the edge's own dict minus `source`, `target`, `relation`, `relations` and `by_relation`. An unmerged edge has no `by_relation`.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_merged_pair_keeps_each_relations_attributes_in_both_orders(): ...
    # calls (LOCAL_CALL, L3) + references (PY_VALUE_REFERENCE, L5), fed in both orders:
    assert relation_attrs(g["a"]["b"], "calls")["confidence"] == "LOCAL_CALL"
    assert relation_attrs(g["a"]["b"], "references")["confidence"] == "PY_VALUE_REFERENCE"
    assert relation_attrs(g["a"]["b"], "references")["source_location"] == "L5"
def test_contains_and_references_keep_the_references_attributes(): ...
def test_an_unmerged_edge_reads_its_own_attributes(): ...          # no by_relation key
def test_an_edge_from_an_older_build_reads_its_top_level_attributes(): ...
    # data = {"relation": "calls", "relations": ["calls", "references"], "confidence": "X"}
    assert relation_attrs(data, "references") == data and relation_attrs(data, "imports") == {}
def test_stats_counts_every_relation_of_a_merged_edge(): ...       # {"calls": 1, "references": 1}
def test_health_reads_the_calls_attributes_whatever_sorts_first(): ...
    # Pair "annotates" (EXTERNAL_CALL) + "calls" (LOCAL_CALL) to a placeholder node.
    # First-wins counts the call as external; relation_attrs counts it total 1, bound 0, external 0.
```

- [ ] **Step 2: Run on the branch base and record the red output**

Run: `F:\Projects\.venvs\graphite-dev\Scripts\python.exe -P -m pytest tests/test_merged_edge_relations.py -q`
Expected: FAIL (ImportError on `relation_attrs`, then stats and health assertions).

- [ ] **Step 3: Implement `relation_attrs`, the `by_relation` merge in `build_graph`, and the two readers**

`build_graph` keeps the first slice of a relation it has already seen. `_merge` has already folded same-relation duplicates.

- [ ] **Step 4: Run the new file and `tests/test_call_graph.py tests/test_health.py`**

Expected: PASS. Any golden output that changes may only gain `by_relation`. Update it in this commit and name it in the message.

- [ ] **Step 5: Commit** — `feat(graph): a merged node pair keeps each relation's attributes (#182)`

---

### Task 2: `_merge` keeps every site line of a call or reference

**Files:**
- Modify: `src/graphite/extract/ast.py:3259-3274` (`_merge` dedup loop)
- Test: `tests/test_edge_sites.py` (new)

**Interfaces:**
- Consumes: `_location_order(location) -> tuple[int, str]` (existing; `sys.maxsize` means no line).
- Produces: on every surviving `calls` / `references` edge with at least one located site: `sites: list[int]` (unique line numbers, numerically sorted, at most `SITES_CAP = 20`), and `sites_total: int` ONLY when there are more than 20 unique lines. Module constants `SITES_CAP = 20` and `_SITE_RELATIONS = frozenset({"calls", "references"})`. Other relations gain nothing. Edges without a location gain no `sites` key. `weight` folding is unchanged.

- [ ] **Step 1: Write the failing tests** (feed `_merge` hand-made `ExtractionResult`s, as the existing `_reference` helper does)

```python
def test_sites_are_numerically_ordered(): ...                 # L100, L9, L12 -> [9, 12, 100]
def test_a_line_with_two_sites_is_listed_once(): ...
def test_twenty_lines_carry_no_total(): ...                   # 20 lines -> len 20, no sites_total
def test_twenty_one_lines_are_capped_with_a_total(): ...      # -> sites == lines[:20], sites_total == 21
def test_only_calls_and_references_carry_sites(): ...         # contains, imports: no key
def test_every_language_carries_sites(): ...                  # a .ts calls edge does
def test_an_edge_with_no_location_carries_no_sites(): ...
def test_merge_does_not_change_its_input_and_is_repeatable(): ...
    # Run _merge twice on the SAME results: identical edges, and no input edge gained "sites".
def test_weight_still_counts_every_site(): ...
```

- [ ] **Step 2: Run on the branch base and record the red output**

Run: `...python.exe -P -m pytest tests/test_edge_sites.py -q`. Expected: FAIL (no `sites` key).

- [ ] **Step 3: Implement.** The survivor is a COPY (`dict(e)`) and its lines gather in a side map keyed by the triple. `sites` and `sites_total` are set once, after the loop.

- [ ] **Step 4: Run `tests/test_edge_sites.py tests/test_python_value_references.py tests/test_python_scope_identity.py`, then the full suite**

Expected: PASS. A golden output may change only by gaining `sites`. Update it here and name it.

- [ ] **Step 5: Commit** — `feat(extract): calls and references edges keep every site line (#182)`

---

### Task 3: `callers` / `calls` rows carry `sites`

**Files:**
- Modify: `src/graphite/query.py:50-54` (`_capped_edge_listing._row`)
- Modify: `docs/agent-integration.md` (beside the `via` bullet), `CHANGELOG.md`
- Test: `tests/test_python_value_references.py` (answers section)

**Interfaces:**
- Consumes: `relation_attrs` (Task 1); edge `sites` / `sites_total` (Task 2).
- Produces: each row gains `sites: {relation: list[int]}` for every relation in its `via` (an empty list when the edge has no `sites`, as in a graph from 1.10.0). It gains `sites_total: {relation: int}` only for relations whose edge carries `sites_total`, and has no key otherwise. Added in `_row`, never in `_node_view`.

- [ ] **Step 1: Write the failing tests** (the `graph` fixture over `ROUTES`, which is `app/routes.py`)

```python
def test_a_row_reached_both_ways_lists_both_kinds_of_site(graph):
    row = _row_named(query(graph, "callers generate"), "callers", "route_d")
    assert row["sites"] == {"calls": [20], "references": [21]}
    assert "sites_total" not in row
def test_a_registered_callback_lists_every_registration(graph):
    assert _row_named(query(graph, "callers watchdog"), "callers", "start")["sites"] == {"references": [24, 25, 26]}
def test_a_capped_site_list_says_how_many_there_are(): ...   # edge with sites_total 57 -> row["sites_total"] == {"references": 57}
def test_a_graph_from_an_older_build_lists_no_sites(): ...   # edge without sites -> {"calls": []}
```

- [ ] **Step 2: Run on the branch base and record the red output** (KeyError `sites`).
- [ ] **Step 3: Implement `_row`'s `sites` / `sites_total`; document both in `docs/agent-integration.md`; add the CHANGELOG `### Added` line.**
- [ ] **Step 4: Run `tests/test_python_value_references.py tests/test_call_graph.py tests/test_documentation.py`.** Expected: PASS.
- [ ] **Step 5: Commit** — `feat(query): callers and calls rows carry their site lines (#182)`

---

### Task 4: `answer.relations` names `references`; `reaches` hops carry `via`

**Files:**
- Modify: `src/graphite/query.py` (`QUERY_VERBS` entries for `callers`, `calls`, `reaches`; `_verb_reaches`; `_VALUE_REFERENCE_VERBS` and its use in `execute_plan`)
- Modify: `docs/agent-integration.md`, `CHANGELOG.md`
- Test: `tests/test_python_value_references.py`

**Interfaces:**
- Produces: `relations=("calls", "references")` on `callers`, `calls` and `reaches`. Every element of a `reaches` `path` after the first gains `via: list[str]`, the call relations of the edge that reaches it. `_VALUE_REFERENCE_VERBS` becomes `dict[str, Callable[[nx.DiGraph, dict[str, Any]], int]]`:
  - `callers` → in-edges of `result["node"]`;
  - `calls` → its out-edges;
  - `reaches` → `sum(1 for hop in result["path"][1:] if hop["via"] == ["references"])`.

  A `no_path` is not counted.

- [ ] **Step 1: Write the failing tests**

```python
def test_answer_relations_name_references_and_the_grade_is_unchanged(graph):
    block = query(graph, "callers generate")["answer"]
    assert block["relations"] == ["calls", "references"]
    assert block["grade"] == "decision_grade" and "references" not in block["health"]
def test_a_reaches_hop_says_how_it_is_reached(graph):
    out = query(graph, "reaches route_a -> generate")
    assert [hop.get("via") for hop in out["path"]] == [None, ["references"]]
    assert CODE in {c["code"] for c in out["answer"]["caveats"]} and out["answer"]["value_references"] == 1
def test_a_reaches_path_of_calls_only_carries_no_disclosure(graph):   # warm -> generate
    ...  # value_references == 0, CODE absent
```

- [ ] **Step 2: Run on the branch base and record the red output.**
- [ ] **Step 3: Implement. Update `test_query_verb_outputs_are_golden_stable` (`tests/test_call_graph.py`) deliberately: `answer.relations` and the hop `via`. Document both; CHANGELOG `### Changed`.**
- [ ] **Step 4: Run the touched test files, then the full suite.** Expected: PASS.
- [ ] **Step 5: Commit** — `feat(query): answers name references, and reaches says how each hop is reached (#182)`

**PR A boundary.** Ask the operator for the go to push and open PR A (Tasks 1–4).

---

### Task 5: Function nodes carry `unmodelled_invocation` evidence

**Files:**
- Modify: `src/graphite/extract/ast.py` (`_extract_python` walk; new `_python_decorator_is_transparent`)
- Test: `tests/test_python_value_references.py` (new section "evidence")

**Interfaces:**
- Produces: on a Python function node, `unmodelled_invocation: list[str]`: sorted, a subset of `["decorator", "method-value", "refused-value"]`, and ABSENT (not `[]`) when empty. `_python_decorator_is_transparent(decorator: Any) -> bool`.
- **Transparent spellings, exact:**
  - **names:** `staticmethod`, `classmethod`, `property`, `abstractmethod`, `overload`, `override`, `wraps`, `cache`, `lru_cache`, `cached_property`, `contextmanager`, `asynccontextmanager`;
  - **qualified forms:** each name prefixed with one of `functools.`, `abc.`, `typing.`, `typing_extensions.`, `contextlib.`;
  - **property accessors:** `<identifier>.setter`, `<identifier>.getter`, `<identifier>.deleter`;
  - **call form:** a call (`@lru_cache(maxsize=1)`, `@functools.wraps(f)`) is read through its `function` field.

  Nothing matches by last segment.
- **`method-value`:** `self.X`, `cls.X` or `C.X` in a §5.1 value position (the existing `_python_value_operands`), lexically inside class `C`, marks the method `X` of the INNERMOST enclosing class `C`. The extractor tracks the innermost class of every def as it walks.
- **`refused-value`** has two sources:
  - a value operand whose resolved id is a method node of this file (the class-body bare name `signals = {"tick": on_tick}`);
  - any function the walk marks `_rebound` (`x = partial(x, ...)`).

  Both are decided within the file, so the cache stays per file.

- [ ] **Step 1: Write the failing tests**

```python
@pytest.mark.parametrize("decorator", ["@atexit.register", "@app.route('/')", "@pytest.fixture",
                                       "@receiver(sig)", "@app.cache", "@router.wraps"])
def test_a_registering_decorator_is_evidence(tmp_path, decorator): ...   # ["decorator"]
@pytest.mark.parametrize("decorator", ["@staticmethod", "@property", "@x.setter", "@functools.wraps(f)",
                                       "@lru_cache(maxsize=1)", "@contextlib.contextmanager", "@typing.override"])
def test_a_transparent_decorator_is_not(tmp_path, decorator): ...        # no key
@pytest.mark.parametrize("use", ["Thread(target=self._run)", "register(cls._run)", "register(C._run)"])
def test_a_method_passed_as_a_value_in_its_class_is_evidence(tmp_path, use): ...  # C._run: ["method-value"]
def test_a_same_named_method_of_another_class_is_not_marked(tmp_path): ...
def test_a_method_named_bare_in_its_class_body_is_a_refused_value(tmp_path): ...
def test_a_function_its_module_rebinds_is_a_refused_value(tmp_path): ...   # x = partial(x, 1)
def test_a_plain_function_carries_no_evidence_and_no_new_node_or_edge_appears(tmp_path): ...
```

- [ ] **Step 2: Run on the branch base and record the red output.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run `tests/test_python_value_references.py tests/test_python_scope_identity.py`, then the full suite.** Expected: PASS. The extraction cache partitions on engine identity (#21), so no `cache_version` bump is needed.
- [ ] **Step 5: Commit** — `feat(extract): mark functions invoked in ways graphite does not model (#182)`

---

### Task 6: Retire `python-callback-registration` for `python-indirect-invocation-unmodelled`

**Files:**
- Modify: `src/graphite/answer_contract.py`:
  - registry: retire the old entry, add the new one;
  - `NON_DETECTION_REASONS` and `empty_marker`;
  - `build_answer_block`.
- Modify: `src/graphite/query.py` (`execute_plan`: count the evidence in its own guard)
- Modify: `tests/test_answer_contract.py:156,355,616`, `tests/test_no_path_is_graded.py:113`, the capabilities and debt tests that list codes. All change deliberately, in this commit.
- Modify: `docs/agent-integration.md`, `CHANGELOG.md` (`### Changed`: the first retirement of a code that shipped in a 1.x release; say so)
- Test: `tests/test_python_value_references.py` (section "the caveat swap")

**Interfaces:**
- Consumes: `unmodelled_invocation` on nodes (Task 5).
- Produces:
  - `python-callback-registration` gains `"retired_by": "<Task 6 commit date>"`.
  - A new entry:
    - `code: "python-indirect-invocation-unmodelled"`, `relations: ("calls",)`, `languages: ("python",)`, `since: "<same date>"`, `only_when_indirect_invocation: True`;
    - no `kind`: it is a blind spot, so `graphite debt` lists it;
    - `summary` (fixed string): "this function may be invoked in ways that make no edge -- a decorator that registers it, a `self.method` value, a value use that could not be bound, `getattr` or a dynamic import -- so its callers may be missing from this answer; see `unmodelled_invocations` and confirm with grep".
  - `build_answer_block(..., unmodelled_invocations: dict[str, int] | None = None)`:
    - emits the successor when `"python"` is in the languages, `"calls"` is in the relations, AND (the answer is empty OR `unmodelled_invocations` is non-empty OR it is `None` because the count failed);
    - the block carries `unmodelled_invocations` (reason → number of answered targets carrying it) on a Python answer whenever it is non-empty or `None`.
  - `query._unmodelled_invocations(g, seeds) -> dict[str, int]`, called in its own `try` like `_value_reference_count`.
  - `NON_DETECTION_REASONS: dict[str, dict[str, str]]`, keyed by relation and then language. `"*"` is the default:
    - `calls`: the default is `"a callback-registered caller emits no edge"`, byte-identical, so `UNVERIFIED_EMPTY` is unchanged;
    - `calls` for `python`: `"a caller that invokes it indirectly (a decorator registration, a \`self.method\` value, \`getattr\`, a dynamic import) emits no edge"`;
    - `imports`: unchanged, as `"*"`.

    `empty_marker` joins the distinct reasons of the block's languages.

- [ ] **Step 1: Write the failing tests**

```python
NEW = "python-indirect-invocation-unmodelled"
OLD = "python-callback-registration"
@pytest.mark.parametrize("question", ["callers lonely", "calls lonely", "reaches lonely -> warm",
                                      "path lonely -> warm", "depends-on lonely"])
def test_an_empty_python_answer_carries_the_successor_and_never_the_retired_code(question): ...
def test_a_non_empty_answer_for_a_decorated_function_carries_it_with_counts(tmp_path):
    # @app.route('/') def handler(); def caller(): handler()
    block = query(g, "callers handler")["answer"]
    assert NEW in codes(block) and block["unmodelled_invocations"] == {"decorator": 1}
    assert block["grade"] == "decision_grade"      # a disclosure of evidence does not cap a non-empty answer
def test_a_non_empty_answer_without_evidence_carries_neither(graph): ...  # callers generate
def test_a_failed_evidence_count_over_discloses(graph, monkeypatch): ...  # None -> NEW present, grade unchanged
def test_python_and_typescript_empty_answers_name_their_own_construct(): ...
    # Python empty marker names `getattr`; the TypeScript one == UNVERIFIED_EMPTY, byte for byte
def test_the_successor_is_open_debt_and_the_retired_code_is_not_active(): ...
```

- [ ] **Step 2: Run on the branch base and record the red output.**
- [ ] **Step 3: Implement. Update the four named assertions deliberately; document `unmodelled_invocations` and the successor; CHANGELOG.**
- [ ] **Step 4: Run the full suite.** Expected: PASS.
- [ ] **Step 5: Commit** — `feat(answer): disclose indirect invocation per function; retire python-callback-registration (#182)`

---

### Task 7: Measure: mutants, oracle, invariants

**Files:**
- Create: `F:\Projects\.graphite-releases\phase2-value-refs\notes.md` (evidence, outside the repo, as phase 1 did)

- [ ] **Step 1: Kill each mutant.** Apply it, run the named test, and expect pytest exit 1 (only exit 1 is a kill). Then revert and confirm `git diff --quiet`.

| Mutant | Killed by |
|---|---|
| `build_graph`'s merge reduced to first-wins | `test_a_merged_pair_keeps_each_relations_attributes_in_both_orders` |
| health reads top-level `confidence` | `test_health_reads_the_calls_attributes_whatever_sorts_first` |
| `stats` counts `relation` only | `test_stats_counts_every_relation_of_a_merged_edge` |
| `sites` sorted as strings | `test_sites_are_numerically_ordered` |
| the cap comparison `>` written as `>=` | `test_twenty_lines_carry_no_total` |
| the survivor kept in place, not copied | `test_merge_does_not_change_its_input_and_is_repeatable` |
| the hop `via` dropped | `test_a_reaches_hop_says_how_it_is_reached` |
| the transparent match taken by last segment | `test_a_registering_decorator_is_evidence[@app.cache]` |
| any enclosing class taken, not the innermost | `test_a_same_named_method_of_another_class_is_not_marked` |
| the evidence branch of the successor removed | `test_a_non_empty_answer_for_a_decorated_function_carries_it_with_counts` |
| the empty branch of the successor removed | `test_an_empty_python_answer_carries_the_successor_...` |

- [ ] **Step 2: Oracle.** Run `scripts/pyvalueoracle.py` on graphite at HEAD and on the Django 5.2.7 sdist, as PR #168 did (read its `--help`). Expected: FP = 0 on both and FN unchanged; the control binding still fires.
- [ ] **Step 3: Invariants on a frozen tree.** Build a frozen copy of graphite twice, once with the installed 1.10.0 wheel and once with this branch through the dev venv, and compare the two graphs:
  - node id sets are identical;
  - `calls` edges are identical as (source, target) pairs;
  - per edge, the attributes differ ONLY in `sites`, `sites_total` and `by_relation`;
  - the Python `calls` and `imports` health cells are identical;
  - the `references` count is identical;
  - the size of `graph.json` before and after is reported.

  Repeat on Django 5.2.7.
- [ ] **Step 4: Full suite through the pre-push gate (PR B push, with the operator's go), then CI 17/17.**

**PR B boundary.** Ask the operator for the go to push and open PR B. Release and deploy follow `RELEASING.md`. #182 closes after deploy, on each item re-measured against the installed wheel.
