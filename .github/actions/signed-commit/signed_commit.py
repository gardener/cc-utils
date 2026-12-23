# SPDX-FileCopyrightText: Contributors to the Gardener project
#
# SPDX-License-Identifier: Apache-2.0

'''
helper used by the `signed-commit` composite-action.

Computes exact Git-tree changes from an immutable `--source-commit`, or from the staged worktree
(optionally restricted to `--paths`), against `--expected-head-oid`. Creates a GitHub-signed commit
onto `--branch` via `createCommitOnBranch` (or the REST Git Data API for gitlinks and file modes)
and checks its tree.

The GraphQL-logic is kept self-contained in this script (rather than importing `github.commit`)
on purpose: this file is always loaded from the pinned action-ref via `GITHUB_ACTION_PATH`,
whereas `github.commit` would have to be present in the installed `gardener-gha-libs` bundle -
which, on GHE-runners, is built from github.com master and would not contain a module that only
exists on a feature-branch. Only `github.github_api` (for the authenticated session, incl. host
handling) is taken from the installed package, which is always present.
'''

import argparse
import base64
import dataclasses
import os
import subprocess
import tempfile
import time
import urllib.parse

import github
import requests.exceptions


_GITLINK_MODE = '160000'
_MAX_ATTEMPTS = 5
_RETRYABLE_STATUSES = frozenset((429, 502, 503, 504))

_MUTATION = '''
mutation ($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) {
    commit {
      oid
      tree { oid }
      signature { isValid state wasSignedByGitHub }
    }
  }
}
'''

_BRANCH_HEAD_QUERY = '''
query ($owner: String!, $name: String!, $qualifiedName: String!) {
  repository(owner: $owner, name: $name) {
    ref(qualifiedName: $qualifiedName) {
      target {
        ... on Commit {
          oid
          tree { oid }
          parents(first: 2) { nodes { oid } }
          signature { isValid state wasSignedByGitHub }
        }
      }
    }
  }
}
'''


def _is_stale_data(errors) -> bool:
    return any(isinstance(e, dict) and e.get('type') == 'STALE_DATA' for e in errors or ())


def _recover_applied_commit(
    *,
    session,
    endpoint: str,
    repository: str,
    branch: str,
    expected_head_oid: str,
    expected_tree_oid: str | None,
) -> dict | None:
    '''
    after an ambiguous failure (gateway-timeout / connection-error), GitHub may still have applied
    the mutation. Returns the branch-head commit if it is the commit we attempted to create (sole
    parent is `expected_head_oid`, tree matches `expected_tree_oid` if given, GitHub-signed), else
    None. A failing reconcile-query also yields None, so callers degrade to their normal error.
    '''
    owner, name = repository.split('/', 1)
    try:
        response = session.post(
            endpoint,
            json={
                'query': _BRANCH_HEAD_QUERY,
                'variables': {
                    'owner': owner,
                    'name': name,
                    'qualifiedName': f'refs/heads/{branch}',
                },
            },
            timeout=(10, 60),
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.exceptions.RequestException, ValueError) as e:
        print(f'reconciling branch-head of {repository}:{branch} failed ({type(e).__name__})')
        return None
    if payload.get('errors'):
        return None
    ref = ((payload.get('data') or {}).get('repository') or {}).get('ref') or {}
    head = ref.get('target') or {}
    parents = [p['oid'] for p in (head.get('parents') or {}).get('nodes') or ()]
    if parents != [expected_head_oid]:
        return None
    if expected_tree_oid is not None and (head.get('tree') or {}).get('oid') != expected_tree_oid:
        return None
    if (head.get('signature') or {}).get('wasSignedByGitHub') is not True:
        return None
    return head


@dataclasses.dataclass
class FileChange:
    path: str
    content: bytes | None = None
    delete: bool = False
    # Git mode (old mode for deletions). None means regular file.
    mode: str | None = None
    # submodule target commit, set instead of `content`
    gitlink_oid: str | None = None
    # createCommitOnBranch cannot express this change (it cannot set file modes)
    needs_rest: bool = False

    @property
    def is_gitlink(self) -> bool:
        return self.mode == _GITLINK_MODE


@dataclasses.dataclass
class _TreeChange:
    path: str
    old_mode: str
    new_mode: str
    new_oid: str
    needs_rest: bool = False


