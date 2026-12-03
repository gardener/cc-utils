# pin-actions-and-workflows

<!-- LLM-CONTEXT-START
This document describes a GitHub Actions composite action and reusable workflow for
pinning cross-references between co-located actions and workflows in a single
repository by commit digest. Key files:
  - action.yaml         — composite action definition (inputs, steps)
  - pin.py              — implementation script (Python, GitPython, ruamel.yaml)
  - ../../../.github/workflows/pin-actions-and-workflows.yaml — reusable workflow

Terminology:
  - "own" org/repo/branch — the repository containing the actions/workflows being
    pinned (as opposed to third-party actions from other repositories)
  - "commit digest" — a full git commit SHA used as an immutable reference

Design decisions:
  - Uses ruamel.yaml for round-trip YAML parsing (preserves formatting/comments)
  - Uses GitPython for all git operations (no subprocess wrappers)
  - Uses graphlib.TopologicalSorter for leaf-to-root processing order
  - Pinned-reference detection uses repo.commit(ref) + branch/tag exclusion:
    branch and tag names resolve to commits but are mutable, so only direct
    SHAs (full or abbreviated) are considered pinned; stale SHAs return False
  - own-org and own-repo default to values derived from the origin remote URL,
    so callers typically do not need to specify them explicitly
  - Pinning commits are authored server-side via createCommitOnBranch on a
    throwaway signing-branch; the action returns the chain tip (`pin-tip`), which
    the release pipeline tags as the immutable GitHub-release tag
  - pin.py has a CLI for local testing (--verbose)
LLM-CONTEXT-END -->

## Motivation

GitHub Actions and reusable workflows in a single repository typically reference
each other by branch name (e.g. `@master`). This is convenient but means there is
no way to pin to a specific, immutable version of a co-located action or workflow:
any commit that touches an action immediately affects all consumers, with no ability
to reference a known-good prior state.

Splitting each action into its own repository (the conventional solution) is
impractical at scale — it would produce a large number of repositories and
significantly increase maintenance overhead.

This action solves the problem by generating a snapshot of the repository as a chain
of GitHub-signed commits, where all cross-references between actions and workflows are
pinned by commit digest. The chain tip is a fully self-consistent, transitively-pinned
snapshot of the action/workflow tree. The release pipeline publishes that tip as the
immutable GitHub-release tag, so consumers can reference:

- `@<release-tag>` — the immutable release tag pointing at the pinned chain tip
- `@<commit-digest>` — a fully immutable reference; the entire transitive closure
  of actions and workflows is frozen at that digest

## How it works

The release pipeline runs `pin.py`, which:

1. Builds the dependency graph of all actions and workflows in the repository.
2. Processes files in topological order (leaves first), so that when a file is
   rewritten, all files it references have already been assigned a pinned digest.
3. For each file whose cross-references need rewriting, creates a minimal signed commit
   containing only that file's change, via createCommitOnBranch on a throwaway
   signing-branch.
4. Returns the resulting chain tip (`pin-tip`), which the release pipeline tags as the
   immutable GitHub-release tag.

## Usage

This action is driven by the release pipeline and typically is not invoked directly.
A downstream job consumes its `pin-tip` output to tag the transitively-pinned snapshot.

### As a caller workflow

```yaml
jobs:
  pin:
    uses: gardener/cc-utils/.github/workflows/pin-actions-and-workflows.yaml@master
    secrets: inherit
    permissions:
      contents: write
      id-token: write
```

`own-org` and `own-repo` default to the calling repository's organisation and name
and typically do not need to be specified.

### As a standalone action (in a custom workflow)

```yaml
- uses: gardener/cc-utils/.github/actions/pin-actions-and-workflows@master
  id: pin
  with:
    own-ref: master       # default
    token: ${{ github.token }}
    # own-org and own-repo derived from origin remote by default
# the transitively-pinned snapshot is exposed as ${{ steps.pin.outputs.pin-tip }}
```

### Local testing

```bash
pip install gitpython ruamel.yaml

.github/actions/pin-actions-and-workflows/pin.py \
  --verbose
  # --own-org and --own-repo derived from origin remote by default
```

## Inputs

| Input | Default | Description |
|---|---|---|
| `own-ref` | `master` | Ref (branch name or commit digest) to read from |
| `own-org` | *(from remote)* | GitHub organisation (e.g. `gardener`) |
| `own-repo` | *(from remote)* | GitHub repository name (e.g. `cc-utils`) |
| `git-user-name` | `github-actions[bot]` | Author name for pinning commits |
| `git-user-email` | `github-actions[bot]@...` | Author email for pinning commits |
| `token` | *(required)* | Token granting `contents: write`, used to author the signed commits |

## Output

| Output | Description |
|---|---|
| `pin-tip` | The transitively-pinned chain tip. Empty on a no-op run (nothing needed rewriting). The release pipeline tags this commit as the immutable GitHub-release tag. |

## Backwards compatibility

Existing consumers referencing `@master` are unaffected — `master` continues to
work as before. Migration to the immutable release tag or a specific commit digest
is purely opt-in.
