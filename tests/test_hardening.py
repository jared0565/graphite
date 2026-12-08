"""Hardening tests for graph accuracy and development workflow helpers."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from graphite.cli import main
from graphite.config import Config
from graphite.extract.ast import extract_all
from graphite.analyze import analyze
from graphite.graph import build_graph
from graphite.ingest import IngestError, collect_files
import graphite.git as git_module
import graphite.ingest as ingest_module

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import verify_artifact  # noqa: E402


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class _FakeGitProcess:
    def __init__(self, output: bytes, returncode: int = 0) -> None:
        self.stdout = io.BytesIO(output)
        self.returncode = returncode

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode

    def kill(self) -> None:
        pass


def test_ingest_skips_generated_tooling_and_vendor_dirs(tmp_path: Path) -> None:
    _write(tmp_path / "src" / "app.ts", "export const app = 1;\n")
    _write(tmp_path / "graph-out" / "old.ts", "export const stale = 1;\n")
    _write(tmp_path / ".cache" / "graphite" / "cached.ts", "export const cached = 1;\n")
    _write(tmp_path / "tools" / "graphite" / "src" / "tool.ts", "export const tool = 1;\n")
    _write(tmp_path / "vendor" / "lib.ts", "export const vendor = 1;\n")
    _write(tmp_path / "src" / "__pycache__" / "ignored.py", "x = 1\n")

    rel_paths = [e.rel_path for e in collect_files(tmp_path, Config(include_dotfiles=True))]

    assert "src/app.ts" in rel_paths
    assert "graph-out/old.ts" not in rel_paths
    assert ".cache/graphite/cached.ts" not in rel_paths
    assert "tools/graphite/src/tool.ts" not in rel_paths
    assert "vendor/lib.ts" not in rel_paths
    assert "src/__pycache__/ignored.py" not in rel_paths


def test_ingest_git_enumeration_uses_shared_hardened_runner(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "repository"
    repository_bin = root / "tools-bin"
    trusted_bin = tmp_path / "trusted-bin"
    repository_bin.mkdir(parents=True)
    trusted_bin.mkdir()
    (root / ".git").mkdir()
    _write(root / "src" / "app.py", "value = 1\n")
    fake_name = "git.exe" if os.name == "nt" else "git"
    _write(repository_bin / fake_name, "malicious")
    _write(trusted_bin / fake_name, "trusted")
    if os.name != "nt":
        (repository_bin / fake_name).chmod(0o700)
        (trusted_bin / fake_name).chmod(0o700)
    monkeypatch.setenv("PATH", str(repository_bin) + os.pathsep + str(trusted_bin))
    monkeypatch.setenv("GiT_DiR", "private")
    monkeypatch.setenv("git_index_file", "private")
    calls = []

    def fake_popen(command, **kwargs):
        calls.append((command, kwargs))
        if command[1:] == ["--version"]:
            return _FakeGitProcess(b"git version 2.38.0\n")
        return _FakeGitProcess(b"src/app.py\0")

    monkeypatch.setattr(git_module.subprocess, "Popen", fake_popen)

    entries = collect_files(root, Config())

    assert [entry.rel_path for entry in entries] == ["src/app.py"]
    assert len(calls) == 2
    assert calls[0][0][1:] == ["--version"]
    command, kwargs = calls[1]
    assert Path(command[0]) == (trusted_bin / fake_name).resolve()
    assert command[1:4] == ["--no-optional-locks", "-c", "core.fsmonitor=false"]
    assert command[4:6] == ["-c", f"safe.directory={root.resolve()}"]
    assert command[6:] == [
        "ls-files", "-z", "--cached", "--others", "--exclude-standard"
    ]
    assert kwargs["shell"] is False
    assert {name for name in kwargs["env"] if name.casefold().startswith("git_")} == {
        "GIT_OPTIONAL_LOCKS",
        "GIT_TERMINAL_PROMPT",
    }


def test_git_runner_enumerates_a_differently_owned_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    subprocess.run(
        ["git", "init", "--quiet", str(root)],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    _write(root / "tracked.py", "value = 1\n")
    subprocess.run(
        ["git", "-C", str(root), "add", "tracked.py"],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    different_owner_environment = {
        name: value
        for name, value in os.environ.items()
        if not name.casefold().startswith("git_")
    }
    ownership_test_git_environment = {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": str(tmp_path / "nonexistent-global-git-config"),
        "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1",
    }
    different_owner_environment.update(ownership_test_git_environment)
    baseline = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"],
        env=different_owner_environment,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if baseline.returncode == 0:
        pytest.skip("installed Git does not trigger different-owner protection")
    baseline_diagnostic = baseline.stderr.decode("utf-8", errors="replace").casefold()
    for repository_path in (str(root), root.as_posix()):
        baseline_diagnostic = baseline_diagnostic.replace(
            repository_path.casefold(), "<repository>"
        )
    assert "dubious ownership" in baseline_diagnostic
    assert "safe.directory" in baseline_diagnostic

    original_isolated_environment = git_module._isolated_environment

    def different_owner_isolated_environment() -> dict[str, str]:
        environment = original_isolated_environment()
        environment.update(ownership_test_git_environment)
        return environment

    monkeypatch.setattr(
        git_module, "_isolated_environment", different_owner_isolated_environment
    )

    try:
        result = git_module.GitRunner(root).run(
            ["ls-files", "-z"], timeout_seconds=2
        )
    except git_module.GitUnsupportedVersionError:
        pytest.skip("installed Git does not support protected command configuration")

    assert result.returncode == 0
    assert result.stdout == b"tracked.py\0"


def test_ingest_fails_closed_when_repository_path_has_only_fake_git(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "repository"
    repository_bin = root / "tools-bin"
    repository_bin.mkdir(parents=True)
    (root / ".git").mkdir()
    _write(root / "src" / "app.py", "value = 1\n")
    fake_name = "git.exe" if os.name == "nt" else "git"
    _write(repository_bin / fake_name, "malicious")
    if os.name != "nt":
        (repository_bin / fake_name).chmod(0o700)
    monkeypatch.setenv("PATH", str(repository_bin))

    with pytest.raises(RuntimeError, match="unable to enumerate Git repository safely"):
        collect_files(root, Config())


@pytest.mark.parametrize(
    "failure_mode",
    ["unavailable", "timeout", "output_limit", "nonzero", "malformed", "invalid_utf8"],
)
def test_git_repository_enumeration_failures_abort_without_fallback(
    tmp_path: Path, monkeypatch, failure_mode: str
) -> None:
    root = tmp_path / "repository"
    (root / ".git").mkdir(parents=True)
    _write(root / "ignored" / "secret.env", "SEC" + "RET=private\n")

    class FakeRunner:
        def __init__(self, project_root):
            if failure_mode == "unavailable":
                raise git_module.GitUnavailableError("private")

        def run(self, arguments, *, timeout_seconds, **kwargs):
            if failure_mode == "timeout":
                raise git_module.GitTimeoutError("private")
            if failure_mode == "output_limit":
                error_type = getattr(
                    git_module, "GitOutputLimitError", git_module.GitError
                )
                raise error_type("private")
            if failure_mode == "nonzero":
                return subprocess.CompletedProcess(arguments, 128, b"", b"")
            if failure_mode == "malformed":
                return subprocess.CompletedProcess(arguments, 0, b"missing-nul", b"")
            return subprocess.CompletedProcess(arguments, 0, b"invalid-\xff.py\0", b"")

    def must_not_walk(*args, **kwargs):
        raise AssertionError("Git repository must not use filesystem fallback")

    def must_not_read(*args, **kwargs):
        raise AssertionError("ignored secret must not be read or hashed")

    monkeypatch.setattr(ingest_module, "GitRunner", FakeRunner)
    monkeypatch.setattr(ingest_module, "_walk_files", must_not_walk)
    monkeypatch.setattr(ingest_module, "_is_binary", must_not_read)
    monkeypatch.setattr(ingest_module, "file_hash", must_not_read)

    with pytest.raises(RuntimeError, match="unable to enumerate Git repository safely"):
        collect_files(root, Config(include_dotfiles=True))


def test_non_git_directory_still_uses_filesystem_walk(tmp_path: Path) -> None:
    _write(tmp_path / "src" / "app.py", "value = 1\n")

    assert [entry.rel_path for entry in collect_files(tmp_path, Config())] == [
        "src/app.py"
    ]


def test_a_git_command_that_fails_leaves_a_cause_naming_the_exit_status(
    tmp_path: Path, monkeypatch
) -> None:
    """Git's own text is discarded on purpose -- it embeds paths.

    The exit status is not a path, and it is the only thing left that says
    WHICH failure this was. Without it the enumeration error carried no
    cause at all, and a daemon that failed every snapshot could not say why
    (#113).
    """
    root = tmp_path / "repository"
    (root / ".git").mkdir(parents=True)
    _write(root / "src" / "app.py", "value = 1\n")

    class FakeRunner:
        def __init__(self, project_root):
            assert project_root == root.resolve()

        def run(self, arguments, *, timeout_seconds, **kwargs):
            return subprocess.CompletedProcess(arguments, 128, b"", b"")

    monkeypatch.setattr(ingest_module, "GitRunner", FakeRunner)

    with pytest.raises(RuntimeError, match="unable to enumerate Git repository safely") as caught:
        collect_files(root, Config())

    cause = caught.value.__cause__
    assert cause is not None
    assert "exit_128" in cause.diagnostic()


def test_nested_path_inside_git_repository_fails_closed_without_walk(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / ".git").mkdir()
    nested = tmp_path / "nested"
    _write(nested / "ignored" / "secret.env", "SEC" + "RET=private\n")

    def must_not_walk(*args, **kwargs):
        raise AssertionError("nested Git root must not use filesystem walk")

    def must_not_read(*args, **kwargs):
        raise AssertionError("nested ignored file must not be read or hashed")

    monkeypatch.setattr(ingest_module, "_walk_files", must_not_walk)
    monkeypatch.setattr(ingest_module, "_is_binary", must_not_read)
    monkeypatch.setattr(ingest_module, "file_hash", must_not_read)

    with pytest.raises(IngestError, match="nested Git roots are unsupported"):
        collect_files(nested, Config(include_dotfiles=True))


def test_the_enclosing_git_root_is_the_nearest_directory_that_holds_git(tmp_path: Path) -> None:
    """The one definition of "the repository this path is in". The refusal above
    and the agent hooks both read it (#80), so they cannot come to disagree
    about which directory a build can run in."""
    outer = tmp_path / "outer"
    inner = outer / "vendor" / "inner"
    (outer / ".git").mkdir(parents=True)
    (inner / "lib").mkdir(parents=True)
    _write(inner / ".git", "gitdir: elsewhere\n")  # a linked worktree, or a submodule

    assert ingest_module.enclosing_git_root(outer) == outer
    assert ingest_module.enclosing_git_root(outer / "vendor") == outer
    assert ingest_module.enclosing_git_root(inner) == inner
    assert ingest_module.enclosing_git_root(inner / "lib") == inner
    assert ingest_module.enclosing_git_root(tmp_path / "plain" / "dir") is None


def test_git_enumeration_applies_max_files_before_returning_paths(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "repository"
    (root / ".git").mkdir(parents=True)
    for index in range(5):
        _write(root / f"file-{index}.py", f"value = {index}\n")

    class FakeRunner:
        def __init__(self, project_root):
            assert project_root == root.resolve()

        def run(self, arguments, *, timeout_seconds, **kwargs):
            return subprocess.CompletedProcess(
                arguments,
                0,
                b"file-0.py\0file-1.py\0..\\record-beyond-cap.py\0",
                b"",
            )

    monkeypatch.setattr(ingest_module, "GitRunner", FakeRunner)

    assert ingest_module._git_ls_files(root.resolve(), max_files=2) == [
        "file-0.py",
        "file-1.py",
    ]


@pytest.mark.parametrize(
    ("max_files", "expected"),
    [
        (1, ["src/app.py"]),
        (2, ["src/app.py", "src/next.py"]),
        (
            3,
            [
                "custom-artifacts-source/kept.py",
                "src/app.py",
                "src/next.py",
            ],
        ),
    ],
)
def test_git_max_files_counts_only_eligible_ingest_paths(
    tmp_path: Path, monkeypatch, max_files: int, expected: list[str]
) -> None:
    root = tmp_path / "repository"
    (root / ".git").mkdir(parents=True)
    ordered_paths = [
        "custom-artifacts/generated.py",
        "custom-cache/cached.py",
        ".hidden.py",
        "vendor/lib.py",
        "build/generated.py",
        "assets/image.png",
        "src/app.py",
        "src/next.py",
        "custom-artifacts-source/kept.py",
    ]
    for path in ordered_paths:
        _write(root / path, "value = 1\n")

    class FakeRunner:
        def __init__(self, project_root):
            assert project_root == root.resolve()

        def run(self, arguments, *, timeout_seconds, **kwargs):
            output = "\0".join(ordered_paths).encode("utf-8") + b"\0"
            return subprocess.CompletedProcess(arguments, 0, output, b"")

    hashed: list[str] = []

    def record_hash(path: Path) -> str:
        hashed.append(path.relative_to(root).as_posix())
        return "hash"

    monkeypatch.setattr(ingest_module, "GitRunner", FakeRunner)
    monkeypatch.setattr(ingest_module, "_is_binary", lambda _path: False)
    monkeypatch.setattr(ingest_module, "file_hash", record_hash)

    entries = collect_files(
        root,
        Config(
            output_dir=root / "custom-artifacts",
            cache_dir=root / "custom-cache",
            max_files=max_files,
        ),
    )

    assert [entry.rel_path for entry in entries] == expected
    assert sorted(hashed) == expected


def test_walk_max_files_stops_iteration_before_materializing_all_paths(
    tmp_path: Path, monkeypatch
) -> None:
    _write(tmp_path / "first.py", "first = 1\n")
    _write(tmp_path / "second.py", "second = 2\n")

    def bounded_walk(*args, **kwargs):
        yield "first.py"
        yield "second.py"
        raise AssertionError("walk iterated beyond max_files")

    monkeypatch.setattr(ingest_module, "_walk_files", bounded_walk)

    entries = collect_files(tmp_path, Config(max_files=2))

    assert [entry.rel_path for entry in entries] == ["first.py", "second.py"]


def test_git_file_listing_rejects_invalid_utf8(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "repository"
    (root / ".git").mkdir(parents=True)

    class FakeRunner:
        def __init__(self, project_root):
            assert project_root == root.resolve()

        def run(self, arguments, *, timeout_seconds):
            return subprocess.CompletedProcess(arguments, 0, b"invalid-\xff.py\0", b"")

    monkeypatch.setattr(ingest_module, "GitRunner", FakeRunner)

    with pytest.raises(RuntimeError, match="unable to enumerate Git repository safely"):
        ingest_module._git_ls_files(root.resolve())


@pytest.mark.skipif(os.name != "nt", reason="Windows native path containment")
@pytest.mark.parametrize(
    "hostile_path",
    [r"..\secret.py", r"C:\secret.py", r"\\server\share\secret.py"],
)
def test_git_file_listing_rejects_windows_escape_paths(
    tmp_path: Path, monkeypatch, hostile_path: str
) -> None:
    root = tmp_path / "repository"
    (root / ".git").mkdir(parents=True)

    class FakeRunner:
        def __init__(self, project_root):
            assert project_root == root.resolve()

        def run(self, arguments, *, timeout_seconds):
            return subprocess.CompletedProcess(
                arguments, 0, hostile_path.encode("utf-8") + b"\0", b""
            )

    monkeypatch.setattr(ingest_module, "GitRunner", FakeRunner)

    with pytest.raises(RuntimeError, match="unable to enumerate Git repository safely"):
        ingest_module._git_ls_files(root.resolve())


@pytest.mark.skipif(os.name == "nt", reason="POSIX literal backslash behavior")
def test_git_file_listing_preserves_safe_posix_literal_backslash(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "repository"
    (root / ".git").mkdir(parents=True)
    _write(root / r"..\secret.py", "safe literal filename\n")

    class FakeRunner:
        def __init__(self, project_root):
            assert project_root == root.resolve()

        def run(self, arguments, *, timeout_seconds):
            return subprocess.CompletedProcess(arguments, 0, b"..\\secret.py\0", b"")

    monkeypatch.setattr(ingest_module, "GitRunner", FakeRunner)

    assert ingest_module._git_ls_files(root.resolve()) == [r"..\secret.py"]


def test_collect_files_never_reads_git_listed_symlink_outside_root(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "repository"
    outside = tmp_path / "secret.py"
    link = root / "linked.py"
    (root / ".git").mkdir(parents=True)
    _write(root / "src" / "safe.py", "safe = True\n")
    _write(outside, "secret = True\n")
    try:
        link.symlink_to(outside)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")

    class FakeRunner:
        def __init__(self, project_root):
            assert project_root == root.resolve()

        def run(self, arguments, *, timeout_seconds):
            return subprocess.CompletedProcess(arguments, 0, b"linked.py\0", b"")

    def guarded_binary(path: Path) -> bool:
        assert path.resolve() != outside.resolve()
        return False

    def guarded_hash(path: Path) -> str:
        assert path.resolve() != outside.resolve()
        return "safe-hash"

    monkeypatch.setattr(ingest_module, "GitRunner", FakeRunner)
    monkeypatch.setattr(
        ingest_module,
        "_walk_files",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("unsafe Git record must not fall back to filesystem walk")
        ),
    )
    monkeypatch.setattr(ingest_module, "_is_binary", guarded_binary)
    monkeypatch.setattr(ingest_module, "file_hash", guarded_hash)

    with pytest.raises(RuntimeError, match="unable to enumerate Git repository safely"):
        collect_files(root, Config())


def test_collect_files_final_boundary_rejects_symlink_escape(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "repository"
    outside = tmp_path / "secret.py"
    link = root / "linked.py"
    root.mkdir()
    _write(outside, "secret = True\n")
    try:
        link.symlink_to(outside)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")

    monkeypatch.setattr(
        ingest_module, "_git_ls_files", lambda _root, **_kwargs: ["linked.py"]
    )

    def must_not_read(_path: Path):
        raise AssertionError("external file must not be read or hashed")

    monkeypatch.setattr(ingest_module, "_is_binary", must_not_read)
    monkeypatch.setattr(ingest_module, "file_hash", must_not_read)

    assert collect_files(root, Config()) == []


def test_internal_symlink_keeps_distinct_identity_in_git_and_walk_modes(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "repository"
    target = root / "src" / "app.py"
    alias = root / "alias.py"
    (root / ".git").mkdir(parents=True)
    _write(target, "value = 1\n")
    try:
        alias.symlink_to(target)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")

    class FakeRunner:
        def __init__(self, project_root):
            assert project_root == root.resolve()

        def run(self, arguments, *, timeout_seconds):
            return subprocess.CompletedProcess(
                arguments, 0, b"alias.py\0src/app.py\0", b""
            )

    monkeypatch.setattr(ingest_module, "GitRunner", FakeRunner)

    assert ingest_module._git_ls_files(root.resolve()) == [
        "alias.py",
        "src/app.py",
    ]
    assert [entry.rel_path for entry in collect_files(root, Config())] == [
        "alias.py",
        "src/app.py",
    ]

    monkeypatch.setattr(
        ingest_module, "_git_ls_files", lambda _root, **_kwargs: None
    )

    assert [entry.rel_path for entry in collect_files(root, Config())] == [
        "alias.py",
        "src/app.py",
    ]


def test_filesystem_fallback_prunes_dynamic_dirs_by_component_prefix(tmp_path: Path) -> None:
    output_dir = tmp_path / "nested" / "custom-artifacts"
    cache_dir = tmp_path / "state" / "custom-cache"
    _write(tmp_path / "src" / "app.py", "value = 1\n")
    _write(output_dir / "graph.json", "{}\n")
    _write(output_dir / "nested" / "generated.py", "value = 2\n")
    _write(cache_dir / "cached.py", "value = 3\n")
    _write(tmp_path / "nested" / "custom-artifacts-source" / "kept.py", "value = 4\n")

    entries = collect_files(
        tmp_path,
        Config(output_dir=output_dir, cache_dir=cache_dir, include_dotfiles=True),
    )

    assert [entry.rel_path for entry in entries] == [
        "nested/custom-artifacts-source/kept.py",
        "src/app.py",
    ]


def test_relative_dynamic_dirs_resolve_from_process_cwd(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "project"
    _write(root / "src" / "app.py", "value = 1\n")
    _write(root / "custom-artifacts" / "graph.json", "{}\n")
    _write(root / "custom-cache" / "cached.py", "value = 2\n")
    _write(root / "custom-artifacts-source" / "kept.py", "value = 3\n")
    monkeypatch.chdir(tmp_path)

    entries = collect_files(
        root,
        Config(
            output_dir=Path("project/custom-artifacts"),
            cache_dir=Path("project/custom-cache"),
            include_dotfiles=True,
        ),
    )

    assert [entry.rel_path for entry in entries] == [
        "custom-artifacts-source/kept.py",
        "src/app.py",
    ]


def test_dynamic_dirs_outside_root_and_root_itself_do_not_exclude_sources(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    _write(root / "src" / "app.py", "value = 1\n")

    entries = collect_files(
        root,
        Config(output_dir=root, cache_dir=tmp_path / "outside-cache"),
    )

    assert [entry.rel_path for entry in entries] == ["src/app.py"]


def test_custom_output_and_cache_never_self_ingest_or_make_review_stale(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    root = tmp_path / "repository"
    output_dir = root / "custom-artifacts"
    cache_dir = root / "custom-cache"
    _write(root / "src" / "app.py", "value = 1\n")
    _write(root / "custom-artifacts-source" / "kept.py", "value = 2\n")
    subprocess.run(
        ["git", "init"],
        cwd=root,
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    monkeypatch.chdir(root)
    common = [
        "--output-dir",
        str(output_dir),
        "--cache-dir",
        str(cache_dir),
        "--typescript-resolver",
        "disabled",
    ]

    assert main([*common, "build", str(root)]) == 0
    capsys.readouterr()
    assert main(
        [
            *common,
            "review-changes",
            str(root),
            "src/app.py",
            "--graph-json",
            "custom-artifacts/graph.json",
            "--json",
        ]
    ) == 0

    review = json.loads(capsys.readouterr().out)
    assert review["graph"]["status"]["stale"] is False

    assert main([*common, "build", str(root)]) == 0
    capsys.readouterr()
    manifest = json.loads((output_dir / ".graphite_manifest.json").read_text(encoding="utf-8"))
    graph_bundle = json.loads((output_dir / "graph.json").read_text(encoding="utf-8"))
    manifest_paths = {item["rel_path"] for item in manifest["files"]}
    graph_source_paths = {
        item["source_file"]
        for item in graph_bundle["nodes"]
        if isinstance(item.get("source_file"), str)
    }

    assert "custom-artifacts-source/kept.py" in manifest_paths
    assert all(not path.startswith("custom-artifacts/") for path in manifest_paths)
    assert all(not path.startswith("custom-cache/") for path in manifest_paths)
    assert all(not path.startswith("custom-artifacts/") for path in graph_source_paths)
    assert all(not path.startswith("custom-cache/") for path in graph_source_paths)


def test_ts_import_resolution_handles_index_files_and_tsconfig_paths(tmp_path: Path) -> None:
    _write(tmp_path / "tsconfig.json", json.dumps({"compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["src/lib/*"]}}}))
    _write(tmp_path / "src" / "util" / "index.ts", "export const util = 1;\n")
    _write(tmp_path / "src" / "lib" / "service.ts", "export const service = 1;\n")
    _write(
        tmp_path / "src" / "app.ts",
        "import { util } from './util';\nimport { service } from '@lib/service';\nexport function run() { return util + service; }\n",
    )

    entries = collect_files(tmp_path, Config())
    result = extract_all(entries, Config(workers=1, typescript_resolver="disabled", cache_dir=tmp_path / ".cache" / "graphite"))
    imports = {(e["source"], e["target"], e["relation"], e.get("confidence")) for e in result.edges if e["relation"] == "imports"}

    assert ("src_app_ts", "src_util_index_ts", "imports", "EXACT_IMPORT") in imports
    assert ("src_app_ts", "src_lib_service_ts", "imports", "EXACT_IMPORT") in imports


def test_ts_call_noise_filter_keeps_local_calls_and_drops_builtin_member_calls(tmp_path: Path) -> None:
    _write(
        tmp_path / "src" / "app.ts",
        "const items = [1, 2];\nfunction localHelper() { return 1; }\nexport function run() { items.map(x => x); JSON.parse('{}'); console.log(localHelper()); }\n",
    )

    entries = collect_files(tmp_path, Config())
    result = extract_all(entries, Config(workers=1, typescript_resolver="disabled", cache_dir=tmp_path / ".cache" / "graphite"))
    call_targets = {e["target"] for e in result.edges if e["relation"] == "calls"}

    assert "src_app_ts_localhelper_436bcc" in call_targets
    assert "src_app_ts_items_map" not in call_targets
    assert "src_app_ts_json_parse" not in call_targets
    assert "src_app_ts_console_log" not in call_targets


def test_check_reports_fresh_and_then_stale_changed_file(tmp_path: Path, monkeypatch, capsys) -> None:
    _write(tmp_path / "src" / "app.ts", "export const app = 1;\n")
    monkeypatch.chdir(tmp_path)

    assert main(["build", "."]) == 0
    capsys.readouterr()

    assert main(["check", ".", "--json"]) == 0
    fresh = json.loads(capsys.readouterr().out)
    assert fresh["stale"] is False

    _write(tmp_path / "src" / "app.ts", "export const app = 2;\n")
    assert main(["check", ".", "--json"]) == 1
    stale = json.loads(capsys.readouterr().out)
    assert stale["stale"] is True
    assert "src/app.ts" in stale["changed"]


def test_check_names_engine_staleness_reason_without_json(tmp_path: Path, monkeypatch, capsys) -> None:
    _write(tmp_path / "src" / "app.ts", "export const app = 1;\n")
    monkeypatch.chdir(tmp_path)
    assert main(["build", "."]) == 0
    capsys.readouterr()

    manifest_path = tmp_path / "graph-out" / ".graphite_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["engine"] = "stale-engine-identity"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    assert main(["check", "."]) == 1
    out = capsys.readouterr().out
    assert "graph is stale" in out
    assert "engine_changed" in out


def _downgrade_the_recorded_engine_version(tmp_path: Path) -> str:
    """Make the graph's recorded engine identity differ ONLY in its version.

    The 1.7.0 pre-push gate hit exactly this shape: `check` reported the
    graph stale with the reason `engine_changed` and no file difference at
    all, so the actor could not be named. Returns the real version.
    """
    manifest_path = tmp_path / "graph-out" / ".graphite_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    engine = manifest["engine"]
    real_version = engine["version"]
    manifest["engine"] = {**engine, "version": "1.0.0"}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return real_version


def test_check_json_names_the_part_of_the_engine_that_moved(tmp_path: Path, monkeypatch, capsys) -> None:
    """`engine_changed` said THAT the engine moved, never WHICH part of it."""
    _write(tmp_path / "src" / "app.ts", "export const app = 1;\n")
    monkeypatch.chdir(tmp_path)
    assert main(["build", "."]) == 0
    capsys.readouterr()
    real_version = _downgrade_the_recorded_engine_version(tmp_path)

    assert main(["check", ".", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)

    assert payload["reason"] == "engine_changed"
    assert payload["engine_delta"]["changed"] == ["version"]
    assert payload["engine_delta"]["previous"] == {"version": "1.0.0"}
    assert payload["engine_delta"]["current"] == {"version": real_version}


def _tamper_a_recorded_engine_file(tmp_path: Path, name: str) -> None:
    """Make the manifest's record of ONE engine file differ from the engine.

    This is the state a real edit leaves behind: the manifest holds the hash
    the file had when the graph was built, and the file on disk holds the hash
    it has now. The recorded identity is downgraded separately, so the check
    reaches the engine-changed path at all.
    """
    manifest_path = tmp_path / "graph-out" / ".graphite_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    recorded = dict(manifest["engine_files"])
    recorded[name] = "0" * 64
    manifest["engine_files"] = recorded
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")


def test_check_names_the_engine_file_that_moved(tmp_path: Path, monkeypatch, capsys) -> None:
    """The actor, named.

    `engine_changed` said the engine moved and listed no files: the
    repository's diff covers the repository, and the fingerprint covers the
    engine's own package directory, so the file that moved was in neither.
    The 1.7.0 pre-push gate hit exactly this and could say nothing about what
    had moved.
    """
    _write(tmp_path / "src" / "app.ts", "export const app = 1;\n")
    monkeypatch.chdir(tmp_path)
    assert main(["build", "."]) == 0
    capsys.readouterr()
    _downgrade_the_recorded_engine_version(tmp_path)
    _tamper_a_recorded_engine_file(tmp_path, "engine_identity.py")

    assert main(["check", ".", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)

    assert payload["reason"] == "engine_changed"
    assert payload["engine_files"]["changed"] == ["engine_identity.py"]
    assert payload["engine_files"]["added"] == []
    assert payload["engine_files"]["removed"] == []
    # The repository's own lists stay empty -- the file that moved is not in
    # the repository, which is the whole reason the actor was unnameable.
    assert payload["changed"] == []


def test_check_reports_no_moved_engine_file_when_the_inventory_agrees(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """The falsifiability guard for the test above.

    The diff is not always non-empty: with the inventory in agreement, the
    engine has still moved and no file is named.
    """
    _write(tmp_path / "src" / "app.ts", "export const app = 1;\n")
    monkeypatch.chdir(tmp_path)
    assert main(["build", "."]) == 0
    capsys.readouterr()
    _downgrade_the_recorded_engine_version(tmp_path)

    assert main(["check", ".", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)

    assert payload["reason"] == "engine_changed"
    assert payload["engine_files"] == {"added": [], "changed": [], "removed": []}


def test_check_reports_an_absent_inventory_rather_than_an_empty_one(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """A manifest written before the inventory was recorded cannot answer.

    "No file changed" and "we do not know" are different claims, and only the
    second one is true here.
    """
    _write(tmp_path / "src" / "app.ts", "export const app = 1;\n")
    monkeypatch.chdir(tmp_path)
    assert main(["build", "."]) == 0
    capsys.readouterr()
    _downgrade_the_recorded_engine_version(tmp_path)
    manifest_path = tmp_path / "graph-out" / ".graphite_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.pop("engine_files")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    assert main(["check", ".", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)

    assert payload["reason"] == "engine_changed"
    assert payload["engine_files"] is None


def test_the_manifest_records_the_engine_file_inventory(tmp_path: Path, monkeypatch) -> None:
    """Without a recorded inventory there is nothing to diff against."""
    _write(tmp_path / "src" / "app.ts", "export const app = 1;\n")
    monkeypatch.chdir(tmp_path)
    assert main(["build", "."]) == 0

    manifest_path = tmp_path / "graph-out" / ".graphite_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    inventory = manifest["engine_files"]

    assert "engine_identity.py" in inventory
    assert all(not name.startswith(("/", "\\")) for name in inventory)
    assert all(len(digest) == 64 for digest in inventory.values())


def test_check_names_the_part_of_the_engine_that_moved_without_json(tmp_path: Path, monkeypatch, capsys) -> None:
    """The short form says it too: which part, and what it moved from and to."""
    _write(tmp_path / "src" / "app.ts", "export const app = 1;\n")
    monkeypatch.chdir(tmp_path)
    assert main(["build", "."]) == 0
    capsys.readouterr()
    real_version = _downgrade_the_recorded_engine_version(tmp_path)

    assert main(["check", "."]) == 1
    out = capsys.readouterr().out

    assert "engine identity moved" in out
    assert f"version: 1.0.0 -> {real_version}" in out


def test_check_json_carries_no_engine_delta_when_the_graph_is_fresh(tmp_path: Path, monkeypatch, capsys) -> None:
    """A delta that is always there would be a delta nobody reads."""
    _write(tmp_path / "src" / "app.ts", "export const app = 1;\n")
    monkeypatch.chdir(tmp_path)
    assert main(["build", "."]) == 0
    capsys.readouterr()

    assert main(["check", ".", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["stale"] is False
    assert "engine_delta" not in payload


def test_check_ignore_engine_reports_source_drift_only(tmp_path: Path, monkeypatch, capsys) -> None:
    _write(tmp_path / "src" / "app.ts", "export const app = 1;\n")
    monkeypatch.chdir(tmp_path)
    assert main(["build", "."]) == 0
    capsys.readouterr()

    manifest_path = tmp_path / "graph-out" / ".graphite_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["engine"] = "stale-engine-identity"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    # Engine drift alone is ignored: sources unchanged -> fresh, exit 0.
    assert main(["check", ".", "--ignore-engine"]) == 0
    assert "graph is fresh" in capsys.readouterr().out

    # Source drift still fails under --ignore-engine, with the reason named.
    _write(tmp_path / "src" / "app.ts", "export const app = 2;\n")
    assert main(["check", ".", "--ignore-engine"]) == 1
    out = capsys.readouterr().out
    assert "graph is stale (source changes)" in out
    assert "src/app.ts" in out


def test_impact_suggests_reverse_dependencies_and_likely_tests(tmp_path: Path, monkeypatch, capsys) -> None:
    _write(tmp_path / "src" / "store.ts", "export function readStore() { return 1; }\n")
    _write(tmp_path / "src" / "jobs.ts", "import { readStore } from './store';\nexport function runJob() { return readStore(); }\n")
    _write(tmp_path / "tests" / "store.test.ts", "import { readStore } from '../src/store';\ntest('store', () => readStore());\n")
    _write(tmp_path / "tests" / "jobs.test.ts", "import { runJob } from '../src/jobs';\ntest('jobs', () => runJob());\n")
    monkeypatch.chdir(tmp_path)

    assert main(["build", "."]) == 0
    capsys.readouterr()

    assert main(["impact", "src/store.ts", "--graph-json", "graph-out/graph.json", "--json"]) == 0
    impact = json.loads(capsys.readouterr().out)

    assert "src/jobs.ts" in impact["impacted_files"]
    assert "tests/store.test.ts" in impact["likely_tests"]
    assert "tests/jobs.test.ts" in impact["likely_tests"]


def test_analysis_rankings_ignore_external_import_nodes() -> None:
    graph = build_graph(
        nodes=[
            {"id": "src_app_ts", "kind": "file", "name": "app.ts", "source_file": "src/app.ts"},
            {"id": "src_store_ts", "kind": "file", "name": "store.ts", "source_file": "src/store.ts"},
            {"id": "src_store_ts_read", "kind": "function", "name": "read", "source_file": "src/store.ts"},
        ],
        edges=[
            {"source": "src_app_ts", "target": "vitest", "relation": "imports", "source_file": "src/app.ts", "confidence": "EXTERNAL_IMPORT"},
            {"source": "src_app_ts", "target": "src_store_ts", "relation": "imports", "source_file": "src/app.ts", "confidence": "EXACT_IMPORT"},
            {"source": "src_store_ts", "target": "src_store_ts_read", "relation": "contains", "source_file": "src/store.ts"},
        ],
    )

    report = analyze(graph, top_n=5)

    assert "vitest" not in {item["id"] for item in report["god_nodes"]}
    assert "vitest" not in {item["id"] for item in report["orphans"]}
    assert all(item["target"] != "vitest" for item in report["surprising_connections"])


# --- zero-arg super() inside a slots dataclass (graphite portability matrix) ---


def test_no_slots_dataclass_uses_zero_arg_super() -> None:
    """`@dataclass(slots=True)` REBUILDS the class, so the `__class__` cell that
    zero-arg `super()` closes over still points at the pre-slots class. Calling
    `super()` from such a method raises

        TypeError: super(type, obj): obj must be an instance or subtype of type

    on Python 3.11 and 3.12. CPython fixed it in 3.13 -- dated empirically by the
    portability matrix, which failed 11 tests on windows-py3.11 and py3.12 and
    passed on py3.13 and py3.14, same OS and same code.

    That is why this is an AST invariant rather than a runtime test: on the 3.14
    the gate runs, the broken form works, so a runtime test could never catch a
    reintroduction. `ApprovedRoutePool.to_dict` carried it and nobody noticed for
    as long as CI ran one Python version.

    Fix is the explicit two-arg form: the class name resolves through the module
    global at call time, which IS the rebuilt class.
    """
    import ast

    offenders = []
    for path in sorted(Path(__file__).parents[1].joinpath("src").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.ClassDef):
                continue
            if not any(
                isinstance(dec, ast.Call)
                and any(
                    kw.arg == "slots" and isinstance(kw.value, ast.Constant) and kw.value.value is True
                    for kw in dec.keywords
                )
                for dec in node.decorator_list
            ):
                continue
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Name)
                    and sub.func.id == "super"
                    and not sub.args
                ):
                    offenders.append(f"{path.name}:{sub.lineno} in {node.name}")

    assert offenders == [], (
        "zero-arg super() inside a slots=True dataclass breaks on Python 3.11/3.12; "
        f"use super(<ClassName>, self) instead: {offenders}"
    )


def test_every_textual_subprocess_call_declares_an_error_handler() -> None:
    """`text=True` without `errors=` can raise inside subprocess's reader thread.

    That is not a normal exception. The decode happens on a worker thread, so the
    `UnicodeDecodeError` is raised THERE: the thread dies, `.stdout` comes back
    `None`, and the child's own returncode is still 0 -- so every `check`
    branch sees success and hands `None` to a caller whose annotation promises
    `str`. The crash then surfaces somewhere else entirely.

    Observed live, not hypothesised: `graphite channel report` died with
    `'NoneType' object has no attribute 'startswith'` inside `parse_round`,
    three frames from the cause, because Windows decoded git's UTF-8 round body
    as cp1252 and choked on byte 0x8f.

    Mechanical on purpose. The defect is invisible at the call site, costs one
    keyword to avoid, and cannot be caught by reviewing the frame it blows up
    in. `encoding=` is deliberately NOT required: `daemon_health` reads
    `powershell.exe`, whose output follows the console codepage rather than
    UTF-8, so forcing a codec there would be wrong. Totality is the invariant.
    """
    import ast

    offenders = []
    for path in sorted(Path("src").rglob("*.py")):
        # `ast`, not a text scan: `channel.py` embeds the commit-msg hook's
        # Python as a STRING, and a regex would count it as a call site.
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = getattr(func, "attr", None) or getattr(func, "id", None)
            if name not in {"run", "Popen"}:
                continue
            if getattr(getattr(func, "value", None), "id", None) != "subprocess":
                continue
            kwargs = {kw.arg for kw in node.keywords}
            textual = kwargs & {"text", "universal_newlines", "encoding"}
            if textual and "errors" not in kwargs:
                offenders.append(f"{path}:{node.lineno}")

    assert not offenders, (
        "textual subprocess call(s) with no `errors=`; a decode failure here "
        f"returns None instead of raising: {offenders}"
    )


def test_every_in_source_graphite_launch_isolates_sys_path() -> None:
    """`python -m graphite ...` puts the CWD at `sys.path[0]`.

    Every launch below runs with a CONSUMER's repo root as cwd, so a `graphite.py`
    -- or a `graphite/` directory -- planted there beats the installed package.
    A module-shaped shadow RUNS before it errors, so "it would crash" is not a
    mitigation.

    `-B` is NOT the fix and reading it as one is the trap this test exists for:
    it suppresses bytecode writing and does nothing to `sys.path`. Measured with
    a decoy on 2026-08-06 -- `python -B -m graphite --version` printed
    `SHADOW EXECUTED`; only `-P` did not.

    This closes a chain-of-custody gap, not a fresh hole. The git-hook
    trampoline was already fixed to launch `graphite.hook_entry` under `-P`
    (`b803493`), and `hook_entry` then re-spawned `python -B -m graphite build`
    with the repo root as cwd -- handing back, one hop later, exactly what the
    trampoline had just protected. It fires on every commit in every onboarded
    repo.

    Scanning list literals rather than `subprocess` calls specifically, because
    two of these go through `spawn_detached`, which is not a subprocess call at
    all -- scoping by call shape is how the earlier sweeps missed surfaces.
    """
    import ast

    offenders = []
    for path in sorted(Path("src").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.List):
                continue
            items = [e.value if isinstance(e, ast.Constant) else None for e in node.elts]
            if "-m" not in items:
                continue
            target = items[items.index("-m") + 1] if items.index("-m") + 1 < len(items) else None
            if not isinstance(target, str) or not target.startswith("graphite"):
                continue
            if "-P" not in items:
                offenders.append(f"{path}:{node.lineno} -> {target}")

    assert not offenders, (
        "in-source graphite launch(es) without `-P`; a repo-local graphite.py "
        f"at the cwd would win: {offenders}"
    )


def test_no_shipped_source_hardcodes_a_developer_machine_path() -> None:
    """A path from the machine that wrote the code is wrong on every other one.

    Found by actually inspecting a built artifact rather than by reading code:
    `_TYPESCRIPT_REMEDIATION` shipped

        Validate package: node C:/Users/<user>/atlas/Codex/.codex_state/...

    in the wheel, as user-facing advice from `graphite doctor`. It names another
    tool's transient state directory on one machine, so everywhere else it sends
    the reader to a file that does not exist -- and it puts a username into a
    distributable archive. RELEASING.md makes absolute developer paths in an
    artifact a stop condition; nothing enforced it.

    A text scan rather than an `ast` walk over string constants, deliberately: a
    developer path in a COMMENT ships in the sdist exactly the same way, so
    restricting this to literals would leave the archive just as dirty.

    It covers everything the SDIST ships, not just `src/`. The archive carries
    the tests and the scripts as well, and the release gate applies this same
    rule to the built artifacts -- one implementation, imported from
    `scripts/verify_artifact.py`, so the tree check and the artifact check
    cannot drift apart and leave the archive dirty while the tree reads clean.
    """
    import tomllib

    root = Path(__file__).parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    include = project["tool"]["hatch"]["build"]["targets"]["sdist"]["include"]

    shipped: list[Path] = []
    for item in include:
        candidate = root / str(item).lstrip("/")
        if candidate.is_dir():
            shipped.extend(
                path
                for path in sorted(candidate.rglob("*"))
                if path.is_file() and "__pycache__" not in path.parts
            )
        elif candidate.is_file():
            shipped.append(candidate)

    offenders = []
    for path in shipped:
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for found in verify_artifact.developer_paths(text):
            offenders.append(f"{path.relative_to(root).as_posix()}: {found}")

    assert not offenders, (
        "shipped source hardcodes a path from one developer's machine; it is "
        f"wrong everywhere else and leaks into every built artifact: {offenders}"
    )


def test_the_package_declares_a_license_and_ships_the_file() -> None:
    """Absence of a license is the silent case, which is why it lasted 662 commits.

    Nothing warns you: the build succeeds, the wheel installs, the tests pass.
    But with no `[project].license` and no LICENSE file, the default is
    all-rights-reserved -- so the artifact cannot legally be redistributed, and
    the one state that needs flagging is the one that produces no output.

    Checks the declaration and the FILE together. `license` alone states terms
    nobody receives; `license-files` is what actually puts LICENSE inside the
    wheel and sdist. Verified against a real build: the wheel carries
    `License-Expression`, `License-File`, and
    `graphite-VERSION.dist-info/licenses/LICENSE`.

    The deprecated `License :: OSI Approved :: ...` classifier is asserted
    ABSENT. Measured, not assumed -- and the first version of this docstring had
    it wrong: adding one back and building gives **exit 0** on hatchling 1.31.0,
    so it does not break this toolchain today. Setuptools >= 77 does reject the
    combination, which makes it a portability hazard rather than a live break.
    The reason to forbid it here is that two declarations of the same fact drift
    apart, and PEP 639 already picked which one wins.
    """
    import tomllib

    root = Path(__file__).parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]

    expression = project.get("license")
    assert isinstance(expression, str) and expression.strip(), (
        "no `[project].license` SPDX expression; the package defaults to "
        "all-rights-reserved and is not redistributable"
    )

    declared = project.get("license-files") or []
    assert declared, "`license-files` missing, so LICENSE is never packaged"

    stale = [c for c in project.get("classifiers", []) if c.startswith("License ::")]
    assert not stale, (
        "deprecated license classifier alongside an SPDX `license` field; this "
        f"makes the build fail rather than merely being redundant: {stale}"
    )

    for name in declared:
        path = root / name
        assert path.is_file(), f"`license-files` names a file that does not exist: {name}"
        text = path.read_text(encoding="utf-8")
        assert "Copyright" in text, f"{name} carries no copyright line"
        assert len(text.split()) > 50, f"{name} is too short to be a real license"


def test_the_packaged_version_is_read_from_the_source_of_truth() -> None:
    """Nothing else in this suite exercises a build, so a broken version source
    is invisible until someone installs.

    `pyproject.toml` declares `dynamic = ["version"]` and points hatchling at
    `src/graphite/__init__.py`, because the source tree IS the deployment here:
    all eight consumers import one shared editable install, and
    `importlib.metadata` only ever reports the string written at install time.

    Three ways this breaks silently, all of them config-only and none of them
    caught by any runtime test:

    * re-adding a static `version = "..."` under `[project]` -- hatchling
      REJECTS a field declared both statically and dynamically, so every fresh
      install dies at build time;
    * dropping the `[tool.hatch.version]` stanza, or pointing it at a moved
      file, which fails the same way;
    * editing `__version__` into a form hatchling's default regex cannot match
      (an f-string, a computed value, a tuple join).

    Verified out-of-tree rather than by reinstalling: `uv build --wheel` at
    0.2.0 produced `graphite-0.2.0-py3-none-any.whl`. Reinstalling to check
    would mutate the install all eight consumers share.
    """
    import re
    import tomllib

    import graphite

    root = Path(__file__).parents[1]
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))

    project = pyproject["project"]
    assert "version" not in project, (
        "static `version` under [project] conflicts with `dynamic` -- hatchling "
        "refuses to build a field declared both ways"
    )
    assert "version" in project.get("dynamic", []), (
        "`version` must be declared dynamic, or the build has no version at all"
    )

    declared = pyproject["tool"]["hatch"]["version"]["path"]
    source = root / declared
    assert source.is_file(), f"[tool.hatch.version].path points at nothing: {declared}"

    # Hatchling's default scheme finds the version with a regex, not by importing.
    # Match that: a value it cannot read is a build failure, not a runtime one.
    found = re.search(
        r"^__version__\s*=\s*(['\"])([^'\"]+)\1", source.read_text(encoding="utf-8"), re.MULTILINE
    )
    assert found, f"no literal `__version__ = \"...\"` for hatchling to read in {declared}"
    assert found.group(2) == graphite.__version__, (
        "the version hatchling would package differs from the one imported at runtime"
    )


def test_no_absolute_developer_path_ships_in_the_packaged_sources() -> None:
    """RELEASING.md: a release archive must exclude absolute developer paths.

    `_default_daemon_base` compared each parent against one hardcoded absolute
    path from the initial commit until 0.3.0, so daemon discovery worked on
    exactly one machine and every wheel through 0.2.1 shipped that path. Both
    prior releases recorded a clean disclosure scan anyway, because they searched
    the COMPRESSED archive bytes -- where a plaintext pattern cannot match, so a
    real leak and a clean tree were indistinguishable.

    Scans the packaged sources, which is what the wheel actually contains.
    Docstrings count: they ship too, and the first draft of this very fix
    reintroduced the path by quoting it in prose.
    """
    import re

    root = Path(__file__).parents[1] / "src" / "graphite"
    pattern = re.compile(r"[A-Za-z]:[\\/]{1,2}(?:Users|Projects)", re.IGNORECASE)

    offenders = []
    for path in sorted(root.rglob("*")):
        if path.suffix.lower() not in {".py", ".mjs"} or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for match in pattern.finditer(text):
            line = text[: match.start()].count("\n") + 1
            offenders.append(f"{path.relative_to(root).as_posix()}:{line}: {match.group()}")

    assert not offenders, (
        "absolute developer path(s) in packaged sources -- these reach every "
        "consumer inside the wheel:\n  " + "\n  ".join(offenders)
    )


def test_the_sdist_ships_what_the_shipped_tests_reach_for() -> None:
    """A shipped test must be able to reach the subject it reads.

    MEASURED 2026-10-29 against the unpacked 1.8.0 sdist: the suite did not
    COLLECT -- 6 collection errors, 0 tests run, exit 2. The sdist shipped
    `tests/` and none of what those tests import: four of them put
    `<root>/scripts` on `sys.path` and import `compare_dist`,
    `verify_artifact` and `verify_published_release`, one imports
    `scripts.gen_cli_reference` as a package, and one imports
    `benchmarks.realty_router.evaluate`. A consumer who unpacked the sdist and
    ran the suite it was shipped with got an import error, not a test result.

    Shipping the tests without what they import is not shipping a suite.

    The requirement is DERIVED rather than asserted as a literal. A shipped
    test reaches a subject the installed environment cannot supply in two
    ways, and both are scanned for:

      * it puts a repository-root directory on `sys.path`, or imports a
        package that lives at the repository root;
      * it reads a path built from a repository-root anchor -- the variable
        assigned from `Path(__file__).resolve().parents[1]`.

    Every top-level name that turns up must be in the sdist's include list,
    except the one the package DELIBERATELY does not carry: the documentation
    tree. That tree is the repository's internal engineering record and two
    dozen of its documents quote a developer machine's absolute paths, which
    `RELEASING.md` makes a stop condition for an archive. The tests that read
    it are repository tests rather than package tests, and they skip when the
    tree is absent (see `tests/conftest.py`).
    """
    import re
    import tomllib

    root = Path(__file__).parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    sdist = project["tool"]["hatch"]["build"]["targets"]["sdist"]
    covered = {str(item).lstrip("/").split("/", 1)[0] for item in sdist["include"]}

    # The subjects the package deliberately does not carry.
    repository_only = {"docs"}

    sys_path_insert = re.compile(r"sys\.path\.insert\([^\n]*")
    repo_root_segment = re.compile(r'parents\[1\]\s*/\s*"([^"]+)"')
    root_package_import = re.compile(r"^\s*(?:from|import)\s+([A-Za-z_]\w*)\.", re.MULTILINE)
    repo_root_anchor = re.compile(
        r"^(\w+)\s*=\s*Path\(__file__\)\.resolve\(\)\.parents\[1\]\s*$", re.MULTILINE
    )
    anchored_path = re.compile(r'\b(\w+)\s*/\s*"([^"]+)"')

    required: dict[str, set[str]] = {}
    for test_file in sorted((root / "tests").glob("test_*.py")):
        source = test_file.read_text(encoding="utf-8")
        names: set[str] = set()
        for line in sys_path_insert.findall(source):
            names.update(
                match.group(1).split("/", 1)[0] for match in repo_root_segment.finditer(line)
            )
        for match in root_package_import.finditer(source):
            package = match.group(1)
            if (root / package).is_dir():
                names.add(package.split("/", 1)[0])
        anchors = set(repo_root_anchor.findall(source))
        if anchors:
            for variable, literal in anchored_path.findall(source):
                if variable in anchors and (root / literal).exists():
                    names.add(literal.split("/", 1)[0])
        if names:
            required[test_file.name] = names

    missing = {
        name: sorted(names - covered - repository_only)
        for name, names in required.items()
        if names - covered - repository_only
    }

    assert not missing, (
        "the sdist ships `tests/` but not what those tests reach for, so an "
        "unpacked sdist cannot run the suite it ships:\n  "
        + "\n  ".join(f"{name}: {names}" for name, names in missing.items())
    )

    assert not (covered & repository_only), (
        f"the sdist ships {sorted(covered & repository_only)}, which "
        "repository_only declares it deliberately does not carry"
    )


def test_tree_sitter_is_capped_below_the_release_that_truncates_builds() -> None:
    """#194: on tree-sitter 0.27.0 a build silently loses most definitions, a
    different set each run, and exits 0 -- and CI installed 0.27.0 and passed,
    so nothing else in the suite sees it. Until #194's completeness test exists
    the cap is the only guard; removing it must be a deliberate edit here."""
    import tomllib

    root = Path(__file__).parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    (spec,) = [
        d for d in project["dependencies"]
        if d.replace("_", "-").split(">")[0].split("<")[0].split("=")[0].strip() == "tree-sitter"
    ]
    assert "<0.27" in spec.replace(" ", ""), spec
