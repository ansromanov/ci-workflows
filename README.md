# ci-workflows

Shared GitHub Actions pieces for the repositories of one maintainer, defined once and versioned
with a moving `v1` tag. Nothing here is specific to a project.

| Piece | Kind | Purpose |
|---|---|---|
| `.github/workflows/dependabot-automerge.yml` | reusable workflow | Turn on auto-merge for Dependabot pull requests and re-arm it on events; arm reviewed pull requests. |
| `check-needs` | composite action | The aggregate `CI passed` gate: every needed job must have succeeded (fail closed). |
| `ci-tree` | composite action | Records that a tree passed CI in a pull request and lets the push to the default branch skip those jobs. |
| `source-provenance` | composite action | Fails a pull request whose title, body or commits say the change is ported from, or based on the source of, a listed copyleft-licensed project. |
| `code-review` | composite action | The `code-review` gate: green only when a review marker comment names the current head SHA. |
| `arm-reviewed` | composite action | List open pull requests whose review marker names the current head (used by the Dependabot workflow). |

`check-needs` and `code-review` are composite actions, not reusable workflows, on purpose: a job
that calls a reusable workflow is reported as `<caller job> / <called job>`, while a job that only
runs an action keeps its own name. The required checks `CI passed` and `code-review` therefore
keep their names in the branch rules.

## `CI passed`

```yaml
  ok:
    name: CI passed
    if: always()
    needs: [build, test, tests-changed]
    runs-on: ubuntu-latest
    steps:
      - uses: ansromanov/ci-workflows/check-needs@v1
        with:
          needs: ${{ toJSON(needs) }}
          allow-skipped: tests-changed          # may be skipped on a push
          allow-skipped-pr: docker              # may be skipped on a pull request (path filter)
```

Anything but `success` fails: a failure, a cancellation, an empty result, and a skip that is not
listed for the event. `allow-skipped` applies to every event except a pull request,
`allow-skipped-pr` to pull requests only.

## `ci-tree`

The last job of a pull request run writes the commit status `ci/tree` on the head commit:
`tree=<tree of the tested merge commit> checks=<jobs that succeeded>`. After the squash merge the push
to the default branch reads it and may skip those jobs, but only when the pushed tree is exactly the
tested one, the status author is allowed and the run the status links to is a successful
`pull_request` run of the same workflow file on that head (so one workflow must handle both events).

`.github/ci-proof.json`, read from the base branch (no file, or an invalid one, means a full run):

```json
{
  "checks": ["test-linux", "test-windows"],
  "authors": ["github-actions[bot]"],
  "wait_seconds": 15,
  "protected": ["tools/signoff*"]
}
```

`checks` are job ids (use short ones: the status description holds about 87 characters of them).
`wait_seconds` (default 15) is how long the reader waits for the pull request to be listed, a late
status or an unfinished run.

Always a full run: no status, another tree, author or run, a failed API call, a pull request from a fork,
anything but a one-commit push to the default branch, 300 or more changed files, or a change under
`.github/` or `.gitea/`, to an `action.yml`, a toolchain file, a lock file, the config itself or a
`protected` pattern (keep a signoff list under `.github/` or name it there). These changes run again
for the cache: pull request caches are not visible to the default branch.

`only_when` records a job only when its outputs have these values, for a job that tests less in some
pull requests: `"only_when": {"test-linux": {"ui": "run"}}` (the job must declare the output).

### Local signoff

