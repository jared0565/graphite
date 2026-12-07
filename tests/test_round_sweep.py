"""Tests for `scripts/round_sweep.py`, the release check that no channel round
addressed to graphite is left behind once its issues are closed.

The rule under test is "an unsettled round must name an OPEN issue". Round 321
is the case it exists for: filed as #90, fixed, shipped, #90 closed, and the
round itself named no issue anywhere, so it stayed `acknowledged` for seven
weeks. Round 319 is the case that shaped the commit rule: its fix commit's body
mentioned an unrelated open issue, and whole-message matching passed the round
after its own issue had closed.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from graphite import channel as ch
from graphite import programs
from graphite.programs import require_program
from scripts import round_sweep as rs
from scripts.round_sweep import Commit, Event, Issue, RoundRecord, judge

AGENT = "graphite-agent"


def at(day: int, hour: int = 0) -> datetime:
    return datetime(2026, 10, day, hour, tzinfo=timezone.utc)


def rnd(
    number: int, *events: Event, to: tuple[str, ...] = (AGENT,), posted: int = 1
) -> RoundRecord:
    return RoundRecord(
        number=number,
        title=f"round {number}",
        to=to,
        author="reporter-agent",
        posted=at(posted),
        events=events,
    )


def ev(status: str, day: int, reason: str = "", actor: str = AGENT) -> Event:
    return Event(status=status, actor=actor, at=at(day), reason=reason)


def issue(number: int, *, closed: int | None = None, created: int = 1, text: str = "") -> Issue:
    return Issue(
        number=number,
        created=at(created),
        closed=at(closed) if closed else None,
        state="CLOSED" if closed else "OPEN",
        text=text,
    )


def only(verdicts: list[rs.Verdict]) -> rs.Verdict:
    assert len(verdicts) == 1, verdicts
    return verdicts[0]


# --- the two failures ---------------------------------------------------------


def test_an_acknowledged_round_naming_no_issue_fails_unlinked() -> None:
    # Round 321's shape: the issue exists and is closed, but nothing links them.
    issues = {90: issue(90, closed=25, text="python: a call through a local alias is not bound")}
    verdict = only(judge([rnd(321, ev("acknowledged", 17))], issues, [], from_round=1))
    assert verdict.failure == "unlinked"
    assert verdict.links == {}


def test_a_round_whose_named_issue_is_closed_fails_issue_closed() -> None:
    rounds = [rnd(5, ev("acknowledged", 2, reason="filed as #90"))]
    verdict = only(judge(rounds, {90: issue(90, closed=25)}, [], from_round=1))
    assert verdict.failure == "issue-closed"
    assert verdict.links == {90: ["round status reason"]}


def test_a_round_waiting_on_an_open_issue_passes_and_is_still_listed() -> None:
    rounds = [rnd(5, ev("acknowledged", 2, reason="filed as #90"))]
    verdict = only(judge(rounds, {90: issue(90)}, [], from_round=1))
    assert verdict.failure is None
    assert verdict.open_issues == [90]


def test_one_open_issue_among_closed_ones_is_enough() -> None:
    rounds = [rnd(5, ev("acknowledged", 2, reason="#70, #71, and the rest in #95"))]
    issues = {70: issue(70, closed=10), 71: issue(71, closed=10), 95: issue(95)}
    verdict = only(judge(rounds, issues, [], from_round=1))
    assert verdict.failure is None
    assert verdict.open_issues == [95]


def test_a_reference_that_is_not_an_issue_does_not_count_as_open() -> None:
    # `#179` is a pull request: `gh issue list` does not return it.
    rounds = [rnd(5, ev("acknowledged", 2, reason="see #179"))]
    verdict = only(judge(rounds, {}, [], from_round=1))
    assert verdict.failure == "issue-closed"
    assert verdict.unknown_refs == [179]


@pytest.mark.parametrize("status", [None, "delivered", "acknowledged"])
def test_every_unsettled_status_is_judged(status: str | None) -> None:
    events = (ev(status, 2),) if status else ()
    verdict = only(judge([rnd(5, *events)], {}, [], from_round=1))
    assert verdict.status == status
    assert verdict.failure == "unlinked"


# --- what settles a round, and what is out of scope ---------------------------


@pytest.mark.parametrize("status", ["done", "blocked"])
def test_a_settled_round_is_not_judged(status: str) -> None:
    assert judge([rnd(5, ev("acknowledged", 2), ev(status, 3))], {}, [], from_round=1) == []


def test_the_agents_own_latest_event_decides_not_another_actors() -> None:
    # Another recipient's `done` does not settle the round for this agent.
    rounds = [
        rnd(5, ev("acknowledged", 2), ev("done", 3, actor="other-agent"), to=(AGENT, "other-agent"))
    ]
    assert only(judge(rounds, {}, [], from_round=1)).status == "acknowledged"


def test_a_withdrawal_settles_only_when_the_author_made_it() -> None:
    by_author = rnd(5, ev("acknowledged", 2), ev("withdrawn", 3, actor="reporter-agent"))
    by_other = rnd(6, ev("acknowledged", 2), ev("withdrawn", 3, actor="someone-else"))
    verdicts = judge([by_author, by_other], {}, [], from_round=1)
    assert [v.number for v in verdicts] == [6]


def test_rounds_below_the_floor_or_to_another_agent_are_not_judged() -> None:
    rounds = [rnd(300), rnd(301), rnd(302, to=("other-agent",))]
    assert [v.number for v in judge(rounds, {}, [], from_round=301)] == [301]


def test_the_default_floor_is_301() -> None:
    assert rs.DEFAULT_FROM_ROUND == 301
    assert [v.number for v in judge([rnd(300), rnd(301)], {}, [])] == [301]


# --- where a link comes from --------------------------------------------------


def test_an_issue_whose_text_names_the_round_is_linked() -> None:
    issues = {80: issue(80, text="Reported over the agent channel as round 319 by a consumer")}
    verdict = only(judge([rnd(319, ev("acknowledged", 2))], issues, [], from_round=1))
    assert verdict.links == {80: ["issue text"]}
    assert verdict.open_issues == [80]


def test_a_commit_links_only_the_issues_on_the_line_that_names_the_round() -> None:
    # Round 319's fix commit, abridged: #81 is open and mentioned in the body.
    message = (
        "fix(hooks): the agent hooks find the repository from a subfolder (#80, channel round 319)\n"
        "\n"
        "The CLI still looks for the graph in its own working directory (#81):\n"
    )
    issues = {80: issue(80, closed=12), 81: issue(81)}
    verdict = only(
        judge(
            [rnd(319, ev("acknowledged", 2))],
            issues,
            [Commit("2fc6e37aa", at(11), message)],
            from_round=1,
        )
    )
    assert verdict.links == {80: ["commit 2fc6e37"]}
    assert verdict.failure == "issue-closed"


def test_a_commit_that_names_the_round_but_no_issue_links_nothing() -> None:
    commit = Commit(
        "a86b9ed00",
        at(9),
        "fix(query): a name typed in its exact case picks it (channel round 317)",
    )
    verdict = only(judge([rnd(317, ev("acknowledged", 2))], {}, [commit], from_round=1))
    assert verdict.failure == "unlinked"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("channel round 321", {321}),
        ("rounds 317 and 318", {317, 318}),
        ("rounds 303, 362", {303, 362}),
        ("Round 7", {7}),
        ("around 3 times", set()),
        ("no rounds here", set()),
    ],
)
def test_mentioned_rounds(text: str, expected: set[int]) -> None:
    assert rs.mentioned_rounds(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("(#80, channel round 319)", {80}),
        ("#1 and #22", {1, 22}),
        ("pkg#3", set()),
        ("a/#4", set()),
    ],
)
def test_issue_refs(text: str, expected: set[int]) -> None:
    assert rs.issue_refs(text) == expected


# --- replaying a moment -------------------------------------------------------


def test_as_of_ignores_events_after_the_moment() -> None:
    rounds = [rnd(5, ev("acknowledged", 2), ev("done", 20))]
    assert judge(rounds, {}, [], from_round=1, as_of=at(25)) == []
    assert only(judge(rounds, {}, [], from_round=1, as_of=at(10))).status == "acknowledged"


def test_as_of_reads_an_issue_closed_later_as_open() -> None:
    rounds = [rnd(5, ev("acknowledged", 2, reason="#90"))]
    issues = {90: issue(90, closed=25)}
    assert only(judge(rounds, issues, [], from_round=1, as_of=at(20))).failure is None
    assert only(judge(rounds, issues, [], from_round=1, as_of=at(26))).failure == "issue-closed"


def test_an_event_stamped_at_the_moment_itself_has_happened() -> None:
    rounds = [rnd(5, ev("acknowledged", 2), ev("done", 20))]
    assert judge(rounds, {}, [], from_round=1, as_of=at(20)) == []


def test_an_issue_closed_at_the_moment_itself_is_closed() -> None:
    rounds = [rnd(5, ev("acknowledged", 2, reason="#90"))]
    issues = {90: issue(90, closed=25)}
    assert only(judge(rounds, issues, [], from_round=1, as_of=at(25))).failure == "issue-closed"


def test_an_issue_created_at_the_moment_itself_exists() -> None:
    # The `exists_at` boundary: `created <= as_of`. With `<` the issue filed at
    # the moment is dropped and the round reads `unlinked` (mutation drain,
    # ledger 69e33905: the hand-mutant table had only "exists_at: always").
    rounds = [rnd(5, ev("acknowledged", 2))]
    issues = {91: issue(91, created=10, text="from round 5")}
    verdict = only(judge(rounds, issues, [], from_round=1, as_of=at(10)))
    assert verdict.open_issues == [91]
    assert verdict.failure is None


def test_as_of_drops_issues_commits_and_reasons_that_did_not_exist_yet() -> None:
    rounds = [rnd(5, ev("acknowledged", 2), ev("acknowledged", 20, reason="filed as #90"))]
    issues = {91: issue(91, created=21, text="from round 5")}
    commits = [Commit("c0ffee000", at(22), "fix: it (#92, round 5)")]
    verdict = only(judge(rounds, issues, commits, from_round=1, as_of=at(10)))
    assert verdict.links == {}
    assert verdict.failure == "unlinked"


def test_as_of_skips_a_round_posted_after_the_moment() -> None:
    assert judge([rnd(5, posted=20)], {}, [], from_round=1, as_of=at(10)) == []


def test_a_round_posted_at_the_moment_itself_is_judged() -> None:
    assert only(judge([rnd(5, posted=10)], {}, [], from_round=1, as_of=at(10))).failure == (
        "unlinked"
    )


def test_the_report_explains_each_verdict_by_its_rule() -> None:
    rounds = [
        rnd(5, ev("acknowledged", 2)),
        rnd(6, ev("acknowledged", 2, reason="#90")),
        rnd(7, ev("acknowledged", 2, reason="#91")),
    ]
    issues = {90: issue(90, closed=3), 91: issue(91)}
    lines = rs.render(judge(rounds, issues, [], from_round=1), 3, "header").splitlines()
    why = {
        int(line.split()[2]): lines[i + 1].strip()
        for i, line in enumerate(lines)
        if line.startswith(("FAIL round ", "ok   round "))
    }
    assert why[5].startswith("names no issue")
    assert why[6].startswith("no issue it names is open")
    assert why[7] == "waiting on open #91"


def test_parse_at_reads_z_and_naive_as_utc() -> None:
    assert rs.parse_at("2026-10-17T03:24:07Z") == datetime(
        2026, 10, 17, 3, 24, 7, tzinfo=timezone.utc
    )
    assert rs.parse_at("2026-10-17T03:24:07") == datetime(
        2026, 10, 17, 3, 24, 7, tzinfo=timezone.utc
    )
    assert rs.parse_at("") is None
    assert rs.parse_at("not a time") is None
    assert rs.parse_at(None) is None


# --- reading a real channel layout --------------------------------------------


def make_channel(tmp_path: Path) -> Path:
    root = tmp_path / "channel"
    (root / ".git").mkdir(parents=True)
    (root / ch.ROUNDS_DIRNAME).mkdir()
    for number, status in ((321, "acknowledged"), (322, "done")):
        meta = {
            "round": number,
            "author": "reporter-agent",
            "posted": "2026-10-14T05:43:00Z",
            "kind": "bug_report",
            "title": f"Bug report {number}",
            "to": [AGENT],
        }
        (root / ch.ROUNDS_DIRNAME / f"2026-10-14-round-{number}-x.md").write_text(
            ch.render_round(meta, "body"), encoding="utf-8"
        )
        status_dir = root / ch.STATUS_DIRNAME / f"{number:03d}"
        status_dir.mkdir(parents=True)
        event = {"status": status, "actor": AGENT, "at": "2026-10-17T03:24:07Z", "reason": "seen"}
        (status_dir / f"0001-{status}.json").write_text(json.dumps(event), encoding="utf-8")
    return root


def test_load_rounds_reads_the_channels_own_files(tmp_path: Path) -> None:
    records = {r.number: r for r in rs.load_rounds(make_channel(tmp_path))}
    assert set(records) == {321, 322}
    record = records[321]
    assert record.to == (AGENT,)
    assert record.author == "reporter-agent"
    assert record.posted == datetime(2026, 10, 14, 5, 43, tzinfo=timezone.utc)
    assert record.events == (
        Event("acknowledged", AGENT, datetime(2026, 10, 17, 3, 24, 7, tzinfo=timezone.utc), "seen"),
    )


def test_issues_from_json_reads_title_body_and_comments() -> None:
    rows = [
        {
            "number": 90,
            "title": "t",
            "body": "b",
            "state": "CLOSED",
            "createdAt": "2026-10-17T12:36:49Z",
            "closedAt": "2026-10-25T15:44:23Z",
            "comments": [{"body": "fixed for channel round 321"}],
        }
    ]
    parsed = rs.issues_from_json(rows)[90]
    assert 321 in rs.mentioned_rounds(parsed.text)
    assert parsed.closed == datetime(2026, 10, 25, 15, 44, 23, tzinfo=timezone.utc)
    assert not parsed.open_at(None)


# --- the processes it reads ---------------------------------------------------


def test_run_returns_stdout_and_raises_on_a_nonzero_exit(tmp_path: Path) -> None:
    assert rs._run([sys.executable, "-c", "print('ok')"], tmp_path).strip() == "ok"
    failing = [sys.executable, "-c", "import sys; sys.stderr.write('boom'); sys.exit(3)"]
    with pytest.raises(RuntimeError, match=r"exited 3: boom"):
        rs._run(failing, tmp_path)


def test_load_commits_reads_each_message_whole_and_links_by_line(tmp_path: Path) -> None:
    git = str(require_program("git"))
    repo = tmp_path / "repo"
    rs._run([git, "init", "-q", "--template=", str(repo)], tmp_path)
    ident = ["-c", "user.name=Operator", "-c", "user.email=operator@example.com"]
    rs._run([git, *ident, "commit", "-q", "--allow-empty", "-m", "seed"], repo)
    message = "fix(hooks): it (#80, channel round 319)\n\nThe CLI still looks elsewhere (#81):\n"
    rs._run([git, *ident, "commit", "-q", "--allow-empty", "-m", message], repo)

    commits = rs.load_commits(repo)
    assert [c.message.splitlines()[0] for c in commits] == [message.splitlines()[0], "seed"]
    assert "(#81):" in commits[0].message
    assert all(len(c.sha) == 40 and c.at is not None for c in commits)

    issues = {80: issue(80, closed=12), 81: issue(81)}
    verdict = only(judge([rnd(319, ev("acknowledged", 2))], issues, commits, from_round=1))
    assert verdict.links == {80: [f"commit {commits[0].sha[:7]}"]}
    assert verdict.failure == "issue-closed"


def _gh_returning(monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    rows = [{"number": n, "title": "", "body": "", "state": "OPEN"} for n in range(1, count + 1)]
    monkeypatch.setattr(programs, "require_program", lambda name, exclude=(): Path(name))
    monkeypatch.setattr(rs, "_run", lambda argv, cwd: json.dumps(rows))


def test_load_issues_refuses_a_list_as_long_as_its_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _gh_returning(monkeypatch, rs.ISSUE_LIMIT)
    with pytest.raises(RuntimeError, match="may be truncated"):
        rs.load_issues(tmp_path)


def test_load_issues_reads_a_list_one_short_of_its_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _gh_returning(monkeypatch, rs.ISSUE_LIMIT - 1)
    assert len(rs.load_issues(tmp_path)) == rs.ISSUE_LIMIT - 1


def test_a_truncated_issue_list_is_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    channel = make_channel(tmp_path)
    _gh_returning(monkeypatch, rs.ISSUE_LIMIT)
    assert rs.main(["--channel", str(channel), "--repo", str(tmp_path)]) == 2
    assert "may be truncated" in capsys.readouterr().err


# --- the command ----------------------------------------------------------------


@pytest.fixture
def cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    channel = make_channel(tmp_path)
    monkeypatch.setattr(rs, "load_commits", lambda repo: [])

    def run(rows: list[dict], *extra: str) -> int:
        issues_file = tmp_path / "issues.json"
        issues_file.write_text(json.dumps(rows), encoding="utf-8")
        argv = [
            "--channel",
            str(channel),
            "--repo",
            str(tmp_path),
            "--issues-json",
            str(issues_file),
            "--from-round",
            "1",
        ]
        return rs.main([*argv, *extra])

    return run


def test_the_command_exits_1_and_names_the_round_left_behind(
    cli, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli([]) == 1
    out = capsys.readouterr().out
    assert "FAIL round 321" in out
    assert "round 322" not in out
    assert out.rstrip().endswith("RESULT: FAIL")


def test_the_command_exits_0_when_the_round_waits_on_an_open_issue(
    cli, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [
        {
            "number": 90,
            "title": "t",
            "body": "from channel round 321",
            "state": "OPEN",
            "createdAt": "2026-10-17T00:00:00Z",
        }
    ]
    assert cli(rows) == 0
    assert capsys.readouterr().out.rstrip().endswith("RESULT: PASS")


def test_the_command_json_says_which_rule_failed(cli, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli([], "--json") == 1
    data = json.loads(capsys.readouterr().out)
    assert data["result"] == "fail"
    assert data["checked"] == 2
    assert [(r["round"], r["failure"]) for r in data["rounds"]] == [(321, "unlinked")]


def test_checked_counts_the_floor_round_itself(cli, capsys: pytest.CaptureFixture[str]) -> None:
    # The last `--from-round` wins over the fixture's `1`: only round 322 is in scope.
    assert cli([], "--json", "--from-round", "322") == 0
    assert json.loads(capsys.readouterr().out)["checked"] == 1


def test_checked_counts_a_round_posted_at_the_moment_itself(
    cli, capsys: pytest.CaptureFixture[str]
) -> None:
    # Both fixture rounds are posted at exactly this instant; their status
    # events come three days later, so at this moment neither is settled.
    assert cli([], "--json", "--as-of", "2026-10-14T05:43:00Z") == 1
    data = json.loads(capsys.readouterr().out)
    assert data["checked"] == 2
    assert [(r["round"], r["failure"]) for r in data["rounds"]] == [
        (321, "unlinked"),
        (322, "unlinked"),
    ]


def test_an_unreadable_moment_is_exit_2(cli) -> None:
    assert cli([], "--as-of", "yesterday") == 2


def test_a_missing_channel_is_exit_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    issues_file = tmp_path / "issues.json"
    issues_file.write_text("[]", encoding="utf-8")
    code = rs.main(["--channel", str(tmp_path / "nowhere"), "--issues-json", str(issues_file)])
    assert code == 2
    assert "cannot read inputs" in capsys.readouterr().err
