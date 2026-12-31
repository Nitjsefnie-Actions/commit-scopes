#!/usr/bin/env python3
"""Refuse a commit subject whose scope names a workflow but whose type is not ci."""

import io
import os
import re
import subprocess
import sys
import time
from pathlib import Path

# Named by the calling step.
BASE_BRANCH = os.environ.get("COMMIT_SCOPES_DEFAULT_BRANCH") or "main"

# The job's token, for the job's own server only and never in an argument. The
# empty helper clears the runner's own, which would store the token.
HELPER = f"credential.{os.environ.get('GITHUB_SERVER_URL') or 'https://github.com'}.helper="
SIGN_IN = ("-c", HELPER, "-c", HELPER + (
    '!f() { test "$1" = get && echo username=x-access-token'
    ' && echo "password=$COMMIT_SCOPES_TOKEN"; }; f'))

WORKFLOW_DIR = ".github/workflows"

# A push event's `before`: lowercase hex, SHA-1 or SHA-256.
COMMIT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

# Seconds before each further fetch, and the seconds after which none starts.
PAUSES = (2, 4, 8)
RETRY_WINDOW = 120.0

# Every phrase holds a space, which no repository name or URL does.
STATUS = re.compile(r"returned error: (\d{3})\b")
NETWORK = re.compile(
    r"could not resolve host|name resolution|network is unreachable"
    r"|connection (?:refused|reset|timed out)|failed to connect|could(?: not|n't) connect"
    r"|operation timed out|empty reply from server|early eof|unexpected eof"
    r"|hung up unexpectedly|not closed cleanly|non-properly terminated"
    r"|handshake(?:\(\))? failed", re.IGNORECASE)


class GateError(Exception):
    """The run could not establish its answer."""


def switch(name):
    # Any value but `true` or `false` refuses rather than defaulting.
    value = os.environ.get(name, "false")
    if value not in ("true", "false"):
        raise GateError(f"{name} is {value!r}, and it takes only 'true' or 'false'")
    return value == "true"


def git_bytes(root, *arguments, what):
    # A non-zero status refuses, naming `what`: an error read as a clean tree
    # would be a false green.
    command = ("git", "-C", str(root)) + arguments
    done = subprocess.run(command, capture_output=True)
    if done.returncode != 0:
        detail = done.stderr.decode(errors="replace").strip() or "no output"
        raise GateError(
            f"cannot {what}: `{' '.join(command)}` exited {done.returncode}: {detail}")
    return done.stdout


def git(root, *arguments, what):
    # git writes UTF-8, not the locale's codec.
    try:
        return git_bytes(root, *arguments, what=what).decode()
    except UnicodeDecodeError as failure:
        raise GateError(f"cannot {what}: it is not UTF-8: {failure}") from failure


# Reads only a plain block mapping entry at column 0; every other shape
# refuses rather than guesses, because a wrongly guessed name can silently
# miss a scope the rule should catch.

MAPPING = re.compile(r"^(?P<key>[A-Za-z_][A-Za-z0-9_.-]*):(?:[ \t]+(?P<value>.*))?$")

# First characters of a non-plain scalar (quoted, anchored, aliased, tagged,
# block or flow); `name: "tests"` would otherwise enter the set with its quotes.
NOT_PLAIN = re.compile(r"""["'|>&*![\]{}]""")

# A space before `#` starts a comment in a plain scalar; refused rather than
# stripped, since a comment and a name containing a space-hash cannot be told
# apart at this granularity.
TRAILING_COMMENT = re.compile(r"\s#")


def indent_of(line):
    return len(line) - len(line.lstrip(" "))


def skippable(line):
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def tracked_files(root):
    # Split as bytes on NUL: a newline-split listing C-quotes non-ASCII and
    # control bytes, and text mode turns a CR in a name into LF. Blobs are read
    # by the object id HEAD's tree lists, never the working tree, which at
    # review time is not what any gate agreed to judge.
    files = {}
    for entry in git_bytes(root, "ls-tree", "-r", "-z", "--full-tree", "HEAD",
                           what="list the tracked tree").split(b"\0"):
        if entry:
            meta, _, path = entry.partition(b"\t")
            files[path.decode("utf-8", "surrogateescape")] = meta.split(b" ")[2].decode()
    return files


def workflow_files(files):
    return sorted(f for f in files
                  if f.startswith(WORKFLOW_DIR + "/")
                  and (f.endswith(".yml") or f.endswith(".yaml")))


def refuse_name(workflow, reason):
    raise GateError(
        f"{workflow}: {reason} The workflow-name set would be incomplete, and "
        f"an incomplete set is a green over a gate that was never checked: "
        f"spell the name as a plain top-level `name:` line, or teach this "
        f"check the shape.")


def top_level_keys(lines, key):
    # One `MAPPING.match` per line, narrowed once: matching twice reads to
    # the type checker as two unrelated optionals.
    found = []
    for index, line in enumerate(lines):
        if skippable(line) or indent_of(line) != 0:
            continue
        match = MAPPING.match(line)
        if match is not None and match["key"] == key:
            found.append((index, match))
    return found


