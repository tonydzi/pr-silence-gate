#!/usr/bin/env python3
"""pr-silence-gate: stop an AI coding agent from posting a third comment into silence.

What it does
    Looks at a shell command that is about to run. If the command posts a comment or review to a
    pull request or issue (`gh pr comment`, `gh pr review`, `gh issue comment`, or a writing
    `gh api repos/OWNER/REPO/issues/N/comments` call), and
      * the repository belongs to somebody else,
      * the thread was opened by us, and
      * we already posted THRESHOLD (default 2) or more comments/reviews after the last comment by
        a human who is not us (bots never reset the counter),
    then the command is refused with exit code 2 and a short explanation on stderr.

Why
    Maintainers close pull requests because of queue noise, not because of code. A written rule
    ("do not bump twice") does not stop an agent; an exit code on the command itself does.

Modes
    hook     (default, no arguments) read a Claude Code PreToolUse JSON object on stdin.
             Exit 0 = let the command run, exit 2 = block it (stderr goes back to the agent).
    judge    `pr_silence_gate.py judge "<shell command>"`: same verdict for any other agent or script.
    check    `pr_silence_gate.py check owner/repo#N [--json]`: print the count and the verdict.
             Exit 0 = a comment would pass, 1 = it would be blocked, 4 = GitHub could not be read.

Environment
    PR_SILENCE_OURS       comma list of logins that count as "us". Default: `gh api user`.
    PR_SILENCE_BOTS       comma list of extra logins to treat as bots (CLA bots with a user account).
    PR_SILENCE_THRESHOLD  how many unanswered comments are allowed before blocking. Default 2.
    PR_SILENCE_LOG        JSONL log path, or `off`. Default ~/.pr-silence-gate/log.jsonl.

What it does NOT do
    It never posts, edits or deletes anything on GitHub: every `gh api` call it makes is a GET.
    It does not judge the text of the comment, does not resolve a pull request from the current
    branch (a command without an explicit number plus `-R owner/repo`, or without a URL, passes),
    and does not parse raw GraphQL mutations (it only warns about `addComment`).

Requires Python 3.9+ (standard library only) and an authenticated GitHub CLI (`gh`).
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time

DEFAULT_THRESHOLD = 2
DEFAULT_LOG = os.path.join("~", ".pr-silence-gate", "log.jsonl")
NAME = "pr-silence-gate"

# One token that sets the override: `SILENCE_OK=1`, or `$env:SILENCE_OK=1` in PowerShell.
UNLOCK_RE = re.compile(r"^(?:\$env:)?SILENCE_OK=['\"]?1['\"]?$", re.I)
# Fallback segment splitter, used only when the command cannot be tokenised (unbalanced quotes).
SPLIT_RE = re.compile(r"\|\||&&|;|\||\n")
# A pull request or issue URL given as the positional argument of `gh pr comment <url>`.
URL_RE = re.compile(r"github\.com/([\w.-]+)/([\w.-]+)/(?:pull|issues)/(\d+)")
# REST endpoints that create a comment or a review when written to.
API_RE = re.compile(
    r"^(?:https://api\.github\.com)?/?repos/([\w.-]+)/([\w.-]+)/"
    r"(?:issues/(\d+)/comments|pulls/(\d+)/(?:comments(?:/\d+/replies)?|reviews))(?:\?.*)?$")
# A raw GraphQL comment mutation: the target is a node id, so the thread cannot be resolved here.
GQL_ADD_RE = re.compile(r"\baddComment\b")
# Shell operators that end one simple command.
OPERATORS = {";", "&&", "||", "|", "&", "|&", "(", ")", ";;"}
# `gh pr comment/review` flags that take no value; every other flag swallows the next token.
BARE_FLAGS = ("--web", "--comment", "--approve", "--request-changes", "--edit-last",
              "-w", "-c", "-a", "-r", "--delete-last", "--yes", "--create-if-none", "--editor", "-e")
# `gh api` flags that carry a request body and therefore turn the call into a POST.
BODY_FLAGS = ("-f", "-F", "--field", "--raw-field", "--input")
WRITE_SUBCOMMANDS = (("pr", "comment"), ("pr", "review"), ("issue", "comment"))


class GhError(Exception):
    """GitHub could not be read (gh missing, not logged in, network down, 404, timeout)."""


def gh_api(path, paginate=False, timeout=60):
    """The single network door: run `gh api <path>` (always a GET) and return parsed JSON.

    Inputs: REST path such as `repos/o/r/issues/5`; `paginate=True` adds `--paginate` and joins
    the pages of a list endpoint into one list.
    Output: the decoded JSON value (dict, or list for list endpoints).
    Raises GhError on any failure. Tests replace this function, so they need no network.
    Does NOT send a request body and never uses a write method.
    """
    cmd = ["gh", "api", path] + (["--paginate"] if paginate else [])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GhError("gh did not run: %s" % exc)
    if proc.returncode != 0:
        raise GhError((proc.stderr or proc.stdout or "gh exit %s" % proc.returncode).strip()[:300])
    # `gh api --paginate` prints one JSON document per page, back to back: decode them one by one.
    docs, text, pos, decoder = [], proc.stdout or "", 0, json.JSONDecoder()
    try:
        while True:
            while pos < len(text) and text[pos].isspace():
                pos += 1
            if pos >= len(text):
                break
            doc, pos = decoder.raw_decode(text, pos)
            docs.append(doc)
    except ValueError as exc:
        raise GhError("gh returned text that is not JSON: %s" % exc)
    if not docs:
        raise GhError("gh returned an empty answer for %s" % path)
    if paginate:
        merged = []
        for doc in docs:
            if not isinstance(doc, list):
                raise GhError("expected a list from %s" % path)
            merged.extend(doc)
        return merged
    return docs[0]


def _csv_set(value):
    """Turn `"Alice, bob"` into `{"alice", "bob"}` (lower case, empty items dropped)."""
    return {item.strip().lower() for item in (value or "").split(",") if item.strip()}


def resolve_ours(env=None, api=gh_api):
    """Return the set of lower-case logins that count as "us".

    Source 1: env `PR_SILENCE_OURS` (comma list), zero network calls.
    Source 2: the login of the authenticated gh user (`gh api user`), one call.
    Raises GhError when neither gives a login; the caller then lets the command pass with a warning.
    """
    env = os.environ if env is None else env
    ours = _csv_set(env.get("PR_SILENCE_OURS"))
    if ours:
        return ours
    user = api("user")
    login = (user.get("login") if isinstance(user, dict) else None) or ""
    if not login:
        raise GhError("could not learn our login: set PR_SILENCE_OURS or run `gh auth login`")
    return {login.lower()}


def threshold_from(env=None):
    """Read `PR_SILENCE_THRESHOLD`; anything that is not an integer >= 1 falls back to the default 2."""
    env = os.environ if env is None else env
    try:
        value = int(env.get("PR_SILENCE_THRESHOLD", DEFAULT_THRESHOLD))
    except (TypeError, ValueError):
        return DEFAULT_THRESHOLD
    return value if value >= 1 else DEFAULT_THRESHOLD


def log_event(outcome, extra=None, env=None):
    """Append one JSON line (UTC time, outcome, extra fields) to the log; never raises.

    The row carries no hostname and no user name. `PR_SILENCE_LOG=off` disables logging.
    A log that cannot be written must not break the gate, so every error is swallowed.
    """
    env = os.environ if env is None else env
    path = env.get("PR_SILENCE_LOG") or DEFAULT_LOG
    if path.strip().lower() == "off":
        return
    try:
        path = os.path.expanduser(path)
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "outcome": outcome}
        row.update(extra or {})
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _segments(cmd):
    """Split a shell command line into simple commands, each a list of tokens.

    Quotes are respected, so a `;` or `|` inside a comment body does not start a new command.
    A line break ends a command like `;` does. If the text cannot be tokenised (an unbalanced
    quote, typical for heredoc bodies) it falls back to a plain split on operators and whitespace.
    """
    text = cmd or ""
    try:
        lexer = shlex.shlex(text.replace("\n", " ; "), posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return [seg.split() for seg in SPLIT_RE.split(text) if seg.split()]
    segments, current = [], []
    for token in tokens:
        if token in OPERATORS:
            if current:
                segments.append(current)
            current = []
        else:
            current.append(token)
    if current:
        segments.append(current)
    return segments


def _flag_value(tokens, names):
    """Value of the first flag from `names`, written as `-R value`, `--repo=value` or `-Rvalue`."""
    for index, token in enumerate(tokens):
        for name in names:
            if token == name and index + 1 < len(tokens):
                return tokens[index + 1]
            if token.startswith(name + "="):
                return token.split("=", 1)[1]
            if len(name) == 2 and token.startswith(name) and len(token) > 2:
                return token[2:]
    return None


def _first_positional(tokens, start):
    """First token from `start` that is neither a flag nor the value of a flag (the PR number or URL)."""
    skip = False
    for token in tokens[start:]:
        if skip:
            skip = False
            continue
        if token.startswith("-"):
            if token.startswith("--"):
                skip = "=" not in token and token not in BARE_FLAGS
            else:
                # Short flags can be glued: `-cb text` is -c plus -b with a value in the next token,
                # `-Rowner/repo` carries its value inside. The first flag that takes a value ends the run.
                letters = token[1:]
                while letters and "-" + letters[0] in BARE_FLAGS:
                    letters = letters[1:]
                skip = len(letters) == 1
            continue
        return token
    return None


def _strip_prefix(tokens):
    """Drop leading `VAR=value` assignments and the `env` wrapper so that `gh` becomes token 0."""
    index = 0
    while index < len(tokens) and (tokens[index] == "env"
                                   or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[index])):
        index += 1
    return tokens[index:]


def _is_unlocked(tokens):
    """True when SILENCE_OK=1 stands among the assignments in FRONT of this one simple command.

    The same text inside a quoted comment body or on another command does not count.
    """
    prefix = tokens[:len(tokens) - len(_strip_prefix(tokens))]
    return any(UNLOCK_RE.match(token) for token in prefix)


def _sets_unlock(tokens):
    """True for a segment that only sets the variable (`export SILENCE_OK=1`, `$env:SILENCE_OK = 1`).

    Such a segment unlocks the commands after it on the same line, as it would in the shell.
    """
    if tokens and tokens[0] == "export":
        return any(UNLOCK_RE.match(token) for token in tokens[1:])
    # A bare `SILENCE_OK=1;` is a shell variable that never reaches the next command: not an override.
    joined = "".join(tokens)
    return joined.lower().startswith("$env:") and bool(UNLOCK_RE.match(joined))


def targets_in(cmd):
    """Threads the command would write to, as a list of `("owner/repo", number)`; see `_scan`."""
    return [(repo, number) for repo, number, _ in _scan(cmd)]


def _scan(cmd):
    """Find every thread the command would WRITE a comment or review to.

    Input: the full shell command line. Output: list of `("owner/repo", number, unlocked)`, where
    unlocked says that SILENCE_OK=1 applies to that very command. updated: 2026-12-22
    Reads (`gh api .../comments` without a body flag or with an explicit GET), prose that merely
    mentions `gh pr comment`, and commands whose thread cannot be named from the text (no number,
    or a number without `-R owner/repo`) produce nothing.
    """
    found, unlocked_line = [], False
    for raw in _segments(cmd):
        # A segment that only touches the variable switches the override for the rest of the line:
        # `export SILENCE_OK=1` on, `unset SILENCE_OK` or `export SILENCE_OK=0` off again.
        if re.match(r"(?:(?:export|unset|remove-item|ri)\b.*\bSILENCE_OK\b|\$env:SILENCE_OK\b)", " ".join(raw), re.I):
            unlocked_line = _sets_unlock(raw)
            continue
        unlocked = unlocked_line or _is_unlocked(raw)
        tokens = _strip_prefix(raw)
        # `gh pr -R owner/repo comment 5` is the same command as `gh pr comment 5 -R owner/repo`.
        if len(tokens) > 3 and re.match(r"^(-R|--repo)", tokens[2]):
            width = 2 if tokens[2] in ("-R", "--repo") else 1
            tokens = tokens[:2] + tokens[2 + width:] + tokens[2:2 + width]
        if len(tokens) < 3 or os.path.basename(tokens[0]) not in ("gh", "gh.exe"):
            continue
        if tokens[1] == "api":
            path = next((t for t in tokens[2:] if not t.startswith("-") and "repos/" in t), None)
            match = API_RE.match(path or "")
            if not match:
                continue
            method = _flag_value(tokens, ["-X", "--method"])
            if method:  # an explicit method wins: `-X GET -f per_page=100` is a read
                writes = method.upper() == "POST"
            else:
                writes = any(t in BODY_FLAGS or t.startswith(("-f", "-F", "--field=", "--raw-field=", "--input="))
                             for t in tokens)
            if writes:
                found.append(("%s/%s" % (match.group(1), match.group(2)),
                              int(match.group(3) or match.group(4)), unlocked))
            continue
        if (tokens[1], tokens[2]) not in WRITE_SUBCOMMANDS:
            continue
        target = _first_positional(tokens, 3)
        repo = _flag_value(tokens, ["-R", "--repo"])
        url = URL_RE.search(target or "")
        if url:
            found.append(("%s/%s" % (url.group(1), url.group(2)), int(url.group(3)), unlocked))
        elif target and target.isdigit() and repo and re.match(r"^[\w.-]+/[\w.-]+$", repo):
            found.append((repo, int(target), unlocked))
    return found


def is_bot(login, user_type="", extra_bots=()):
    """True for accounts whose comments must not reset the silence counter.

    A bot is a login ending in `[bot]`, a user of type `Bot`, or a login listed in PR_SILENCE_BOTS.
    """
    login = (login or "").lower()
    return login.endswith("[bot]") or (user_type or "").lower() == "bot" or login in extra_bots


def count_silence(events, ours, extra_bots=()):
    """Count our comments and reviews after the last human who is not us.

    Input: events as dicts `{"login", "type", "ts"}` in any order; `ours` = lower-case logins.
    Output: `(count, last_human)` where last_human is `"login @ timestamp"` or None.
    Rules: events are replayed in time order; a bot changes nothing; one of ours adds 1; any other
    human sets the counter back to 0. Pure function, no network.
    """
    count, last_human = 0, None
    for event in sorted(events, key=lambda e: e.get("ts") or ""):
        login = (event.get("login") or "").lower()
        if not login or is_bot(login, event.get("type"), extra_bots):
            continue
        if login in ours:
            count += 1
        else:
            count, last_human = 0, "%s @ %s" % (event.get("login"), event.get("ts"))
    return count, last_human


def _event(item, time_key):
    """Reduce one REST comment/review object to `{"login", "type", "ts"}`; None if it has no time."""
    user = item.get("user") or {}
    stamp = item.get(time_key)
    if not stamp:  # a pending (unsubmitted) review has no submitted_at and is invisible to others
        return None
    return {"login": user.get("login") or "", "type": user.get("type") or "", "ts": stamp}


def assess(repo, number, ours, api=gh_api, threshold=DEFAULT_THRESHOLD, extra_bots=()):
    """Read one thread from GitHub and decide whether one more comment from us is acceptable.

    Inputs: `repo` = "owner/name", `number` = PR or issue number, `ours` = lower-case logins,
    `api` = the injectable network function. Output dict:
        verdict     "pass" or "block"
        reason      "own-repo", "not-our-thread", "under-threshold" or "silence"
        count       our comments/reviews since the last other human (None when not counted)
        last_human  "login @ time" of that human, or None
        author      login that opened the thread (None for own-repo)
    Calls: 0 for our own repository; 1 when the thread was opened by someone else; otherwise the
    issue, its comments (all pages) and, for a pull request, its reviews (all pages).
    Raises GhError when GitHub cannot be read. Does NOT look at inline review-comment replies
    separately: each of them already appears as a review.
    """
    result = {"target": "%s#%s" % (repo, number), "verdict": "pass", "reason": "own-repo",
              "count": None, "last_human": None, "author": None, "threshold": threshold}
    if repo.split("/")[0].lower() in ours:
        return result
    issue = api("repos/%s/issues/%s" % (repo, number))
    if not isinstance(issue, dict):
        raise GhError("unexpected answer for %s#%s" % (repo, number))
    author = ((issue.get("user") or {}).get("login") or "")
    result["author"] = author
    if author.lower() not in ours:  # we are a reviewer or a passer-by here: the rule is about OUR thread
        result["reason"] = "not-our-thread"
        return result
    events = [_event(c, "created_at")
              for c in api("repos/%s/issues/%s/comments?per_page=100" % (repo, number), paginate=True)]
    if issue.get("pull_request") is not None:
        events += [_event(r, "submitted_at")
                   for r in api("repos/%s/pulls/%s/reviews?per_page=100" % (repo, number), paginate=True)]
    count, last_human = count_silence([e for e in events if e], ours, extra_bots)
    result.update(count=count, last_human=last_human)
    if count >= threshold:
        result.update(verdict="block", reason="silence")
    else:
        result["reason"] = "under-threshold"
    return result


def block_message(result):
    """Text shown to the agent when a comment is refused: the count, the two allowed moves, the override."""
    repo, number = result["target"].split("#")
    return (
        "BLOCKED by %s: %s already has %d of our comments/reviews after the last reply from another "
        "human (last human: %s). Maintainers close pull requests because of queue noise, not because "
        "of code.\n"
        "Two moves are left: (a) stay silent and let the thread wait; (b) close it yourself with one "
        "line of thanks: gh pr close %s -R %s -c \"<thanks>\".\n"
        "Legitimate exception (for example a stale bot that announced a deletion date): put "
        "SILENCE_OK=1 in front of the command and tell the user why.\n"
        % (NAME, result["target"], result["count"], result["last_human"] or "nobody yet", number, repo))


def judge(cmd, api=gh_api, env=None):
    """Decide about one shell command. Returns `(exit_code, message)`; 0 = run it, 2 = refuse it.

    Order of judgement:
      1. `SILENCE_OK=1` in front of a comment command: that command passes, with a `bypass` row in the log;
      2. no writing comment command found: pass (a raw GraphQL `addComment` passes with a warning);
      3. for every target: own repository passes without reading the thread; a thread opened by
         someone else passes; THRESHOLD or more unanswered comments of ours blocks;
      4. GitHub unreadable or our login unknown: pass with a warning (a comment can be deleted,
         a false refusal costs more, and the real `gh` call would fail anyway).
    `api` and `env` are injectable so the function can be tested without network or real settings.
    """
    env = os.environ if env is None else env
    cmd = cmd or ""
    scanned = _scan(cmd)
    targets = [(repo, number) for repo, number, unlocked in scanned if not unlocked]
    if len(targets) < len(scanned):
        log_event("bypass", {"cmd": cmd[:200]}, env)
        if not targets:
            return 0, "%s: SILENCE_OK=1 override accepted and written to the log." % NAME
    if not targets:
        if GQL_ADD_RE.search(cmd) and re.search(r"\bgh\b.*\bgraphql\b", cmd, re.S):
            log_event("unresolved-graphql", {"cmd": cmd[:200]}, env)
            return 0, ("WARNING %s: raw GraphQL addComment, the target thread cannot be resolved, "
                       "so the silence counter was not applied." % NAME)
        return 0, ""
    # Fail open on every GitHub read error: a gate that cannot judge warns and lets the command pass.
    try:
        ours = resolve_ours(env, api)
    except GhError as exc:
        log_event("fetch-failed", {"error": str(exc)[:300]}, env)
        return 0, "WARNING %s: could not learn our login (%s); letting the command pass." % (NAME, exc)
    threshold, extra_bots = threshold_from(env), _csv_set(env.get("PR_SILENCE_BOTS"))
    for repo, number in targets:
        try:
            result = assess(repo, number, ours, api, threshold, extra_bots)
        except GhError as exc:
            log_event("fetch-failed", {"target": "%s#%s" % (repo, number), "error": str(exc)[:300]}, env)
            return 0, ("WARNING %s: could not read %s#%s (%s); letting the command pass without a "
                       "verdict." % (NAME, repo, number, exc))
        if result["verdict"] == "block":
            log_event("blocked", {"target": result["target"], "count": result["count"]}, env)
            return 2, block_message(result)
        log_event(result["reason"], {"target": result["target"], "count": result["count"]}, env)
    return 0, ""


def run_hook(stdin=None, api=gh_api, env=None):
    """Hook mode: read a Claude Code PreToolUse JSON object, print the message to stderr, return the code.

    Only `Bash` and `PowerShell` tool calls (or input without `tool_name`) are judged. Input that is
    not JSON is ignored with exit 0: a broken hook payload must not block the user's work.
    """
    try:
        data = json.load(stdin or sys.stdin)
    except Exception:
        return 0
    if not isinstance(data, dict) or data.get("tool_name") not in (None, "Bash", "PowerShell"):
        return 0
    tool_input = data.get("tool_input")
    cmd = (tool_input.get("command") if isinstance(tool_input, dict) else "") or ""
    code, message = judge(cmd if isinstance(cmd, str) else "", api, env)
    if message:
        print(message, file=sys.stderr)
    return code


def run_check(spec, as_json=False, api=gh_api, env=None):
    """CLI `check owner/repo#N`: print count and verdict. Returns 0 pass, 1 block, 4 unreadable, 64 bad input."""
    env = os.environ if env is None else env
    match = re.match(r"^([\w.-]+/[\w.-]+)#(\d+)$", spec or "") or None
    url = URL_RE.search(spec or "")
    if match:
        repo, number = match.group(1), int(match.group(2))
    elif url:
        repo, number = "%s/%s" % (url.group(1), url.group(2)), int(url.group(3))
    else:
        print("usage: pr_silence_gate.py check owner/repo#N [--json]", file=sys.stderr)
        return 64
    try:
        result = assess(repo, number, resolve_ours(env, api), api, threshold_from(env),
                        _csv_set(env.get("PR_SILENCE_BOTS")))
    except GhError as exc:
        print("%s: could not read %s#%s: %s" % (NAME, repo, number, exc), file=sys.stderr)
        return 4
    # count is None for our own repository or a thread opened by someone else: nothing was counted.
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
    elif result["count"] is None:
        print("%s: not counted (%s). Verdict: PASS" % (result["target"], result["reason"]))
    else:
        print("%s: %d of our comments/reviews since the last reply from another human (last human: %s). "
              "Verdict: %s (threshold %d)" % (result["target"], result["count"],
                                              result["last_human"] or "nobody yet",
                                              result["verdict"].upper(), result["threshold"]))
    return 1 if result["verdict"] == "block" else 0


def main(argv=None):
    """Entry point: no arguments or `hook` = hook mode; `judge "<cmd>"`; `check owner/repo#N [--json]`."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] == "hook":
        return run_hook()
    if args[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    if args[0] == "check" and len(args) >= 2:
        rest = [a for a in args[1:] if a != "--json"]
        return run_check(rest[0] if rest else "", "--json" in args[1:])
    if args[0] == "judge" and len(args) >= 2:
        code, message = judge(" ".join(args[1:]))
        if message:
            print(message, file=sys.stderr)
        return code
    print("usage: pr_silence_gate.py [hook] | judge \"<shell command>\" | check owner/repo#N [--json]",
          file=sys.stderr)
    return 64


if __name__ == "__main__":
    sys.exit(main())
