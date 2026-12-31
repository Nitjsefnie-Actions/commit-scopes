# commit-scopes

Fail a commit whose scope names a workflow while its type is not `ci`.

A repository's CONTRIBUTING can allow a workflow's `name:` as a commit scope
only with the `ci` type: `ci(claim)` changes the workflow, while `fix(claim)`
would claim to fix some other file. This action reads that rule instead of
leaving it as prose.

## Usage

Run it in a job after the checkout, on the runner's `python3` (standard
library only). The action fetches the repository's default branch itself, and
retries that fetch up to three times, after 2, 4 and 8 seconds, when it fails on
a network fault, HTTP 429 or 5xx; no retry starts after two minutes, and any
other failure is final at once. In a private repository, where git holds no
credential after `persist-credentials: false`, the fetch signs in with the job's
own token, which needs `contents: read`.

```yaml
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - uses: Nitjsefnie-Actions/commit-scopes@f12b8c63097be7641c661106ddf18a002e020837 # v1.1.3
```

Put the step in a job that is already a required check: a new job is a new
required context only once the ruleset names it.

Every input defaults to the behaviour under [What it checks](#what-it-checks),
so a step without `with:` is unchanged:

| Input | Default | Effect |
|---|---|---|
| `workflow-stems` | `'false'` | `'true'` adds each workflow file's stem (its filename without `.yml` or `.yaml`) to the refused names beside its top-level `name:`, so `fix(pr-gate): x` is refused through `pr-gate.yml` named `pr gate`. |
| `push-before` | empty | A commit id: the range judged becomes `<push-before>..HEAD`, for a push event's `${{ github.event.before }}`. The run refuses when the value is all zeros (a new branch or a first push), is not a 40- or 64-character lowercase hex commit id, or is not an ancestor of `HEAD` (a force push). |
| `case-insensitive` | `'false'` | `'true'` parses a type of either case and compares type, scope and workflow names case-folded: `CI(Lint): x` is the `ci` type, and `Fix(Lint): x` is refused against a workflow named `lint`. |
| `root` | empty | The directory whose `HEAD` and workflows are judged, such as a merge-tree worktree in a `workflow_run` job whose workspace is the base checkout. Empty judges the job's workspace, `$GITHUB_WORKSPACE`, which is also the path a `container:` job can reach. |

`workflow-stems` and `case-insensitive` take only `'true'` or `'false'`; any
other value is a refusal, not a default.

## What it checks

- The workflow-name set is derived at `HEAD` from the tracked files under
  `.github/workflows`, whatever bytes their paths hold: the top-level `name:`
  of each one, its filename stem only with `workflow-stems`, and never a job's
  or step's `name:`.
- Only the outgoing range is examined, `origin/<default branch>..HEAD` or
  `<push-before>..HEAD`, and both verdict lines name it. Merged history is
  never re-judged.
- A commit whose subject is `type(scope): summary`, with a scope that equals a
  workflow name exactly (case-folded with `case-insensitive`), fails unless its
  type is `ci`. A `!` after the type or the scope is read.
- A subject that does not parse (a merge commit, a non-conforming subject, a
  type that is not lowercase without `case-insensitive`) is counted and
  listed, never failed.
- A workflow `name:` the reader cannot read (quoted, anchored, a block scalar,
  with a trailing comment, only a comment, continued onto the next line,
  missing, or in a file that is not UTF-8) is a refusal naming the file: an
  incomplete set would be a green over a gate that was never checked.

## Development and community

See [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md) and the
[Code of Conduct](CODE_OF_CONDUCT.md). Licensed under [MITNC-1.1](LICENSE) (MIT + No Capture). It gives the MIT permissions to everyone except the AI labs its section 2 excludes, and is source-available, not OSI open source. Versions published under MIT stay under [MIT](LICENSES/MIT.txt).
