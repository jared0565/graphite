"""Fail a release while a channel round addressed to graphite is left behind.

Run after a release is deployed, the step at which behaviour rounds are marked
`done`. A round addressed to the agent that is not settled (`done`, `blocked`,
or withdrawn by its author) must name an issue that is still OPEN: that issue
is what the round is waiting for. Anything else fails:

* ``issue-closed`` -- no issue the round names is open: the fix has shipped
  (or been declined) and the round was never marked, or the round waits on
  work that no open issue tracks (round 303 waited on phase 2 of its spec
  after #70 and #71, phase 1, had closed);
* ``unlinked`` -- the round names no issue at all, so no release can ever be
  reminded of it.

The second rule is the one that matters. Round 321 was filed as issue #90,
fixed by a commit citing only ``#90``, shipped in 1.4.0, and #90 was closed with
the round's own repro in the evidence -- yet nothing anywhere wrote the round's
number next to the issue's, so it stayed `acknowledged` for seven weeks. A
check that only follows links would have passed every release in between. A
round is therefore judged by whether it names an open issue, never by whether
a link can be found to excuse it.

A round names an issue when any of these says so:

* a status event's reason on the round contains ``#N`` (write the issue number
  into the round when you file it: that is the link this check relies on);
* issue N's title, body or a comment says ``round R`` (``channel round R``,
  ``rounds 317 and 318``);
* a commit message says ``round R`` and ``#N`` on the same line, as a fix
  subject does: ``fix(hooks): ... (#80, channel round 319)``.

The loose ``round R`` match can link an issue that merely mentions a round in
passing. That errs toward passing a round, so a linked round still waiting on
an open issue is listed, never hidden.

Usage::

    python -P scripts/round_sweep.py                    # live channel, now
    python -P scripts/round_sweep.py --as-of 2026-10-26T00:00:00Z
    python -P scripts/round_sweep.py --json

``--as-of`` replays the channel, the issues and the commits as they stood at a
moment, which is how this check is shown able to fail: as of the day after
1.4.0 was deployed it must report round 321 ``unlinked``. One limit: an issue
is read by its LAST ``closedAt``, so a replay between an issue's first close
and its reopening (#70 was closed, reopened, and closed again) reads it as
open. That errs toward passing a round; the 321 replay does not depend on it.

``--from-round`` defaults to 301. Rounds before it were correspondence from
before the channel carried only bug reports and improvements (2026-10-04); many
are `delivered` or `acknowledged` and nothing is owed on them.

Read-only: it reads the channel's round and status files through
``graphite.channel``, ``gh issue list``, and ``git log``. It never records
delivery or a status. Exit 0 = nothing left behind, 1 = at least one round
fails, 2 = something could not be read.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

DEFAULT_AGENT = "graphite-agent"
DEFAULT_FROM_ROUND = 301
SETTLED = frozenset({"done", "blocked", "withdrawn"})
ISSUE_LIMIT = 5000

_ROUND_MENTION = re.compile(r"\brounds?\s+(\d+(?:\s*(?:,|&|/|\band\b)\s*\d+)*)", re.IGNORECASE)
_ISSUE_REF = re.compile(r"(?<![\w/#])#(\d+)\b")


# --- the model ---------------------------------------------------------------


@dataclass(frozen=True)
class Event:
    status: str | None
    actor: str | None
    at: datetime | None
    reason: str = ""


@dataclass(frozen=True)
class RoundRecord:
    number: int
    title: str
    to: tuple[str, ...]
    author: str | None
    posted: datetime | None
    events: tuple[Event, ...] = ()


@dataclass(frozen=True)
class Issue:
    number: int
    created: datetime | None
    closed: datetime | None
    state: str
    text: str

    def open_at(self, as_of: datetime | None) -> bool:
        if as_of is None:
            return self.state.upper() == "OPEN"
        return self.closed is None or self.closed > as_of

    def exists_at(self, as_of: datetime | None) -> bool:
        return as_of is None or self.created is None or self.created <= as_of


@dataclass(frozen=True)
class Commit:
    sha: str
    at: datetime | None
    message: str


@dataclass
class Verdict:
    number: int
    title: str
    status: str | None
    status_at: datetime | None
    posted: datetime | None
    links: dict[int, list[str]] = field(default_factory=dict)
    open_issues: list[int] = field(default_factory=list)
    unknown_refs: list[int] = field(default_factory=list)
    failure: str | None = None


# --- pure rules --------------------------------------------------------------


def parse_at(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def mentioned_rounds(text: str) -> set[int]:
    found: set[int] = set()
    for match in _ROUND_MENTION.finditer(text or ""):
        found.update(int(n) for n in re.findall(r"\d+", match.group(1)))
    return found


def issue_refs(text: str) -> set[int]:
    return {int(n) for n in _ISSUE_REF.findall(text or "")}


def _visible(at: datetime | None, as_of: datetime | None) -> bool:
    return as_of is None or (at is not None and at <= as_of)


def status_for(
    record: RoundRecord, agent: str, as_of: datetime | None
) -> tuple[str | None, datetime | None]:
    """The agent's own latest status on the round, as of a moment.

    An author's `withdrawn` settles the round for every recipient.
    """
    mine: Event | None = None
    for event in record.events:
        if not _visible(event.at, as_of):
            continue
        if event.status == "withdrawn" and event.actor == record.author:
            return "withdrawn", event.at
        if event.actor == agent:
            mine = event
    return (mine.status, mine.at) if mine else (None, None)


def links_for(
    record: RoundRecord,
    issues: dict[int, Issue],
    commits: Sequence[Commit],
    as_of: datetime | None,
) -> dict[int, list[str]]:
    links: dict[int, list[str]] = {}

    def add(number: int, source: str) -> None:
        sources = links.setdefault(number, [])
        if source not in sources:
            sources.append(source)

    for event in record.events:
        if _visible(event.at, as_of):
            for number in issue_refs(event.reason):
                add(number, "round status reason")
    for issue in issues.values():
        if issue.exists_at(as_of) and record.number in mentioned_rounds(issue.text):
            add(issue.number, "issue text")
    for commit in commits:
        if not _visible(commit.at, as_of):
            continue
        # Same LINE only: a message is free to mention other issues elsewhere.
        # Whole-message matching linked round 319 to #81, open, through a body
        # line about the CLI, and passed the round after #80 had closed.
        for line in commit.message.splitlines():
            if record.number in mentioned_rounds(line):
                for number in issue_refs(line):
                    add(number, f"commit {commit.sha[:7]}")
    return links


def judge(
    rounds: Iterable[RoundRecord],
    issues: dict[int, Issue],
    commits: Sequence[Commit],
    *,
    agent: str = DEFAULT_AGENT,
    from_round: int = DEFAULT_FROM_ROUND,
    as_of: datetime | None = None,
) -> list[Verdict]:
    """One verdict per unsettled round addressed to ``agent``; settled ones are dropped."""
    verdicts: list[Verdict] = []
    for record in sorted(rounds, key=lambda r: r.number):
        if record.number < from_round or agent not in record.to:
            continue
        if as_of is not None and (record.posted is None or record.posted > as_of):
            continue
        status, status_at = status_for(record, agent, as_of)
        if status in SETTLED:
            continue
        verdict = Verdict(record.number, record.title, status, status_at, record.posted)
        verdict.links = links_for(record, issues, commits, as_of)
        for number in sorted(verdict.links):
            issue = issues.get(number)
            if issue is None or not issue.exists_at(as_of):
                verdict.unknown_refs.append(number)
            elif issue.open_at(as_of):
                verdict.open_issues.append(number)
        if not verdict.open_issues:
            verdict.failure = "unlinked" if not verdict.links else "issue-closed"
        verdicts.append(verdict)
    return verdicts


# --- reading the world -------------------------------------------------------


def load_rounds(channel: Path) -> list[RoundRecord]:
    from graphite import channel as ch

    records: list[RoundRecord] = []
    for entry in ch.list_rounds(channel):
        if entry.number is None:
            continue
        events = tuple(
            Event(
                status=raw.get("status"),
                actor=raw.get("actor"),
                at=parse_at(raw.get("at")),
                reason=str(raw.get("reason") or ""),
            )
            for raw in ch.status_events(channel, entry.number)
        )
        records.append(
            RoundRecord(
                number=entry.number,
                title=entry.title,
                to=tuple(entry.to),
                author=entry.author,
                posted=parse_at(entry.posted),
                events=events,
            )
        )
    return records


def issues_from_json(rows: list[dict]) -> dict[int, Issue]:
    issues: dict[int, Issue] = {}
    for row in rows:
        comments = row.get("comments") or []
        text = "\n".join(
            [str(row.get("title") or ""), str(row.get("body") or "")]
            + [str(c.get("body") or "") for c in comments if isinstance(c, dict)]
        )
        number = int(row["number"])
        issues[number] = Issue(
            number=number,
            created=parse_at(row.get("createdAt")),
            closed=parse_at(row.get("closedAt")),
            state=str(row.get("state") or ""),
            text=text,
        )
    return issues


def _run(argv: list[str], cwd: Path) -> str:
    done = subprocess.run(  # noqa: S603 - argv[0] is an absolute path from require_program
        argv, cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", check=False
    )
    if done.returncode != 0:
        raise RuntimeError(
            f"{Path(argv[0]).name} exited {done.returncode}: {done.stderr.strip()[:400]}"
        )
    return done.stdout


def load_issues(repo: Path) -> dict[int, Issue]:
    from graphite.programs import require_program

    gh = str(require_program("gh", exclude=[repo]))
    fields = "number,title,body,state,createdAt,closedAt,comments"
    out = _run(
        [gh, "issue", "list", "--state", "all", "--limit", str(ISSUE_LIMIT), "--json", fields], repo
    )
    rows = json.loads(out)
    if len(rows) >= ISSUE_LIMIT:
        raise RuntimeError(f"gh returned {len(rows)} issues, the limit: the list may be truncated")
    return issues_from_json(rows)


def load_commits(repo: Path) -> list[Commit]:
    from graphite.programs import require_program

    git = str(require_program("git", exclude=[repo]))
    out = _run([git, "log", "--format=%H%x1f%cI%x1f%B%x1e"], repo)
    commits: list[Commit] = []
    for chunk in out.split("\x1e"):
        parts = chunk.strip("\n").split("\x1f")
        if len(parts) == 3:
            commits.append(Commit(sha=parts[0], at=parse_at(parts[1]), message=parts[2]))
    return commits


# --- output ------------------------------------------------------------------


def _day(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d") if value else "?"


def render(verdicts: list[Verdict], checked: int, header: str) -> str:
    failing = [v for v in verdicts if v.failure]
    lines = [
        header,
        f"  {checked} round(s) checked: {checked - len(verdicts)} settled, "
        f"{len(verdicts) - len(failing)} waiting on an open issue, {len(failing)} FAILING",
    ]
    for v in verdicts:
        state = f"{v.status or 'unreceipted'} since {_day(v.status_at or v.posted)}"
        if v.failure == "unlinked":
            why = "names no issue: file one or write its number into the round, or mark it done/blocked"
        elif v.failure == "issue-closed":
            why = (
                "no issue it names is open: if the fix is deployed, measure it and mark the round done;"
                " if work remains, file an issue for it and write its number into the round"
            )
        else:
            why = "waiting on open " + ", ".join(f"#{n}" for n in v.open_issues)
        tag = "FAIL" if v.failure else "ok  "
        lines.append(f"{tag} round {v.number} [{state}] {v.title[:90]}")
        lines.append(f"       {why}")
        for number in sorted(v.links):
            mark = (
                "open"
                if number in v.open_issues
                else ("not an issue" if number in v.unknown_refs else "closed")
            )
            lines.append(f"       #{number} ({mark}) via {', '.join(v.links[number])}")
    lines.append("RESULT: " + ("FAIL" if failing else "PASS"))
    return "\n".join(lines)


def as_json(verdicts: list[Verdict], checked: int, as_of: datetime | None) -> str:
    def stamp(value: datetime | None) -> str | None:
        return value.isoformat() if value else None

    return json.dumps(
        {
            "as_of": stamp(as_of),
            "checked": checked,
            "result": "fail" if any(v.failure for v in verdicts) else "pass",
            "rounds": [
                {
                    "round": v.number,
                    "title": v.title,
                    "status": v.status,
                    "status_at": stamp(v.status_at),
                    "posted": stamp(v.posted),
                    "failure": v.failure,
                    "open_issues": v.open_issues,
                    "links": {str(k): s for k, s in sorted(v.links.items())},
                    "not_issues": v.unknown_refs,
                }
                for v in verdicts
            ],
        },
        indent=2,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--agent", default=DEFAULT_AGENT)
    parser.add_argument("--from-round", type=int, default=DEFAULT_FROM_ROUND)
    parser.add_argument(
        "--as-of", help="ISO-8601 moment to replay the channel, issues and commits at"
    )
    parser.add_argument("--channel", type=Path, help="channel directory (default: graphite's own)")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="repository for gh and git")
    parser.add_argument(
        "--issues-json", type=Path, help="read `gh issue list --json` output from a file"
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    as_of = None
    if args.as_of:
        as_of = parse_at(args.as_of)
        if as_of is None:
            print(f"round_sweep: cannot read --as-of {args.as_of!r}", file=sys.stderr)
            return 2
    try:
        from graphite import channel as ch

        channel = ch.require_channel(args.channel)
        rounds = load_rounds(channel)
        repo = args.repo.resolve()
        if args.issues_json:
            issues = issues_from_json(json.loads(args.issues_json.read_text(encoding="utf-8")))
        else:
            issues = load_issues(repo)
        commits = load_commits(repo)
    except Exception as exc:  # noqa: BLE001 - any unreadable input is exit 2, named
        print(f"round_sweep: cannot read inputs: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    verdicts = judge(
        rounds, issues, commits, agent=args.agent, from_round=args.from_round, as_of=as_of
    )
    checked = sum(
        1
        for r in rounds
        if r.number >= args.from_round
        and args.agent in r.to
        and (as_of is None or (r.posted is not None and r.posted <= as_of))
    )
    if args.json:
        print(as_json(verdicts, checked, as_of))
    else:
        when = as_of.isoformat() if as_of else "now"
        print(
            render(
                verdicts,
                checked,
                f"round sweep: {args.agent}, rounds >= {args.from_round}, as of {when}",
            )
        )
    return 1 if any(v.failure for v in verdicts) else 0


if __name__ == "__main__":
    sys.exit(main())