def _run_git_bytes(*args: str, input: bytes | None=None, env=None) -> bytes:
    return subprocess.run(
        ('git', *args),
        check=True,
        capture_output=True,
        input=input,
        env=env,
    ).stdout


def _run_git(*args: str) -> str:
    return _run_git_bytes(*args).decode('utf-8')


def _commit_oid(revision: str) -> str:
    return _run_git('rev-parse', '--verify', '--end-of-options', f'{revision}^{{commit}}').strip()


def _stage(paths: list[str] | None) -> None:
    '''
    stages all worktree-changes (incl. untracked files and deletions) via `git add -A`.

    If `paths` is given, each pathspec is staged individually and ones that match nothing
    (e.g. an optional directory that does not exist) are tolerated.
    '''
    if not paths:
        _run_git('add', '-A')
        return
    for path in paths:
        try:
            _run_git('add', '-A', '--', path)
        except subprocess.CalledProcessError:
            pass  # pathspec matched nothing - skip it


def _tree_changes(
    parent_sha: str,
    tree_oid: str,
    paths: list[str] | None=None,
) -> list[_TreeChange]:
    raw = _run_git_bytes(
        'diff', '--raw', '--no-abbrev', '--no-renames', '--no-ext-diff',
        '--ignore-submodules=none', '-z', parent_sha, tree_oid, '--', *(paths or []),
    )
    # Raw -z output: :<old-mode> <new-mode> <old-oid> <new-oid> <status>\0<path>\0
    tokens = iter(raw.split(b'\0')[:-1])
    changes = []
    for metadata in tokens:
        old_mode, new_mode, _, new_oid, _ = metadata.decode('ascii').removeprefix(':').split()
        path = next(tokens).decode('utf-8')
        # createCommitOnBranch can only add 100644 files or keep an existing regular file's mode.
        # Everything else goes via REST, whose tree entries carry an explicit mode.
        files = ('100644', '100755', '120000')
        if _GITLINK_MODE in (old_mode, new_mode):
            # add, move or remove a submodule. Replacing a file with a submodule (or back) is not
            # supported.
            if not {old_mode, new_mode} <= {'000000', _GITLINK_MODE}:
                raise ValueError(
                    f'unsupported Git mode transition for {path!r}: {old_mode} -> {new_mode}; '
                    'replacing a file with a submodule (or back) is not supported'
                )
            needs_rest = True
        elif new_mode == '000000':
            needs_rest = old_mode not in files
        elif old_mode == '000000':
            needs_rest = new_mode != '100644'
        else:
            needs_rest = not (old_mode == new_mode and new_mode in ('100644', '100755'))
        if not {old_mode, new_mode} <= {'000000', _GITLINK_MODE, *files}:
            raise ValueError(
                f'unsupported Git mode transition for {path!r}: {old_mode} -> {new_mode}'
            )
        changes.append(_TreeChange(path, old_mode, new_mode, new_oid, needs_rest))
    return changes


def _restricted_tree(parent_sha: str, changes: list[_TreeChange]) -> str:
    '''Construct the selected tree without disturbing unrelated entries in the real index.'''
    with tempfile.TemporaryDirectory(prefix='signed-commit-') as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, 'index'))
        _run_git_bytes('read-tree', parent_sha, env=env)
        # Remove old paths first so file/directory replacements are valid in either direction.
        index_info = b''.join(
            f'{change.new_mode} {change.new_oid}\t{change.path}\0'.encode('utf-8')
            for change in sorted(changes, key=lambda c: c.new_mode != '000000')
        )
        _run_git_bytes('update-index', '-z', '--index-info', input=index_info, env=env)
        return _run_git_bytes('write-tree', env=env).decode('ascii').strip()


