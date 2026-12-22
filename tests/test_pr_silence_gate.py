"""Offline regression tests for the pr-silence-gate hook and CLI."""

import io
import json
import os, sys
from datetime import datetime
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import pr_silence_gate as G


REPO = "upstream/project"
ISSUE = f"repos/{REPO}/issues/5"
COMMENTS = f"{ISSUE}/comments?per_page=100"
REVIEWS = f"repos/{REPO}/pulls/5/reviews?per_page=100"
COMMAND = f"gh pr comment 5 -R {REPO} -b 'Following up'"
EARLY = "2026-01-02T10:00:00Z"
MIDDLE = "2026-01-02T11:00:00Z"
LATE = "2026-01-02T12:00:00Z"


class FakeAPI:
    """Return scripted replies and fail on any unexpected path or pagination flag."""

    def __init__(self, replies=None):
        self.replies = {} if replies is None else replies
        self.calls = []

    def __call__(self, path, paginate=False):
        call = (path, paginate)
        self.calls.append(call)
        assert call in self.replies, f"Unexpected API call: {call!r}"
        reply = self.replies[call]
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture
def env():
    """Give each test explicit identities and disable the real log by default."""
    return {"PR_SILENCE_OURS": "Agent", "PR_SILENCE_LOG": "off"}


def comment(login, stamp, user_type="User"):
    """Build the REST comment fields used by the gate."""
    return {"user": {"login": login, "type": user_type}, "created_at": stamp}


def thread_api(*comments):
    """Script issue 5 as our thread with the supplied comments."""
    return FakeAPI({
        (ISSUE, False): {"user": {"login": "Agent"}},
        (COMMENTS, True): list(comments),
    })


def read_log(path):
    """Decode each JSONL row independently."""
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("gh pr comment 5 -R a/b", [("a/b", 5)]),
        ("gh pr review --approve -R a/b 5", [("a/b", 5)]),
        ("gh issue comment --repo=a/b 07", [("a/b", 7)]),
        ("gh issue comment 7 --repo a/b", [("a/b", 7)]),
        ("gh pr comment -b 'body' https://github.com/a/b/pull/5 -R c/d", [("a/b", 5)]),
        ("gh issue comment https://github.com/a/b/issues/7", [("a/b", 7)]),
        (
            "echo start && TOKEN=local gh pr comment 5 -R a/b\n"
            "env MODE=test gh.exe issue comment 7 --repo c/d",
            [("a/b", 5), ("c/d", 7)],
        ),
        (
            "gh pr comment 5 -R a/b -b 'first; gh issue comment 7 --repo c/d'",
            [("a/b", 5)],
        ),
        ('echo "gh pr comment 5 -R a/b"', []),
        ("gh pr comment 5 -b 'no repo'", []),
        ("gh pr review -R a/b --approve", []),
        ("gh issue comment --repo a/b --body 7", []),
        ("gh pr comment 5 -R invalid", []),
        ("gh pr view 5 -R a/b", []),
        ("", []),
    ],
)
def test_targets_in_shell_commands(command, expected):
    """Guard target detection, command order, and quoted text in Bash commands."""
    assert G.targets_in(command) == expected


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ("repos/a/b/issues/5/comments -X POST", [("a/b", 5)]),
        ("--method post repos/a/b/pulls/5/comments", [("a/b", 5)]),
        ("-XPOST repos/a/b/pulls/5/reviews", [("a/b", 5)]),
        ("https://api.github.com/repos/a/b/issues/5/comments?per_page=100 -XPOST", [("a/b", 5)]),
        ("repos/a/b/issues/5/comments", []),
        ("repos/a/b/issues/5/comments -X GET -f per_page=100", []),
        ("repos/a/b/pulls/5/reviews --method=GET --input request.json", []),
        ("repos/a/b/issues/5/comments -X DELETE", []),
        ("repos/a/b/issues/5 -X POST", []),
    ],
)
def test_targets_in_api_calls(arguments, expected):
    """Guard write endpoint matching and precedence of explicit HTTP methods."""
    assert G.targets_in(f"gh api {arguments}") == expected


