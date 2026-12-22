"""Test command forms and scoped overrides for the silence gate."""

import importlib.util
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "pr_silence_gate.py"
SPEC = importlib.util.spec_from_file_location("pr_silence_gate", SCRIPT)
GATE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(GATE)
ENV = {"PR_SILENCE_OURS": "me", "PR_SILENCE_LOG": "off"}


def fake_api(path, paginate=False):
    """Return one issue and three unanswered comments without network access."""
    if path == "repos/o/r/issues/5":
        return {"user": {"login": "me"}}
    if path == "repos/o/r/issues/5/comments?per_page=100":
        assert paginate
        return [
            {
                "user": {"login": "me", "type": "User"},
                "created_at": "2024-01-0{}T00:00:00Z".format(day),
            }
            for day in (1, 2, 3)
        ]
    raise AssertionError("Unexpected API request: {}".format(path))


@pytest.mark.parametrize(
    "command",
    [
        "gh pr comment 5 -Ro/r -b x",
        "gh pr -R o/r comment 5 -b x",
        "gh api repos/o/r/pulls/5/comments/77/replies -f body=x",
        "gh api repos/o/r/issues/5/comments -fbody=x",
        "gh pr comment -R o/r --editor 5",
        "gh pr comment -R o/r -e 5",
        "gh pr review -R o/r -cb text 5",
        "export SILENCE_OK=1; unset SILENCE_OK; gh pr comment 5 -R o/r -b x",
        "export SILENCE_OK=1; export SILENCE_OK=0; gh pr comment 5 -R o/r -b x",
        "$env:SILENCE_OK=1; Remove-Item Env:SILENCE_OK; gh pr comment 5 -R o/r -b x",
        "$env:SILENCE_OK=1; $env:SILENCE_OK=0; gh pr comment 5 -R o/r -b x",
        "SILENCE_OK=1; gh pr comment 5 -R o/r -b x",
        "echo a; SILENCE_OK=1 true; gh pr comment 5 -R o/r -b x",
        'gh pr comment 5 -R o/r -b "first line\nSILENCE_OK=1"',
    ],
)
def test_write_forms_are_blocked(command):
    """Block writes even when a different command or quoted text mentions the override."""
    code, _ = GATE.judge(command, api=fake_api, env=ENV)
    assert code == 2


@pytest.mark.parametrize(
    "command",
    [
        "SILENCE_OK=1 gh pr comment 5 -R o/r -b x",
        "env SILENCE_OK=1 gh pr comment 5 -R o/r -b x",
        "export SILENCE_OK=1; gh pr comment 5 -R o/r -b x",
        "$env:SILENCE_OK=1; gh pr comment 5 -R o/r -b x",
        "gh api repos/o/r/pulls/5/comments/77/replies",
    ],
)
def test_overrides_and_reads_pass(command):
    """Keep legitimate overrides and body-free reads unchanged."""
    code, _ = GATE.judge(command, api=fake_api, env=ENV)
    assert code == 0
