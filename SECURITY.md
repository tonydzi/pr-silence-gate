# Security policy

## Reporting a vulnerability

Please report security issues privately through a GitHub security advisory:
open https://github.com/tonydzi/pr-silence-gate/security/advisories/new
(repository tab **Security** → **Report a vulnerability**). Do not open a public issue for a vulnerability.
You should get a first answer within 7 days.

## What this tool touches

- **Network:** only through the GitHub CLI, and only GET requests: `gh api user`, `gh api repos/o/r/issues/N`,
  `.../issues/N/comments` and `.../pulls/N/reviews`. It never posts, edits or deletes anything on GitHub.
- **Credentials:** none of its own. It uses whatever login your `gh` already has and never reads, prints or
  stores the token.
- **Commands:** the command it inspects is parsed as text and never executed. The only process it starts is `gh api`,
  with an argument list (no shell).
- **Files:** it appends to one local JSONL log (`~/.pr-silence-gate/log.jsonl`, or the path in `PR_SILENCE_LOG`;
  `off` disables it). Rows hold a UTC time, the outcome, `owner/repo#N` and the count. Rows for a `SILENCE_OK=1`
  override or an unresolved GraphQL call also hold the first 200 characters of the command, which may include part
  of a comment body. The log has no hostname and no user name.

Relevant reports include, for example: a crafted command line or GitHub API answer that makes the gate execute
code, write outside the log file, or let a comment through that the documented rules say must be blocked.

## Supported versions

Only the latest commit on `main` is supported.