def _prepare_changes(
    parent_sha: str,
    paths: list[str] | None=None,
    source_commit: str | None=None,
) -> tuple[list[FileChange], str]:
    parent_sha = _commit_oid(parent_sha)
    if source_commit:
        if paths:
            raise ValueError('source-commit cannot be combined with paths')
        source_oid = _commit_oid(source_commit)
        # Read the actual commit headers: rev-list hides parents at shallow boundaries.
        headers = _run_git_bytes('cat-file', 'commit', source_oid).split(b'\n\n', 1)[0].splitlines()
        parents = [line.removeprefix(b'parent ').decode('ascii')
                   for line in headers if line.startswith(b'parent ')]
        if parents != [parent_sha]:
            raise ValueError(
                f'source-commit {source_oid} must have exactly one parent matching '
                f'expected-head-oid {parent_sha}; got {parents}'
            )
        tree_oid = _run_git('rev-parse', f'{source_oid}^{{tree}}').strip()
    else:
        _stage(paths)
        tree_oid = _run_git('write-tree').strip()

    tree_changes = _tree_changes(parent_sha, tree_oid, paths)
    if paths:
        tree_oid = _restricted_tree(parent_sha, tree_changes)

    def to_file_change(c: _TreeChange) -> FileChange:
        if c.new_mode == '000000':
            return FileChange(path=c.path, delete=True, mode=c.old_mode, needs_rest=c.needs_rest)
        if c.new_mode == _GITLINK_MODE:
            return FileChange(
                path=c.path, mode=c.new_mode, gitlink_oid=c.new_oid, needs_rest=True,
            )
        return FileChange(
            path=c.path,
            content=_run_git_bytes('cat-file', 'blob', c.new_oid),
            mode=c.new_mode,
            needs_rest=c.needs_rest,
        )

    return [to_file_change(c) for c in tree_changes], tree_oid


def changes_and_tree_from_worktree(
    parent_sha: str,
    paths: list[str] | None=None,
) -> tuple[list[FileChange], str]:
    '''
    stages worktree-changes (including untracked files) and reads the resulting Git blobs.
    `paths` restricts both staging and the diff. Unrepresentable mode changes are rejected.
    Returns the changes and the oid of the exact tree they produce on top of `parent_sha`.
    '''
    return _prepare_changes(parent_sha=parent_sha, paths=paths)


def _graphql_endpoint(host: str | None) -> str:
    if not host or host == 'github.com':
        return 'https://api.github.com/graphql'
    return f'https://{host}/api/graphql'


def _rest_api_base(host: str | None) -> str:
    if not host or host == 'github.com':
        return 'https://api.github.com'
    return f'https://{host}/api/v3'


def _request(session, method: str, url: str, *, json=None):
    '''
    sends a request with bounded exponential backoff on connection errors and gateway or throttling
    statuses. Returns `(response, ambiguous_failure)`, the latter set if an earlier attempt may have
    been applied server-side. The final response is returned unchecked.
    '''
    send = getattr(session, method.lower())
    ambiguous_failure = False
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            response = send(url, json=json, timeout=(10, 60))
        except (
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
        ) as e:
            if attempt == _MAX_ATTEMPTS:
                raise
            reason = type(e).__name__
        else:
            # a retryable status is a response, not an exception
            if response.status_code not in _RETRYABLE_STATUSES or attempt == _MAX_ATTEMPTS:
                return response, ambiguous_failure
            reason = f'HTTP {response.status_code}'
        ambiguous_failure = True
        backoff = 2 ** (attempt - 1)
        print(f'{method} {url}: {reason} on attempt {attempt}/{_MAX_ATTEMPTS}; '
              f'retrying in {backoff}s')
        time.sleep(backoff)


def _json(session, method: str, url: str, *, json=None) -> dict:
    response, _ = _request(session, method, url, json=json)
    response.raise_for_status()
    return response.json()