@pytest.mark.parametrize(
    "body_flag",
    [
        "-f body=text",
        "-F body=text",
        "--field body=text",
        "--raw-field body=text",
        "--input request.json",
        "--field=body=text",
        "--raw-field=body=text",
        "--input=request.json",
    ],
)
def test_api_body_implies_post(body_flag):
    """Guard detection of writes that gh implicitly sends as POST."""
    assert G.targets_in(f"gh api repos/a/b/issues/5/comments {body_flag}") == [("a/b", 5)]


def test_count_silence_replays_events_in_time_order():
    """Guard human resets, multiple own logins, and case-insensitive matching."""
    events = [
        {"login": "SECOND-AGENT", "ts": LATE},
        {"login": "Agent", "ts": EARLY},
        {"login": "Maintainer", "type": "User", "ts": MIDDLE},
        {"login": "Agent", "ts": "2026-01-02T11:30:00Z"},
    ]
    assert G.count_silence(events, {"agent", "second-agent"}) == (
        2, f"Maintainer @ {MIDDLE}",
    )


def test_count_silence_ignores_all_bot_kinds_and_missing_logins():
    """Guard against bots resetting the count or counting as one of our posts."""
    events = [
        {"login": "Agent", "ts": EARLY},
        {"login": "Checker[BOT]", "type": "User", "ts": MIDDLE},
        {"login": "Service", "type": "bOt", "ts": MIDDLE},
        {"login": "CLA-Helper", "type": "User", "ts": MIDDLE},
        {"login": None, "ts": MIDDLE},
        {"login": "Agent", "ts": LATE},
    ]
    ours = {"agent", "checker[bot]", "service", "cla-helper"}
    assert G.count_silence(events, ours, {"cla-helper"}) == (2, None)
    assert G.count_silence([], ours) == (0, None)


def test_latest_human_reply_leaves_no_silence():
    """Guard against carrying an old count forward after a human replies."""
    events = [{"login": "maintainer", "ts": LATE}, {"login": "agent", "ts": EARLY}]
    assert G.count_silence(events, {"agent"}) == (0, f"maintainer @ {LATE}")


def test_assess_own_repo_uses_no_api():
    """Guard the case-insensitive repository owner exemption."""
    api = FakeAPI()
    result = G.assess("Agent/project", 5, {"agent"}, api=api)
    assert (result["verdict"], result["reason"], result["count"]) == ("pass", "own-repo", None)
    assert api.calls == []


def test_assess_someone_elses_thread_fetches_only_issue():
    """Guard the exemption for threads opened by another person."""
    api = FakeAPI({(ISSUE, False): {"user": {"login": "Maintainer"}, "pull_request": {}}})
    result = G.assess(REPO, 5, {"agent"}, api=api)
    assert (result["verdict"], result["reason"]) == ("pass", "not-our-thread")
    assert result["count"] is None
    assert result["author"] == "Maintainer"
    assert api.calls == [(ISSUE, False)]


@pytest.mark.parametrize(
    ("count", "verdict", "reason"),
    [(0, "pass", "under-threshold"), (1, "pass", "under-threshold"),
     (2, "block", "silence"), (3, "block", "silence")],
)
def test_assess_issue_threshold(count, verdict, reason):
    """Guard the inclusive threshold and comments-only pagination for issues."""
    api = thread_api(*(comment("Agent", stamp) for stamp in (EARLY, MIDDLE, LATE)[:count]))
    result = G.assess(REPO, 5, {"agent"}, api=api)
    assert (result["count"], result["verdict"], result["reason"]) == (count, verdict, reason)
    assert result["target"] == f"{REPO}#5"
    assert api.calls == [(ISSUE, False), (COMMENTS, True)]


