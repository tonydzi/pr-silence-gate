# pr-silence-gate

Maintainers close PRs because of queue noise, not because of code. This gate makes your agent stop after two unanswered comments.

An AI coding agent that opened a pull request in someone else's repository likes to "follow up": a status note, a
gentle reminder, one more clarification. Each one looks reasonable. Together they are a queue of notifications
from the same author with no reply in between, and the maintainer closes the PR without a word.

`pr-silence-gate` is a PreToolUse hook for Claude Code and a plain CLI check for Codex, Gemini CLI or any script.
It reads the shell command that is about to run. If the command would post a comment or review on a thread that
you opened in a foreign repository, and you already have 2 or more comments or reviews there after the last
reply from another human, the command is refused with exit code 2 and an explanation the agent can read.

- Python 3.9+, standard library only. Needs the [GitHub CLI](https://cli.github.com) (`gh`), logged in.
- Read-only: every GitHub call the gate makes is a GET. It never posts, edits or deletes anything.
- Bots do not reset the counter. Only a reply from a human who is not you does.
- If GitHub cannot be read, the command passes with a warning. The gate never blocks on its own failure.

## Quickstart

```sh
git clone https://github.com/tonydzi/pr-silence-gate
cd pr-silence-gate

# 1. Ask about one thread (read-only)
python3 scripts/pr_silence_gate.py check owner/repo#123
# owner/repo#123: 2 of our comments/reviews since the last reply from another human (last human: nobody yet). Verdict: BLOCK (threshold 2)
# exit code: 0 = a comment would pass, 1 = it would be blocked, 4 = GitHub could not be read

# 2. Judge a shell command the way the hook does
python3 scripts/pr_silence_gate.py judge 'gh pr comment 123 -R owner/repo --body "any update?"'
# exit code: 0 = run it, 2 = refused (reason on stderr)

# 3. Feed it a Claude Code hook payload by hand
echo '{"tool_name":"Bash","tool_input":{"command":"gh pr comment 123 -R owner/repo --body hi"}}' \
  | python3 scripts/pr_silence_gate.py
```

`check --json` prints one JSON object: `target`, `verdict` (`pass` or `block`), `reason` (`own-repo`,
`not-our-thread`, `under-threshold`, `silence`), `count`, `last_human`, `author`, `threshold`.

### Claude Code hook

Add this to `~/.claude/settings.json` (all projects) or `.claude/settings.json` (one project). Replace the path
with the absolute path of your clone:

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "command": "python3 /absolute/path/to/pr-silence-gate/scripts/pr_silence_gate.py"
          }
        ]
      }
    ]
  }
}
```

On Windows use `"matcher": "Bash|PowerShell"` and `python` if `python3` is not on PATH. If you install the
repository as a Claude Code plugin (see below), `hooks/hooks.json` registers the same hook for you.

When the gate blocks, the agent sees:

```
BLOCKED by pr-silence-gate: owner/repo#123 already has 2 of our comments/reviews after the last reply from another
human (last human: nobody yet). Maintainers close pull requests because of queue noise, not because of code.
Two moves are left: (a) stay silent and let the thread wait; (b) close it yourself with one line of thanks: ...
Legitimate exception (for example a stale bot that announced a deletion date): put SILENCE_OK=1 in front of the
command and tell the user why.
```

### Codex, Gemini CLI, scripts

There is no hook to register, so call the check before the comment and chain with `&&`:

```sh
python3 scripts/pr_silence_gate.py check owner/repo#123 && gh pr comment 123 -R owner/repo --body-file reply.md
```

Chain with `&&`, not `;`. With `;` the comment is sent even when the check says no.

## Options

| Setting | Meaning |
|---|---|
| `PR_SILENCE_OURS` | Comma list of GitHub logins that count as "us" (you, your bot account). Default: the login from `gh api user` |
| `PR_SILENCE_BOTS` | Comma list of extra logins treated as bots (for example a CLA bot that runs as a normal user account) |
| `PR_SILENCE_THRESHOLD` | How many unanswered comments are allowed before the next one is blocked. Default `2` |
| `PR_SILENCE_LOG` | JSONL log path, or `off`. Default `~/.pr-silence-gate/log.jsonl` |
| `SILENCE_OK=1` (command prefix) | Deliberate override for one command, for example `SILENCE_OK=1 gh pr comment ...`. Written to the log as `bypass` |

Set `PR_SILENCE_OURS` if you can: then a comment in your own repository costs zero network calls.

## How it works

1. **Parse the command.** The line is split into simple commands with quotes respected. These forms count as a
   write: `gh pr comment <N|url>`, `gh pr review <N|url>`, `gh issue comment <N|url>` (number with
   `-R/--repo owner/repo`, or a full URL), and `gh api repos/o/r/issues/N/comments`, `pulls/N/comments` or
   `pulls/N/reviews` with `-X POST`, or with a body flag (`-f`, `-F`, `--field`, `--raw-field`, `--input`) and no
   explicit method. A plain GET and text inside quotes (`echo "gh pr comment ..."`) are not writes.
2. **Own repository:** the owner is one of "us" -> pass, the thread is not read.
3. **Whose thread:** one call to `repos/o/r/issues/N`. Opened by someone else (you are a reviewer there) -> pass.
4. **Count:** all issue comments plus, for a pull request, all submitted reviews, every page, sorted by time.
   Replay them: a bot (login ending in `[bot]`, user type `Bot`, or listed in `PR_SILENCE_BOTS`) changes nothing;
   one of ours adds 1; any other human resets the counter to 0.
5. **Verdict:** counter >= threshold -> exit 2 with the message above. Otherwise exit 0.

Every decision is appended to the log as one JSON line: UTC time, outcome (`blocked`, `under-threshold`,
`own-repo`, `not-our-thread`, `bypass`, `fetch-failed`, `unresolved-graphql`), target and count. No hostname,
no user name. A `bypass` or `unresolved-graphql` row also keeps the first 200 characters of the command.

## Why this exists

A pull request in a large open-source repository got one review from a maintainer. The agent answered it with a
fix, which was right. Then it posted four more comments over the next days: a status note, a reminder, a
clarification, another reminder. That made five moves in a row with no reply from anyone in the repository. The
maintainer closed the PR without a comment.

The rule "a second bump needs new value" was already written down in the agent's instructions. It had no number in
it, and every comment was declared "new value". A written rule did not stop the agent. An exit code on the command
does, whichever session or scheduled job the command comes from.

## Limits

- **Only explicit targets.** `gh pr comment --body ...` on the current branch, or a number without
  `-R owner/repo`, is not resolved and passes. Write the target explicitly if you want it checked.
- **Raw GraphQL is not parsed.** `gh api graphql ... addComment` passes with a warning and a log row.
- **`curl`, the web UI, other clients and MCP GitHub tools are not seen.** The hook reads shell commands only.
- **It counts, it does not read.** A comment with real news (a release that changes the picture) is blocked the
  same as "any update?". That is what `SILENCE_OK=1` is for.
- **Closed threads are not treated specially.** The gate does not block a comment just because the PR is closed.
- **Synthetic accounts without a `[bot]` suffix** count as humans and reset the counter, unless you list them in
  `PR_SILENCE_BOTS`.
- **Fetch failure means pass.** No network, `gh` not logged in, a private repo you cannot read: the command runs
  and a warning is printed. In Claude Code, stderr of a passing hook is visible only in verbose mode.
- **Cost:** up to three `gh api` reads per checked command (more on threads with over 100 comments), plus one
  `gh api user` when `PR_SILENCE_OURS` is not set.
- Tested on macOS with Python 3.9 and gh 2.104. Windows and Linux are not verified.

## Install as an agent plugin or skill

The skill lives in [`skills/pr-silence-gate/SKILL.md`](skills/pr-silence-gate/SKILL.md) in the open Agent Skills
format (YAML frontmatter `name` + `description`). It covers when to use the gate, the steps, the checks to run
before saying done, and the known failure modes. The skill calls `scripts/pr_silence_gate.py`, so the agent needs
the repository (a plugin install brings it along).

- **Any agent, one command** ([skills CLI](https://github.com/vercel-labs/skills)):
  `npx skills add tonydzi/pr-silence-gate`
- **Claude Code plugin** (manifest `.claude-plugin/plugin.json`, marketplace `.claude-plugin/marketplace.json`,
  hook `hooks/hooks.json`):
  `/plugin install pr-silence-gate --marketplace tonydzi/pr-silence-gate`
  (older Claude Code: `/plugin marketplace add tonydzi/pr-silence-gate`, then `/plugin install pr-silence-gate@pr-silence-gate`).
- **Codex plugin** (manifest `.codex-plugin/plugin.json`, icon `assets/icon.png`): add this repository as a plugin
  source in Codex and install `pr-silence-gate`, or copy `skills/pr-silence-gate` into `~/.agents/skills/`.
- **Gemini CLI extension** (manifest `gemini-extension.json`):
  `gemini extensions install https://github.com/tonydzi/pr-silence-gate`
- **Manual:** copy `skills/pr-silence-gate` to `~/.claude/skills/` (Claude Code) or to the skills folder your agent reads,
  or point the agent at `SKILL.md` ("follow skills/pr-silence-gate/SKILL.md"). The hook itself is one settings
  entry, see [Claude Code hook](#claude-code-hook).

## Other scripts

- `tools/make_icon.py` redraws `assets/icon.png` with the standard library only.

## Security

See [SECURITY.md](SECURITY.md): report through a private GitHub security advisory. The gate only reads from
GitHub through your own `gh` login and writes one local log file.

## Tests

```sh
python3 -m pytest -q tests
```

The tests run without network: the single `gh api` function is replaced by a fake.

## Who made this

Anton Dziatkovskii, engineer at Palo Alto AI Research Lab - https://github.com/tonydzi

## License

MIT, see [LICENSE.md](LICENSE.md). Copyright 2026 Anton Dziatkovskii.
