"""Known-answer tests for `scripts/pyvalueoracle.py` (rounds 303, 362).

The oracle's figures gate the release that ships Python value references
(spec 2026-10-04 §6: no false reference on graphite or Django), so the
instrument and its known answers live here together. Its truth side is
checked against hand-derived CPython answers, its scoring against planted
pairs, and its power against the CONTROL: the first-draft binding, which
binds by name across a file and is known to be wrong. An oracle that reads 0
false references on it sees nothing.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ORACLE_PATH = Path(__file__).parents[1] / "scripts" / "pyvalueoracle.py"


def _load_oracle():
    """Import the oracle from its path; `scripts/` is deliberately not a package."""
    spec = importlib.util.spec_from_file_location("_pyvalueoracle", ORACLE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def oracle():
    return _load_oracle()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


#: Line numbers are load-bearing.
LLM = (
    "class Model:\n"  # 1
    "    def run(self):\n"  # 2
    "        return 1\n"  # 3
    "\n"  # 4
    "\n"  # 5
    "def generate(p):\n"  # 6
    "    return p\n"  # 7
    "\n"  # 8
    "\n"  # 9
    "def warm():\n"  # 10
    "    generate('x')\n"  # 11
)
ROUTES = (
    "import functools\n"  # 1
    "from pkg import llm\n"  # 2
    "from pkg.llm import generate, Model\n"  # 3
    "\n"  # 4
    "\n"  # 5
    "def route_a(loop, p):\n"  # 6
    "    return loop.run(functools.partial(generate, p))\n"  # 7
    "\n"  # 8
    "\n"  # 9
    "def route_b():\n"  # 10
    "    handlers = [llm.generate, Model]\n"  # 11
    "    return handlers\n"  # 12
    "\n"  # 13
    "\n"  # 14
    "def route_c(generate):\n"  # 15
    "    return run(generate)\n"  # 16
    "\n"  # 17
    "\n"  # 18
    "def route_d():\n"  # 19
    "    from pkg.llm import warm\n"  # 20
    "    cb = warm\n"  # 21
    "    return cb\n"  # 22
    "\n"  # 23
    "\n"  # 24
    "def route_e(cb=generate):\n"  # 25
    "    return cb\n"  # 26
    "\n"  # 27
    "\n"  # 28
    "TABLE = {'g': generate}\n"  # 29
)
GENERATE, WARM = "pkg/llm.py:6", "pkg/llm.py:10"
EXPECTED = {
    ("pkg/routes.py:6", GENERATE),  # an argument
    ("pkg/routes.py:10", GENERATE),  # `module.name` in a list
    ("pkg/routes.py:19", WARM),  # a function-local import, assigned
    ("pkg/routes.py:25", GENERATE),  # a default belongs to its function
    ("pkg/routes.py:file", GENERATE),  # a dict value at module level
}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _write(tmp_path / "pkg" / "__init__.py", "")
    _write(tmp_path / "pkg" / "llm.py", LLM)
    _write(tmp_path / "pkg" / "routes.py", ROUTES)
    return tmp_path


def test_truth_is_the_hand_derived_set_of_references(oracle, repo) -> None:
    truth = oracle.truth_references(oracle.load(repo))
    assert set(truth.expected) == EXPECTED


def test_truth_refuses_a_parameter_a_class_and_a_local_value(oracle, repo) -> None:
    truth = oracle.truth_references(oracle.load(repo))
    # `generate` the parameter (16), `cb` the local (22) and the parameter (26)
    # are values; `Model` (11) is a class; `functools.partial` is external.
    assert truth.stats["refused:value"] >= 3
    assert truth.stats["refused:not-a-function"] == 1


def test_the_engine_matches_the_truth_on_the_known_answer_corpus(oracle, repo) -> None:
    report = oracle.measure(repo)
    assert (report["tp"], report["fp"], report["fn"]) == (5, 0, 0)
    assert report["gate"]["passed"] is True
    assert report["selfcheck"]["parse_errors"] == 0


def test_the_control_binding_reports_a_false_reference(oracle, repo) -> None:
    """The oracle has to SEE a wrong binding: file-wide names bind a parameter."""
    report = oracle.measure(repo, binding="first-draft")
    assert report["fp"] >= 1
    assert any("pkg/routes.py:15" in line for line in report["examples"]["fp"])
    assert report["gate"]["passed"] is True  # for a control, passing means it fired


def test_a_planted_pair_is_a_false_reference_and_a_missing_one_a_miss(oracle, repo) -> None:
    truth = oracle.truth_references(oracle.load(repo))
    pairs = {pair: "generate" for pair in EXPECTED}
    del pairs[("pkg/routes.py:6", GENERATE)]
    pairs[("pkg/routes.py:15", GENERATE)] = "generate"  # route_c passes its PARAMETER
    scored = oracle.score(truth, pairs)
    assert scored["fp"] == 1 and scored["fn"] == 1 and scored["tp"] == 4
    assert scored["fn_rate"] == 0.2


def test_a_reexported_function_is_a_named_residual_not_a_miss(oracle, tmp_path) -> None:
    _write(tmp_path / "pkg" / "__init__.py", "from pkg.llm import generate\n")
    _write(tmp_path / "pkg" / "llm.py", LLM)
    _write(tmp_path / "user.py", "from pkg import generate\n\n\ndef use():\n    return [generate]\n")
    truth = oracle.truth_references(oracle.load(tmp_path))
    pair = ("user.py:4", GENERATE)
    assert pair not in truth.expected and pair in truth.allowed
    assert truth.stats["residual:reexport"] == 1
    report = oracle.measure(tmp_path)
    assert report["fp"] == 0 and report["fn"] == 0


def test_uses_outside_a_value_position_are_counted_apart(oracle, tmp_path) -> None:
    _write(
        tmp_path / "mod.py",
        "def deco(f):\n    return f\n\n\n"
        "def target():\n    return 1\n\n\n"
        "@deco\n"
        "def user(x):\n"
        "    if x is target:\n"
        "        return target.__name__\n"
        "    return target()\n",
    )
    truth = oracle.truth_references(oracle.load(tmp_path))
    assert not truth.expected
    assert truth.stats["out-of-scope:decorator"] == 1
    assert truth.stats["out-of-scope:compare"] == 1
    assert truth.stats["out-of-scope:attribute"] == 1


def test_cli_exits_1_when_the_gate_fails_and_writes_the_report(oracle, repo, tmp_path, capsys) -> None:
    out = tmp_path / "report.json"
    assert oracle.main(["measure", str(repo), "--out", str(out)]) == 0
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["tp"] == 5 and "oracle_sha256" in written["engine"]
    # A control that finds nothing is a blind oracle: this corpus has no trap.
    _write(tmp_path / "clean" / "mod.py", "def f():\n    return 1\n\n\ndef g():\n    return [f]\n")
    assert oracle.main(["measure", str(tmp_path / "clean"), "--binding", "first-draft"]) == 1
    capsys.readouterr()


def test_a_function_that_passes_itself_on_is_a_named_residual(oracle, tmp_path) -> None:
    """The built graph keeps no edge from a node to itself, so none is expected."""
    _write(tmp_path / "mod.py", "def walk(items):\n    return list(map(walk, items))\n")
    truth = oracle.truth_references(oracle.load(tmp_path))
    assert not truth.expected
    assert truth.stats["residual:self-reference"] == 1
    assert oracle.measure(tmp_path)["fn"] == 0


def test_a_pair_that_ends_at_one_of_twin_definitions_is_neither_expected_nor_false(oracle, tmp_path) -> None:
    _write(
        tmp_path / "mod.py",
        "def deco(view, flag):\n"  # 1
        "    if flag:\n"  # 2
        "        async def inner():\n"  # 3
        "            return 1\n"  # 4
        "    else:\n"  # 5
        "        def inner():\n"  # 6
        "            return 2\n"  # 7
        "    return wraps(view)(inner)\n",  # 8
    )
    truth = oracle.truth_references(oracle.load(tmp_path))
    assert not truth.expected
    assert truth.twins == {("mod.py:1", "mod.py:3"), ("mod.py:1", "mod.py:6")}
    report = oracle.measure(tmp_path)
    assert (report["fp"], report["fn"], report["held_on_a_twin_definition"]) == (0, 0, 1)


def test_a_missing_scope_oracle_is_named_not_a_traceback(tmp_path, monkeypatch):
    """The oracle alone, without `pyscopeoracle.py` beside it, says which file is missing."""
    lone = tmp_path / "pyvalueoracle.py"
    lone.write_bytes(ORACLE_PATH.read_bytes())
    # The sibling is cached under this name once any test has loaded the oracle.
    monkeypatch.delitem(sys.modules, "_pyscopeoracle_for_values", raising=False)
    spec = importlib.util.spec_from_file_location("_pyvalueoracle_lone", lone)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with pytest.raises(SystemExit) as stopped:
        spec.loader.exec_module(module)
    assert "pyscopeoracle.py is missing" in str(stopped.value)
    assert "_pyscopeoracle_for_values" not in sys.modules