def test_assess_pull_request_merges_comments_and_submitted_reviews():
    """Guard cross-stream ordering, empty PR metadata, and exclusion of pending reviews."""
    api = FakeAPI({
        (ISSUE, False): {"user": {"login": "Agent"}, "pull_request": {}},
        (COMMENTS, True): [comment("Agent", LATE), comment("Agent", EARLY)],
        (REVIEWS, True): [
            {"user": {"login": "Agent"}, "submitted_at": "2026-01-02T11:30:00Z"},
            {"user": {"login": "Maintainer"}, "submitted_at": MIDDLE},
            {"user": {"login": "Agent"}, "state": "PENDING"},
        ],
    })
    result = G.assess(REPO, 5, {"agent"}, api=api)
    assert (result["verdict"], result["reason"], result["count"]) == ("block", "silence", 2)
    assert result["last_human"] == f"Maintainer @ {MIDDLE}"
    assert api.calls == [(ISSUE, False), (COMMENTS, True), (REVIEWS, True)]


def test_judge_uses_configured_aliases_bots_and_threshold(env):
    """Guard CSV normalization and forwarding of settings to the silence counter."""
    api = thread_api(
        comment("Agent", EARLY),
        comment("CLA-Helper", MIDDLE),
        comment("SECOND-AGENT", LATE),
    )
    env.update(
        PR_SILENCE_OURS=" Agent, , second-agent ",
        PR_SILENCE_BOTS=" CLA-HELPER, ",
        PR_SILENCE_THRESHOLD="3",
    )
    assert G.judge(COMMAND, api=api, env=env) == (0, "")
    env["PR_SILENCE_THRESHOLD"] = "2"
    assert G.judge(COMMAND, api=api, env=env)[0] == 2
    assert api.calls == [(ISSUE, False), (COMMENTS, True)] * 2


@pytest.mark.parametrize("value", ["not-a-number", "0", "-1", "1.5", None])
def test_bad_threshold_falls_back_to_two(value):
    """Guard the default when an explicit threshold is invalid."""
    assert G.threshold_from({"PR_SILENCE_THRESHOLD": value}) == 2


def test_judge_resolves_login_and_reports_block(env):
    """Guard the authenticated-login fallback and the actionable refusal message."""
    del env["PR_SILENCE_OURS"]
    api = thread_api(comment("Agent", EARLY), comment("agent", LATE))
    api.replies[("user", False)] = {"login": "AGENT"}
    code, message = G.judge(COMMAND, api=api, env=env)
    assert code == 2
    assert message.startswith("BLOCKED")
    assert f"{REPO}#5" in message
    assert f"gh pr close 5 -R {REPO}" in message
    assert "SILENCE_OK=1" in message
    assert api.calls == [("user", False), (ISSUE, False), (COMMENTS, True)]


def test_judge_stops_at_first_blocking_target(env, tmp_path):
    """Guard evaluation order and confirm later targets are never fetched after a block."""
    path = tmp_path / "log.jsonl"
    env["PR_SILENCE_LOG"] = str(path)
    api = thread_api(comment("Agent", EARLY), comment("Agent", LATE))
    api.replies[(f"repos/{REPO}/issues/4", False)] = {"user": {"login": "Maintainer"}}
    cmd = f"gh issue comment 4 -R {REPO} && {COMMAND} && gh pr review 6 -R {REPO}"
    code, message = G.judge(cmd, api=api, env=env)
    assert code == 2
    assert f"{REPO}#5" in message
    assert api.calls == [(f"repos/{REPO}/issues/4", False), (ISSUE, False), (COMMENTS, True)]
    rows = read_log(path)
    assert [(row["outcome"], row["target"]) for row in rows] == [
        ("not-our-thread", f"{REPO}#4"),
        ("blocked", f"{REPO}#5"),
    ]
    assert rows[-1]["count"] == 2