def workflow_name(workflow, text):
    # Only column 0: an indented job or step `name:` is not a workflow name
    # and CONTRIBUTING never put it under the ci-type rule.
    lines = text.splitlines()
    matches = top_level_keys(lines, "name")
    tops = [index for index, match in matches]
    if len(tops) == 0:
        refuse_name(
            workflow,
            "has no top-level `name:` this reader can read, so the workflow "
            "it defines is unnamed")
    if len(tops) != 1:
        raise GateError(
            f"{workflow} has {len(tops)} top-level `name:` mappings this "
            f"reader can read, and which one names the workflow cannot be "
            f"established")
    at, matched = matches[0]
    value = (matched["value"] or "").strip()
    if not value:
        refuse_name(workflow, f"the top-level `name:` at line {at + 1} carries no value")
    if value.startswith("#"):
        refuse_name(
            workflow,
            f"the top-level `name:` at line {at + 1} carries only a comment, so "
            f"its value is null")
    if NOT_PLAIN.match(value[0]):
        refuse_name(
            workflow,
            f"the top-level `name:` at line {at + 1} is {value!r}, which is "
            f"not a plain scalar")
    if TRAILING_COMMENT.search(value):
        refuse_name(
            workflow,
            f"the top-level `name:` at line {at + 1} carries a trailing "
            f"comment, and where the name ends cannot be read at this line's "
            f"granularity")
    for line in lines[at + 1:]:
        if skippable(line):
            continue
        if indent_of(line) > 0:
            refuse_name(
                workflow,
                f"the top-level `name:` at line {at + 1} continues onto an "
                f"indented line")
        break
    return value


def workflow_name_set(root, stems=False):
    files = tracked_files(root)
    if not files:
        raise GateError("HEAD tracks no files, so there are no workflows to read")
    names = set()
    for workflow in workflow_files(files):
        names.add(workflow_name(
            workflow,
            git(root, "cat-file", "blob", files[workflow], what=f"read {workflow}")))
        if stems:
            names.add(workflow.rsplit("/", 1)[-1].rsplit(".", 1)[0])
    if not names:
        raise GateError(
            f"no workflow under {WORKFLOW_DIR}/ carries a readable `name:`, "
            f"so the workflow-name set is empty and no subject can be judged")
    return names


def transient(detail):
    # The status decides when there is one: git adds "hung up" to a 403 too.
    status = STATUS.search(detail)
    if status:
        return status[1] == "429" or status[1].startswith("5")
    return NETWORK.search(detail) is not None


def fetch_base(root):
    start = time.monotonic()
    for pause in PAUSES:
        try:
            return fetch_once(root)
        except GateError as failure:
            late = time.monotonic() - start + pause > RETRY_WINDOW
            if late or not transient(str(failure)):
                raise
            print(f"commit scopes: {failure}; retrying in {pause}s", file=sys.stderr)
            time.sleep(pause)
    return fetch_once(root)


def fetch_once(root):
    # actions/checkout fetches one commit of one ref, so a main that moved
    # since is missing. --unshallow because the grafted boundary hides the
    # head's ancestry, and a range against a base git cannot see into reports
    # commits the head already carries.
    arguments = ["fetch", "--no-tags", "--quiet"]
    if git(root, "rev-parse", "--is-shallow-repository",
           what="ask whether the checkout is shallow").strip() == "true":
        arguments.append("--unshallow")
    arguments += ["origin", f"+refs/heads/{BASE_BRANCH}:refs/remotes/origin/{BASE_BRANCH}"]
    what = f"fetch origin/{BASE_BRANCH}"
    token = os.environ.get("COMMIT_SCOPES_TOKEN")
    if token:  # a prompt would hang the job
        os.environ.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    try:
        git(root, *arguments, what=what)
    except GateError as failure:
        # A credential git already holds goes first.
        if not token or "could not read Username" not in str(failure):
            raise
        git(root, *SIGN_IN, *arguments, what=what)


# The scope has no edge whitespace, as pr_commits.py reads it. The type is
# not validated here: any non-ci type on a workflow-name scope is flagged.
SUBJECT_AFTER_TYPE = (r"!?\((?P<scope>[^()\s](?:[^()]*[^()\s])?)\)!?:"
                      r"\s?(?P<summary>\S.*)?$")
SUBJECT = re.compile(r"^(?P<type>[a-z]+)" + SUBJECT_AFTER_TYPE)
ANY_CASE_SUBJECT = re.compile(r"^(?P<type>[A-Za-z]+)" + SUBJECT_AFTER_TYPE)