def _create_signed_commit_rest(
    *,
    session,
    host: str | None,
    repository: str,
    branch: str,
    expected_head_oid: str,
    message: str,
    changes: list[FileChange],
    expected_tree_oid: str | None,
) -> str:
    '''
    creates a commit via the REST Git Data API and fast-forwards `branch` to it. Used for changes
    createCommitOnBranch cannot express (gitlinks, file modes). Signature and tree are checked
    before the branch moves, so an unsigned or unexpected commit is never published.
    '''
    api = f'{_rest_api_base(host)}/repos/{repository}'
    ref_url = f'{api}/git/refs/heads/{urllib.parse.quote(branch, safe="/")}'

    def tree_entry(change: FileChange) -> dict:
        if change.delete:
            sha = None
        elif change.is_gitlink:
            sha = change.gitlink_oid
        else:
            sha = _json(session, 'POST', f'{api}/git/blobs', json={
                'content': base64.b64encode(change.content).decode('ascii'),
                'encoding': 'base64',
            })['sha']
        return {
            'path': change.path,
            'mode': change.mode,
            'type': 'commit' if change.is_gitlink else 'blob',
            'sha': sha,
        }

    base_tree = _json(session, 'GET', f'{api}/git/commits/{expected_head_oid}')['tree']['sha']
    tree = _json(session, 'POST', f'{api}/git/trees', json={
        'base_tree': base_tree,
        'tree': [tree_entry(c) for c in changes],
    })['sha']
    if expected_tree_oid is not None and tree != expected_tree_oid:
        raise RuntimeError(f'REST-created tree mismatch: expected {expected_tree_oid}, got {tree}')

    # GitHub only signs bot commits without custom author, committer or signature
    commit = _json(session, 'POST', f'{api}/git/commits', json={
        'message': message,
        'tree': tree,
        'parents': [expected_head_oid],
    })
    oid = commit['sha']
    verification = commit.get('verification') or {}
    if verification.get('verified') is not True or verification.get('reason') != 'valid':
        raise RuntimeError(
            f'REST-created commit {oid} is not GitHub-signed '
            f'(verified={verification.get("verified")!r}, '
            f'reason={verification.get("reason")!r}). Branch {repository}:{branch} is unchanged.'
        )

    # force=false only refuses non-fast-forwards. Require the exact head, like expectedHeadOid.
    head = _json(session, 'GET', ref_url)['object']['sha']
    if head != expected_head_oid:
        raise RuntimeError(
            f'branch {repository}:{branch} is at {head}, expected {expected_head_oid}; '
            f'not moving it to signed commit {oid}'
        )
    response, ambiguous_failure = _request(
        session, 'PATCH', ref_url, json={'sha': oid, 'force': False},
    )
    # an earlier attempt may already have moved the ref
    if response.status_code >= 400 and ambiguous_failure:
        if _json(session, 'GET', ref_url)['object']['sha'] == oid:
            return oid
    response.raise_for_status()
    return oid