@pytest.mark.parametrize(
    ("command", "outcome", "message_prefix"),
    [
        (f"SILENCE_OK=1 {COMMAND}", "bypass", "pr-silence-gate:"),
        ("gh api graphql -f 'query=mutation { addComment }'", "unresolved-graphql", "WARNING"),
    ],
)
def test_judge_bypass_and_graphql_log_without_api(command, outcome, message_prefix, env, tmp_path):
    """Guard the explicit override and the warning for unresolved GraphQL writes."""
    path = tmp_path / "logs" / "events.jsonl"
    env["PR_SILENCE_LOG"] = str(path)
    api = FakeAPI()
    code, message = G.judge(command, api=api, env=env)
    assert code == 0
    assert message.startswith(message_prefix)
    assert api.calls == []
    row, = read_log(path)
    assert row["outcome"] == outcome
    datetime.strptime(row["ts"], "%Y-%m-%dT%H:%M:%SZ")
    assert set(row) == {"ts", "outcome", "cmd"}


@pytest.mark.parametrize("failure_at", ["login", "missing-login", "issue", "comments"])
def test_judge_warns_and_passes_on_unreadable_github(failure_at, env, tmp_path):
    """Guard the hook's fail-open behavior for identity and thread read failures."""
    path = tmp_path / "log.jsonl"
    env["PR_SILENCE_LOG"] = str(path)
    api = thread_api()
    if failure_at in {"login", "missing-login"}:
        del env["PR_SILENCE_OURS"]
        reply = {} if failure_at == "missing-login" else G.GhError("auth unavailable")
        api.replies[("user", False)] = reply
        expected_calls = [("user", False)]
    elif failure_at == "issue":
        api.replies[(ISSUE, False)] = G.GhError("issue unavailable")
        expected_calls = [(ISSUE, False)]
    else:
        api.replies[(COMMENTS, True)] = G.GhError("comments unavailable")
        expected_calls = [(ISSUE, False), (COMMENTS, True)]
    code, message = G.judge(COMMAND, api=api, env=env)
    assert code == 0
    assert message.startswith("WARNING")
    assert api.calls == expected_calls
    row, = read_log(path)
    assert row["outcome"] == "fetch-failed"
    assert row["error"]


def test_judge_read_needs_no_identity(env):
    """Guard the no-op path from API lookups even without a configured login."""
    del env["PR_SILENCE_OURS"]
    api = FakeAPI()
    assert G.judge(f"gh api {ISSUE}/comments", api=api, env=env) == (0, "")
    assert api.calls == []


def test_log_off_does_not_open_a_file(env, monkeypatch):
    """Guard disabled logging against file access, including fallback to the default path."""
    attempts = []

    def record_open(*args, **kwargs):
        attempts.append(args)
        raise OSError("file access attempted")

    monkeypatch.setattr(G, "open", record_open, raising=False)
    G.log_event("blocked", env=env)
    assert attempts == []


def test_unwritable_log_does_not_change_verdict(env, tmp_path):
    """Guard blocking when the configured log path has a file in place of its directory."""
    parent = tmp_path / "file"
    parent.write_text("existing data", encoding="utf-8")
    env["PR_SILENCE_LOG"] = str(parent / "log.jsonl")
    api = thread_api(comment("Agent", EARLY), comment("Agent", LATE))
    assert G.judge(COMMAND, api=api, env=env)[0] == 2
    assert parent.read_text(encoding="utf-8") == "existing data"


@pytest.mark.parametrize("tool_name", ["Bash", "PowerShell", None])
def test_hook_blocks_supported_tool_calls(tool_name, env, capsys):
    """Guard hook routing and delivery of the refusal on stderr only."""
    data = {"tool_input": {"command": COMMAND}}
    if tool_name is not None:
        data["tool_name"] = tool_name
    api = thread_api(comment("Agent", EARLY), comment("Agent", LATE))
    assert G.run_hook(io.StringIO(json.dumps(data)), api=api, env=env) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("BLOCKED")
    assert f"{REPO}#5" in captured.err


@pytest.mark.parametrize(
    "payload",
    [
        "{broken json",
        "null",
        "[]",
        '{"tool_name": "Bash", "tool_input": null}',
        '{"tool_name": "Bash", "tool_input": {"command": 17}}',
        json.dumps({"tool_name": "Read", "tool_input": {"command": COMMAND}}),
    ],
)
def test_hook_ignores_invalid_or_unrelated_payloads(payload, env, capsys):
    """Guard silent exit zero without API calls for unusable or unrelated hook input."""
    api = FakeAPI()
    assert G.run_hook(io.StringIO(payload), api=api, env=env) == 0
    assert api.calls == []
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")


