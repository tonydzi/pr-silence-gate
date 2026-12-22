"""Author smoke tests for pr_silence_gate: packaging facts and the documented story end to end.

These complement the main behaviour tests in this folder. No network: `gh api` is replaced by FakeApi.
"""
import io
import json
import os
import sys

REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(REPO, "scripts"))
import pr_silence_gate as G  # noqa: E402


class FakeApi:
    """Stands in for G.gh_api: serves one thread opened by `me` and records every path asked."""

    def __init__(self, comments, reviews=(), author="me", is_pr=True):
        self.comments, self.reviews, self.author, self.is_pr = list(comments), list(reviews), author, is_pr
        self.calls = []

    def __call__(self, path, paginate=False):
        self.calls.append(path)
        if path == "user":
            return {"login": "me"}
        if path.endswith("/comments?per_page=100"):
            return self.comments
        if path.endswith("/reviews?per_page=100"):
            return self.reviews
        issue = {"user": {"login": self.author}}
        if self.is_pr:
            issue["pull_request"] = {}
        return issue


def comment(login, ts, user_type="User"):
    """One REST issue comment reduced to the fields the gate reads."""
    return {"user": {"login": login, "type": user_type}, "created_at": ts}


def test_story_five_moves_after_one_review_is_blocked(tmp_path):
    """Guards the motivating case: a maintainer review, then our reply and more comments, gets refused."""
    api = FakeApi(
        comments=[comment("me", "2026-01-0%dT00:00:00Z" % day) for day in (3, 4, 5, 6)],
        reviews=[{"user": {"login": "maintainer", "type": "User"}, "submitted_at": "2026-01-01T00:00:00Z"},
                 {"user": {"login": "me", "type": "User"}, "submitted_at": "2026-01-02T00:00:00Z"}])
    env = {"PR_SILENCE_LOG": str(tmp_path / "log.jsonl")}
    code, message = G.judge("gh pr comment 7 -R them/project --body-file reply.md", api, env)
    assert code == 2
    assert "them/project#7" in message and "5 of our" in message and "maintainer" in message
    row = json.loads((tmp_path / "log.jsonl").read_text().splitlines()[-1])
    assert row["outcome"] == "blocked" and row["count"] == 5
    assert "host" not in row and "node" not in row


def test_bot_comment_between_ours_does_not_reset(tmp_path):
    """Guards the bot rule end to end: a CI bot after our first comment must not buy us another one."""
    api = FakeApi([comment("me", "2026-01-01T00:00:00Z"),
                   comment("ci[bot]", "2026-01-02T00:00:00Z", "Bot"),
                   comment("me", "2026-01-03T00:00:00Z")])
    code, _ = G.judge("gh issue comment 7 --repo them/project --body x", api, {"PR_SILENCE_LOG": "off"})
    assert code == 2


def test_hook_payload_roundtrip_prints_reason_on_stderr(capsys):
    """Guards the hook contract: exit 2 and the explanation on stderr for a Claude Code payload."""
    api = FakeApi([comment("me", "2026-01-01T00:00:00Z"), comment("me", "2026-01-02T00:00:00Z")])
    payload = {"tool_name": "Bash", "tool_input": {"command": "gh pr comment 7 -R them/project -b hi"}}
    code = G.run_hook(io.StringIO(json.dumps(payload)), api, {"PR_SILENCE_LOG": "off"})
    assert code == 2
    assert capsys.readouterr().err.startswith("BLOCKED")


def test_plugin_hook_file_points_at_the_script():
    """Guards the packaging: hooks/hooks.json must register a PreToolUse Bash hook for the real script."""
    with open(os.path.join(REPO, "hooks", "hooks.json"), encoding="utf-8") as handle:
        entry = json.load(handle)["hooks"]["PreToolUse"][0]
    assert entry["matcher"] == "Bash"
    assert entry["hooks"][0]["command"].endswith('scripts/pr_silence_gate.py"')
    assert os.path.isfile(os.path.join(REPO, "scripts", "pr_silence_gate.py"))


def test_manifest_versions_agree():
    """Guards the release: every manifest carries the same name and version 0.1.0."""
    for rel in (".claude-plugin/plugin.json", ".codex-plugin/plugin.json", "gemini-extension.json"):
        with open(os.path.join(REPO, rel), encoding="utf-8") as handle:
            data = json.load(handle)
        assert (data["name"], data["version"]) == ("pr-silence-gate", "0.1.0"), rel
