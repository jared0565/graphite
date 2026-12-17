"""Project bootstrap helpers for Graphite-aware development workflows."""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .io import atomic_write_text

GRAPHITE_GITIGNORE_MARKER = "# Graphite"
# `**/.cache/graphite/` instead of `.cache/graphite/`: a gitignore pattern with
# an internal slash is anchored to the gitignore's directory, so the anchored
# form misses caches created by manual builds inside monorepo workspaces.
GRAPHITE_GITIGNORE_LINES: tuple[str, ...] = (
    "# Graphite",
    "graph-out/",
    "**/.cache/graphite/",
    "**/.graphite/",
    ".graphite-daemon/",
    # Hook trampolines are MACHINE-LOCAL, not repository content: the shim
    # `hookshim.render_trigger_shim` writes embeds an absolute interpreter path
    # (`INTERP="/c/Python314/python.exe"` on the machine that ran `init`).
    # Committing one bakes another machine's Python location into the repo, and
    # every `init` on a different box produces a spurious diff.
    #
    # They are distributed per machine instead -- `graphite hooks template`
    # (a16b00f) installs a git template so fresh clones get hooks without the
    # repo carrying them. Evidence this was always the intent: no repo on this
    # machine has ever tracked a file under `.githooks/`.
    #
    # Ignored rather than left merely untracked so the intent is stated. On
    # 2026-07-31 `doctor` briefly reported these as "generated but never
    # committed" and `init` allowlisted them out of a default-deny gitignore --
    # advice that would have committed a machine-specific path.
    ".githooks/",
)

GRAPHITE_AGENTS_HEADER = "## Automatic Graphite Consult"
GRAPHITE_AGENTS_SECTION = """## Automatic Graphite Consult

For any non-trivial code change, run Graphite before broad file reads or edits:

```bash
python -P -m graphite check .
python -P -m graphite context <likely-changed-file>
python -P -m graphite impact <likely-changed-file>
python -P -m graphite query "stats"
```

Use `python -P -m graphite context` first when the likely target file is known. Treat its output as a dependency map, not as proof of correctness: still read the relevant source files and tests before editing. If `python -P -m graphite check .` reports stale output, rebuild before relying on context or impact data.

If the graph is missing or stale, rebuild it from the repository root with:

```bash
python -P -m graphite -v build .
```

During active multi-file development, keep the graph current with:

```bash
python -P -m graphite watch . --impact
```

Graphite is a centrally installed Python package (importable from any repository). Canonical graph commands run locally, never read provider credentials, and never use LLM or network inference; model output belongs only in an explicit non-authoritative overlay. `python -P -m graphite` works in every shell; a bare `graphite` command is equivalent where the console script is on PATH.

For TypeScript, Graphite uses the local TypeScript compiler resolver automatically when available. If a project has a broken TypeScript setup, fall back with `python -P -m graphite --typescript-resolver disabled build .`.
"""

#: Texts an earlier graphite wrote under that heading, each as (characters,
#: sha256) of the section without its final newline. Only ever append: an entry
#: is what is on disk in repositories bootstrapped by that version, and without
#: it `ensure_agents` leaves their text in place for good (#205). The section
#: was appended only where its heading was missing, so fixing the text in
#: 1.10.0 fixed no file that already held it.
#:
#: Digests, not the texts: both hold ten `python -m graphite` commands, and a
#: copy kept here would ship in the wheel and be one search-and-replace away
#: from no longer matching anything. The first text of all (`fd58583`, one
#: commit) is left out on purpose: it names a developer's install path, which
#: no archive may carry, and it launches nothing by `python -m`.
_SUPERSEDED_AGENTS_SECTIONS: tuple[tuple[int, str], ...] = (
    # cbeb92e, development checkouts only: never in a tagged release.
    (1348, "7e975c585296623110bc34bbb6abee3bb184ebbabe0a1328b7a6c6e2e568286b"),
    # a75eef2, shipped in 0.2.0 through 1.9.4.
    (1432, "da504d29b62d1cd52649452788a0b6f0e22fe7e5a669c6672435326e91fecbd5"),
)


def _superseded_spans(text: str) -> list[tuple[int, int]]:
    """Where `text` holds a section that is exactly an earlier version's."""
    spans: list[tuple[int, int]] = []
    start = text.find(GRAPHITE_AGENTS_HEADER)
    while start >= 0:
        for length, digest in _SUPERSEDED_AGENTS_SECTIONS:
            if hashlib.sha256(text[start:start + length].encode("utf-8")).hexdigest() == digest:
                spans.append((start, start + length))
                break
        start = text.find(GRAPHITE_AGENTS_HEADER, start + 1)
    return spans


def agents_section_state(text: str) -> str:
    """Which text a document holds under the bootstrap heading.

    `absent`; `superseded`, exactly a text an earlier version wrote, which
    `ensure_agents` replaces; `current`; or `unrecognized`, the heading over
    words graphite did not write, which nothing here touches.

    `superseded` is asked first, so a current copy elsewhere in the file cannot
    hide a stale one. Line endings are folded because `doctor` hands this the
    file as it is on disk; it is the one answer both that check and the writer
    use, so they cannot disagree about what is stale.
    """
    text = text.replace("\r\n", "\n")
    if GRAPHITE_AGENTS_HEADER not in text:
        return "absent"
    if _superseded_spans(text):
        return "superseded"
    if GRAPHITE_AGENTS_SECTION.rstrip("\n") in text:
        return "current"
    return "unrecognized"