`read` on a `pull_request` run skips the checks listed under `signoff` that have a successful commit
status `signoff/<check>` (the context of [gh-signoff](https://github.com/basecamp/gh-signoff)) on the
head commit, written by an allowed author:

```json
"signoff": {"authors": ["some-login"], "checks": {"test-linux": ["make test"]}}
```

The commands are for the tool that runs them locally; the reader uses only the job ids. It is a full
run when the pull request is behind its base (the tree CI checked out differs from the signed one),
comes from a fork, changes a protected file, or on any API error. A signoff is never read on the
default branch and a job it skipped is not recorded in `ci/tree`, so the push runs it again. To use it,
run the `read` step on pull requests too (the job needs `pull-requests: read` and `statuses: read`).

Someone with write access can still deliberately link a genuine run to a false tree; that person can
already merge a change to the CI itself.

```yaml
jobs:
  changes:                       # runs first, on Linux
    runs-on: ubuntu-latest
    permissions: {actions: read, contents: read, pull-requests: read, statuses: read}
    outputs:
      skip: ${{ steps.proof.outputs.skip }}
      skip-list: ${{ steps.proof.outputs.skip-list }}
    steps:
      - id: proof
        uses: ansromanov/ci-workflows/ci-tree@v1
        with:
          mode: read

  test-windows:
    needs: changes
    if: "!contains(fromJSON(needs.changes.outputs.skip), 'test-windows')"
    # ...

  ok:
    name: CI passed
    if: always()
    needs: [changes, test-linux, test-windows]
    runs-on: ubuntu-latest
    permissions: {contents: read, statuses: write}
    steps:
      - uses: ansromanov/ci-workflows/check-needs@v1
        with:
          needs: ${{ toJSON(needs) }}
          allow-skipped: ${{ needs.changes.outputs.skip-list }}
      - uses: ansromanov/ci-workflows/ci-tree@v1
        with:
          mode: write
          needs: ${{ toJSON(needs) }}
```

The required check stays `CI passed`; branch rules do not change. Three things the caller must keep:

- Grant `statuses: write` to the `ok` job only, never to a job that runs code from the pull request.
- Skip whole jobs, not steps: a job that succeeds with its tests skipped is recorded as passed.
- Test the default checkout (the merge commit): the recorded tree is that commit's tree.

A job that needs a skippable job needs its own `if:` too, or GitHub skips it unlisted and `CI passed` fails.

### On Gitea

Use `uses: https://github.com/ansromanov/ci-workflows/ci-tree@<sha>`; the script detects Gitea Actions.

- `authors` is `["gitea-actions[bot]"]`: Gitea shows no creator for a status written by the workflow token
  (a deleted account shows none either).
- A pull request run tests the head, so only a pull request that was up to date with the default branch
  gives a proof that matches. Merge commits and squashes are both accepted.
- There is no `statuses` permission: writing needs `contents: write`. Give it to a job of its own that
  needs `CI passed`, checks nothing out and runs only this action; give the other jobs `contents: read`,
  `actions: read`, `pull-requests: read`.

## `code-review`

The author reviews the pull request (`/code-review`), fixes the findings, and comments

```
<!-- code-review: done --> head <full 40-character head SHA>: findings fixed
```

The gate is green when such a comment, which must open with the marker, written by a trusted author
(`author_association` in `trusted-associations`, default `OWNER,MEMBER,COLLABORATOR`), names the
pull request's current head SHA. A new push moves the head and resets the gate, with one exception:
a marker for an older commit M still counts when M is an ancestor of the head and the pull
request's own diff (merge-base with the base branch to the commit, compared by `git patch-id
--stable`) is unchanged. Merging the base branch into the pull request, by "Update branch" or by a
bot, therefore keeps the gate green; a merge that changes the pull request's content (a conflict
resolved differently, an edit inside the merge) resets it. The gate fetches the history it needs
itself (commits and trees of the base branch and the two commits), so the caller's checkout depth
does not matter. Dependabot pull
requests and release pull requests (`chore(release)` title or `release/next` branch) pass
automatically.

```yaml
# .github/workflows/code-review.yml
name: code-review
on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]
  issue_comment:
    types: [created]
permissions:
  contents: read
  pull-requests: read
  actions: write      # to re-run the pull request's run when the marker comment arrives
jobs:
  code-review:
    # A comment starts the job only when it is a review marker on a pull request.
    if: >-
      github.event_name == 'pull_request' ||
      (github.event.issue.pull_request && contains(github.event.comment.body, 'code-review: done'))
    runs-on: ubuntu-latest
    steps:
      - uses: ansromanov/ci-workflows/code-review@v1
```

Optional pin-only rule for bot pull requests that only move a dependency pin and cannot carry a marker.
Pass both inputs under `with:`; empty (default) keeps the rule off:

```yaml
      - uses: ansromanov/ci-workflows/code-review@v1
        with:
          pin-file-pattern: '^CMakeLists\.txt$'
          pin-line-pattern: '^\s*GIT_TAG\s+[a-z]+-v[0-9]+\.[0-9]+\.[0-9]+\s*$'
```

The pull request then passes without a marker when a trusted author (`trusted-associations`) opened it, it only modifies files matching `pin-file-pattern`
and every added or removed line matches `pin-line-pattern` (as many added as removed). One other changed line, an added, removed
or renamed file, a missing patch (large or binary diff) or an invalid pattern leaves the marker rule
in force.

On `pull_request` the job fails until the marker exists. A comment cannot change the check of the
pull request's commit, so on `issue_comment` the job re-runs the latest `pull_request` run for the
head, which then sees the comment. Require the check `code-review` in the branch rules next to
`CI passed`.

## `source-provenance`

```yaml
jobs:
  source-provenance:
    runs-on: ubuntu-latest
    permissions:
      pull-requests: read
    steps:
      - uses: ansromanov/ci-workflows/source-provenance@v1
```

Run it on `pull_request` events (no checkout needed). `names` replaces the built-in list, `extra-names` adds to it.

## Dependabot auto-merge

The caller owns the triggers; the workflow holds the logic.

```yaml
# .github/workflows/dependabot-automerge.yml
name: Dependabot auto-merge
on:
  pull_request:
    branches: [main]
  push:
    branches: [main]
  workflow_run:
    workflows: [CI]
    types: [completed]
  issue_comment:
    types: [created, edited]
  schedule:
    - cron: "17 */6 * * *"
  workflow_dispatch:
permissions:
  contents: write
  pull-requests: write
jobs:
  dependabot:
    uses: ansromanov/ci-workflows/.github/workflows/dependabot-automerge.yml@v1
    secrets:
      RELEASE_TOKEN: ${{ secrets.RELEASE_TOKEN }}
```

## Development

`python3 -m unittest discover -s tests`. Changes go through a pull request; `v1` is moved by the
maintainer after a merge.

## License

Licensed under either of Apache License 2.0 ([LICENSE-APACHE](LICENSE-APACHE)) or MIT
([LICENSE-MIT](LICENSE-MIT)) at your option.