def create_signed_commit(
    *,
    token: str,
    repository: str,
    branch: str,
    expected_head_oid: str,
    headline: str,
    changes: list[FileChange],
    host: str | None=None,
    allow_empty: bool=False,
    expected_tree_oid: str | None=None,
    body: str='',
) -> str:
    '''
    creates a GitHub-signed commit on `branch` via the `createCommitOnBranch` mutation and returns
    the resulting (signed) commit-oid. The branch-ref is advanced atomically by the mutation.
    The returned signature is checked afterwards; verification failure does not undo the mutation.

    If `changes` is empty and `allow_empty` is set, an empty commit (same tree as
    `expected_head_oid`) is created. This mirrors `git commit --allow-empty` and is needed for
    release-commits, which frequently carry no diff. If `expected_tree_oid` is given, the returned
    commit's tree must match it. The CLI always supplies the exact intended tree.

    Changes with `needs_rest` are committed via `_create_signed_commit_rest`.
    '''
    if not changes and not allow_empty:
        raise ValueError('refusing to create a commit without any file-changes')

    if any(c.needs_rest or c.is_gitlink for c in changes):
        print('submodule or file-mode changes - creating commit via REST Git Data API')
        return _create_signed_commit_rest(
            session=github.github_api(token=token).session,
            host=host,
            repository=repository,
            branch=branch,
            expected_head_oid=expected_head_oid,
            message=f'{headline}\n\n{body}' if body else headline,
            changes=changes,
            expected_tree_oid=expected_tree_oid,
        )

    additions = [
        {'path': c.path, 'contents': base64.b64encode(c.content).decode('ascii')}
        for c in changes if not c.delete
    ]
    deletions = [{'path': c.path} for c in changes if c.delete]

    commit_input = {
        'branch': {
            'repositoryNameWithOwner': repository,
            'branchName': branch,
        },
        'expectedHeadOid': expected_head_oid,
        'message': {'headline': headline, 'body': body},
        # always send fileChanges (even with empty additions/deletions): omitting it entirely
        # makes createCommitOnBranch fail server-side with an opaque "Something went wrong" error.
        # Empty arrays produce an empty commit (same tree as expected_head_oid).
        'fileChanges': {'additions': additions, 'deletions': deletions},
    }

    variables = {'input': commit_input}

    session = github.github_api(token=token).session

    # createCommitOnBranch signs server-side and can be slow or transiently fail under load.
    # expectedHeadOid guards retries against double-apply. A gateway-timeout does not mean the
    # mutation failed. If it was applied, the retry fails with STALE_DATA (recovered below).
    endpoint = _graphql_endpoint(host)
    response, ambiguous_failure = _request(
        session, 'POST', endpoint, json={'query': _MUTATION, 'variables': variables},
    )

    def recover():
        commit = _recover_applied_commit(
            session=session,
            endpoint=endpoint,
            repository=repository,
            branch=branch,
            expected_head_oid=expected_head_oid,
            expected_tree_oid=expected_tree_oid,
        )
        if commit:
            print(
                'createCommitOnBranch: an earlier attempt was applied despite the transient '
                f'error; using branch-head {commit["oid"]}'
            )
        return commit

    commit = None
    # the final attempt may itself be an ambiguous gateway-error while an earlier (or this)
    # attempt was applied server-side - reconcile before raising.
    if ambiguous_failure and response.status_code in _RETRYABLE_STATUSES:
        commit = recover()

    if not commit:
        response.raise_for_status()
        payload = response.json()

        if payload.get('errors'):
            if ambiguous_failure and _is_stale_data(payload['errors']):
                commit = recover()
            if not commit:
                raise RuntimeError(f'createCommitOnBranch failed: {payload["errors"]}')
        else:
            commit = payload['data']['createCommitOnBranch']['commit']

    oid = commit['oid']
    signature = commit.get('signature') or {}
    if (
        signature.get('isValid') is not True
        or signature.get('state') != 'VALID'
        or signature.get('wasSignedByGitHub') is not True
    ):
        raise RuntimeError(
            f'createCommitOnBranch returned commit {oid} without a valid GitHub signature '
            f'(isValid={signature.get("isValid")!r}, state={signature.get("state")!r}, '
            f'wasSignedByGitHub={signature.get("wasSignedByGitHub")!r}). '
            f'The branch {repository}:{branch} may already have advanced; inspect the commit '
            'and the GitHub host signing configuration before retrying.'
        )

    if expected_tree_oid is not None:
        actual_tree_oid = commit['tree']['oid']
        if actual_tree_oid != expected_tree_oid:
            raise RuntimeError(
                f'created commit {commit["oid"]} tree mismatch: '
                f'expected {expected_tree_oid}, got {actual_tree_oid}'
            )
    return oid


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--repository', required=True, help='<org>/<repo>')
    parser.add_argument('--branch', required=True, help='branch to commit onto (unqualified)')
    parser.add_argument('--message', required=True, help='commit headline')
    parser.add_argument('--token', default=os.environ.get('GITHUB_TOKEN'))
    parser.add_argument(
        '--host',
        default='',
        help='GitHub host to commit to (defaults to the host of GITHUB_SERVER_URL)',
    )
    parser.add_argument(
        '--working-directory',
        default='.',
        help='path of the checked-out repository',
    )
    parser.add_argument(
        '--source-commit',
        default='',
        help='sign this immutable commit tree; its single parent must equal expected-head-oid',
    )
    parser.add_argument(
        '--expected-head-oid',
        default=None,
        help='oid the branch is expected at (defaults to current HEAD)',
    )
    parser.add_argument(
        '--paths',
        default='',
        help='newline-separated pathspecs to restrict the commit to',
    )
    parser.add_argument(
        '--allow-empty',
        action='store_true',
        help='create an empty commit when there are no changes (like git commit --allow-empty)',
    )
    parser.add_argument('--github-output', default=os.environ.get('GITHUB_OUTPUT'))
    parsed = parser.parse_args()

    # all git-calls below run against the repository in the current directory
    os.chdir(parsed.working_directory)

    paths = [line.strip() for line in parsed.paths.splitlines() if line.strip()] or None

    expected_head_oid = _commit_oid(parsed.expected_head_oid or 'HEAD')

    changes, tree_oid = _prepare_changes(
        parent_sha=expected_head_oid, paths=paths, source_commit=parsed.source_commit,
    )
    if not changes and not parsed.allow_empty:
        print('no changes to commit - nothing to do')
        return

    host = parsed.host or github.host_org_and_repo(repo_url=None)[0]
    commit_oid = create_signed_commit(
        token=parsed.token,
        repository=parsed.repository,
        branch=parsed.branch,
        expected_head_oid=expected_head_oid,
        headline=parsed.message,
        changes=changes,
        host=host,
        allow_empty=parsed.allow_empty,
        expected_tree_oid=tree_oid,
    )

    print(f'created signed commit {commit_oid} on {parsed.branch}')
    if parsed.github_output:
        with open(parsed.github_output, 'a') as f:
            f.write(f'commit-sha={commit_oid}\n')


if __name__ == '__main__':
    main()