@dataclass(frozen=True)
class BootstrapResult:
    project_root: Path
    gitignore: dict[str, Any]
    agents: dict[str, Any]
    daemon: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_root": str(self.project_root),
            "gitignore": self.gitignore,
            "agents": self.agents,
            "daemon": self.daemon,
        }


def bootstrap_project(project_root: Path, *, daemon_base: Path | None = None) -> BootstrapResult:
    """Make a project Graphite-ready without disturbing unrelated user content."""
    root = project_root.resolve()
    if not root.exists():
        raise FileNotFoundError(root)
    if not root.is_dir():
        raise NotADirectoryError(root)

    gitignore = ensure_gitignore(root / ".gitignore")
    agents = ensure_agents(root / "AGENTS.md", root.name)
    daemon = daemon_visibility(root, daemon_base=daemon_base)
    return BootstrapResult(project_root=root, gitignore=gitignore, agents=agents, daemon=daemon)


def ensure_gitignore(path: Path) -> dict[str, Any]:
    original = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = original.splitlines()
    existing = {line.strip() for line in lines}
    has_graphite_header = any(line.strip().lower().startswith("# graphite") for line in lines)
    missing: list[str] = []
    for line in GRAPHITE_GITIGNORE_LINES:
        stripped = line.strip()
        if stripped == GRAPHITE_GITIGNORE_MARKER and has_graphite_header:
            continue
        if stripped not in existing:
            missing.append(line)
    changed = bool(missing)
    if changed:
        new_text = original
        if new_text and not new_text.endswith("\n"):
            new_text += "\n"
        if new_text and not new_text.endswith("\n\n"):
            new_text += "\n"
        new_text += "\n".join(missing) + "\n"
        atomic_write_text(path, new_text)
    return {
        "path": str(path),
        "changed": changed,
        "added": missing,
    }


def ensure_agents(path: Path, project_name: str) -> dict[str, Any]:
    if path.exists():
        original = path.read_text(encoding="utf-8")
    else:
        original = f"# {project_name} Agent Notes\n\n"
    state = agents_section_state(original)
    new_text = original
    if state == "absent":
        if new_text and not new_text.endswith("\n"):
            new_text += "\n"
        if new_text and not new_text.endswith("\n\n"):
            new_text += "\n"
        new_text += GRAPHITE_AGENTS_SECTION
        if not new_text.endswith("\n"):
            new_text += "\n"
    elif state == "superseded":
        # Last span first, so the earlier offsets still point where they did.
        for start, end in reversed(_superseded_spans(new_text)):
            new_text = new_text[:start] + GRAPHITE_AGENTS_SECTION.rstrip("\n") + new_text[end:]
    changed = new_text != original
    if changed:
        atomic_write_text(path, new_text)
    return {
        "path": str(path),
        "changed": changed,
        "section": GRAPHITE_AGENTS_HEADER,
        # What was FOUND, in `agents_section_state`'s words: `changed` alone
        # cannot tell a section left alone because it is current from one left
        # alone because it is not graphite's to rewrite.
        "section_state": state,
    }


#: The directory the daemon writes its state into. Named once because
#: `_default_daemon_base` now FINDS the base by looking for it, so a drifted
#: literal there would silently stop discovering the very thing it points at.
DAEMON_STATE_DIRNAME = ".graphite-daemon"


def daemon_visibility(project_root: Path, *, daemon_base: Path | None = None) -> dict[str, Any]:
    base = (daemon_base or _default_daemon_base(project_root)).resolve()
    status_path = base / DAEMON_STATE_DIRNAME / "status.json"
    payload: dict[str, Any] = {
        "base": str(base),
        "status_path": str(status_path),
        "status_found": status_path.exists(),
        "project_listed": False,
    }
    if not status_path.exists():
        return payload
    try:
        data = json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        payload["error"] = str(exc)
        return payload
    project = str(project_root.resolve()).lower()
    projects = data.get("projects", [])
    for item in projects:
        if str(item.get("root", "")).lower() == project:
            payload["project_listed"] = True
            payload["project_status"] = {
                "build_count": item.get("build_count"),
                "failure_count": item.get("failure_count"),
                "last_error": item.get("last_error"),
                "file_count": item.get("file_count"),
            }
            break
    payload["daemon_status"] = data.get("status")
    payload["project_count"] = data.get("project_count")
    return payload


def _default_daemon_base(project_root: Path) -> Path:
    """Find the directory the daemon writes its state into.

    Discovered by the marker rather than by name. From the first commit onward
    this compared each parent against one hardcoded absolute path -- the
    maintainer's own layout compiled into shipped code -- so discovery worked on
    exactly one machine, and the wheel carried an absolute developer path, which
    RELEASING.md forbids in a release archive. The value is only ever used to
    reach `base/DAEMON_STATE_DIRNAME/status.json`, so look for that. Do not name
    a concrete path here: this docstring ships inside the wheel.
    """
    env = os.environ.get("GRAPHITE_PROJECTS_ROOT")
    if env:
        return Path(env)
    resolved = project_root.resolve()
    for parent in (resolved, *resolved.parents):
        if (parent / DAEMON_STATE_DIRNAME).is_dir():
            return parent
    return resolved