def pushed_base(root, before):
    ancestry = subprocess.run(
        ("git", "-C", str(root), "merge-base", "--is-ancestor", before, "HEAD"),
        capture_output=True)
    if ancestry.returncode == 1:
        raise GateError(
            f"COMMIT_SCOPES_PUSH_BEFORE {before} is not an ancestor of HEAD (a "
            f"force push?), so which commits the push adds cannot be established")
    if ancestry.returncode != 0:
        detail = ancestry.stderr.decode(errors="replace").strip() or "no output"
        raise GateError(
            f"cannot establish whether {before} is an ancestor of HEAD: git exited "
            f"{ancestry.returncode}: {detail}")
    return before


def outgoing_commits(root, base):
    listing = git(root, "log", "--format=%H%x09%s", f"{base}..HEAD",
                  what="list the outgoing commits")
    commits = []
    for line in listing.split("\n"):
        if not line.strip():
            continue
        sha, _, subject = line.partition("\t")
        commits.append((sha.strip(), subject.strip()))
    return commits


def check(root):
    stems, folded = switch("COMMIT_SCOPES_WORKFLOW_STEMS"), switch("COMMIT_SCOPES_CASE_INSENSITIVE")
    fold, subject_shape = (str.casefold, ANY_CASE_SUBJECT) if folded else (str, SUBJECT)
    before = os.environ.get("COMMIT_SCOPES_PUSH_BEFORE", "")
    if before and not before.strip("0"):
        raise GateError(
            "COMMIT_SCOPES_PUSH_BEFORE is all zeros (a new branch or a first "
            "push), so which commits the push adds cannot be established")
    if before and not COMMIT_ID.fullmatch(before):
        raise GateError(f"COMMIT_SCOPES_PUSH_BEFORE {before!r} is not a 40- or 64-hex commit id")
    # Resolved for its refusal, not its value.
    git(root, "rev-parse", "--verify", "HEAD^{commit}",
        what="resolve the checked-out head")
    # Fetched for either range: --unshallow brings a push's `before` in.
    fetch_base(root)
    base = pushed_base(root, before) if before else git(
        root, "rev-parse", "--verify", f"refs/remotes/origin/{BASE_BRANCH}^{{commit}}",
        what=f"resolve origin/{BASE_BRANCH}").strip()
    # Only the outgoing range: re-judging merged history would red every
    # fetch of main over commits nobody can amend.
    judged = f"{before or 'origin/' + BASE_BRANCH}..HEAD"
    names = {fold(name) for name in workflow_name_set(root, stems)}
    commits = outgoing_commits(root, base)

    examined = 0
    unexamined = []
    violations = []
    for sha, subject in commits:
        match = subject_shape.match(subject)
        if match is None:
            # Not a failure, since inventing a scope would gate a parse the
            # contributor never wrote; listed so a green is not silent about it.
            unexamined.append((sha, subject))
            continue
        examined += 1
        scope, commit_type = match["scope"], match["type"]
        # No exempt scope, unlike claim's check: no script here shares a
        # workflow's name.
        if fold(scope) in names and fold(commit_type) != "ci":
            violations.append((sha, subject, scope, commit_type))

    if violations:
        plural = "s" if len(violations) != 1 else ""
        verb = "pair" if len(violations) != 1 else "pairs"
        print(f"{len(violations)} commit{plural} in {judged} {verb} a "
              f"workflow-name scope with a type other than `ci`:")
        for sha, subject, scope, commit_type in violations:
            print(f"  {sha} {subject}")
            print(f"    scope `{scope}` is the name of a workflow under "
                  f"{WORKFLOW_DIR}/; type `{commit_type}` is not `ci`.")
        print("A workflow's `name:` is a scope only with the `ci` type: use "
              "the `ci` type on that scope, or take a scope that names what "
              "the commit is actually about.")
        return 1

    plural = "s" if examined != 1 else ""
    print(f"Examined {examined} commit subject{plural} in {judged}; "
          f"{len(unexamined)} not examined.")
    # The green line states its own reach, so it claims no more than was checked.
    print("  Only the OUTGOING range is examined: history below it is never")
    print("  re-judged, and a subject that does not parse (a merge commit, a")
    print("  non-conforming subject) is listed below and is never a failure:")
    for sha, subject in unexamined:
        print(f"    {sha} {subject}")
    print("No commit pairs a workflow-name scope with a type other than `ci`.")
    return 0


def main(argv):
    root = Path(__file__).resolve().parent.parent
    rest = list(argv[1:])
    while rest:
        argument = rest.pop(0)
        if argument == "--root":
            if not rest:
                print("usage: commit_scopes.py [--root DIR]", file=sys.stderr)
                return 2
            root = Path(rest.pop(0))
        else:
            print("usage: commit_scopes.py [--root DIR]", file=sys.stderr)
            return 2
    try:
        return check(root)
    except GateError as refusal:
        print(f"commit scopes: {refusal}", file=sys.stderr)
        return 1
    except OSError as failure:
        # git absent from the runner image, or an argument list past what the
        # kernel will exec.
        print(f"commit scopes: cannot run git: {failure}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    # Escape what stdout's codec lacks.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="backslashreplace")
    sys.exit(main(sys.argv))