@pytest.mark.parametrize(
    ("spec", "comments", "code", "verdict"),
    [
        (f"{REPO}#5", [comment("Agent", EARLY)], 0, "PASS"),
        (f"https://github.com/{REPO}/pull/5", [comment("Agent", EARLY), comment("Agent", LATE)], 1, "BLOCK"),
    ],
)
def test_check_prints_count_and_verdict(spec, comments, code, verdict, env, capsys):
    """Guard both spec forms, the reported count, and check-specific exit codes."""
    api = thread_api(*comments)
    assert G.run_check(spec, api=api, env=env) == code
    captured = capsys.readouterr()
    assert captured.out.startswith(f"{REPO}#5: {len(comments)} of our comments/reviews")
    assert f"Verdict: {verdict}" in captured.out
    assert captured.err == ""


def test_check_json_emits_one_result_object(env, capsys):
    """Guard the machine-readable output for a GitHub issue URL."""
    api = thread_api()
    assert G.run_check(f"https://github.com/{REPO}/issues/5", as_json=True, api=api, env=env) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "target": f"{REPO}#5",
        "verdict": "pass",
        "reason": "under-threshold",
        "count": 0,
        "last_human": None,
        "author": "Agent",
        "threshold": 2,
    }
    assert captured.err == ""


def test_check_unreadable_returns_four(env, capsys):
    """Guard the diagnostic exit code when GitHub cannot supply a verdict."""
    api = FakeAPI({(ISSUE, False): G.GhError("HTTP 404")})
    assert G.run_check(f"{REPO}#5", as_json=True, api=api, env=env) == 4
    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"could not read {REPO}#5" in captured.err
    assert "HTTP 404" in captured.err


@pytest.mark.parametrize("spec", ["", "upstream/project", "upstream/project#abc"])
def test_check_bad_spec_returns_usage_error(spec, env, capsys):
    """Guard syntax validation before any API call."""
    api = FakeAPI()
    assert G.run_check(spec, api=api, env=env) == 64
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("usage:")
    assert api.calls == []


def test_gh_api_merges_paginated_documents(monkeypatch):
    """Guard concatenated-page decoding and the exact read-only gh invocation."""
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=0, stdout='[{"id": 1}][{"id": 2}]\n[]', stderr="")

    monkeypatch.setattr(G.subprocess, "run", fake_run)
    assert G.gh_api(COMMENTS, paginate=True, timeout=7) == [{"id": 1}, {"id": 2}]
    assert calls == [
        (["gh", "api", COMMENTS, "--paginate"], {"capture_output": True, "text": True, "timeout": 7}),
    ]


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "paginate", "message"),
    [
        (1, "", "HTTP 403\n", False, "HTTP 403"),
        (0, "not json", "", False, "not JSON"),
        (0, " \n", "", False, "empty answer"),
        (0, '{"id": 1}', "", True, "expected a list"),
    ],
)
def test_gh_api_rejects_failed_or_unusable_output(
    monkeypatch, returncode, stdout, stderr, paginate, message
):
    """Guard translation of command failures and bad pagination output into GhError."""

    def fake_run(*args, **kwargs):
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(G.subprocess, "run", fake_run)
    with pytest.raises(G.GhError, match=message):
        G.gh_api(COMMENTS, paginate=paginate)


@pytest.mark.parametrize(
    "error",
    [FileNotFoundError("gh"), G.subprocess.TimeoutExpired(cmd=["gh"], timeout=7)],
)
def test_gh_api_wraps_subprocess_exceptions(monkeypatch, error):
    """Guard consistent GhError handling for a missing executable or timeout."""

    def fake_run(*args, **kwargs):
        raise error

    monkeypatch.setattr(G.subprocess, "run", fake_run)
    with pytest.raises(G.GhError, match="gh did not run"):
        G.gh_api(ISSUE, timeout=7)
