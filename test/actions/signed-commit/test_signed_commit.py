# SPDX-FileCopyrightText: Contributors to the Gardener project
#
# SPDX-License-Identifier: Apache-2.0

import importlib.util
import os
import subprocess
import sys
import tempfile

import pytest
import yaml

_ACTION_SCRIPT = os.path.join(
    os.path.dirname(__file__),
    os.pardir, os.pardir, os.pardir,
    '.github', 'actions', 'signed-commit', 'signed_commit.py',
)


def _load_module():
    spec = importlib.util.spec_from_file_location('signed_commit', _ACTION_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sc = _load_module()


def _git(repo, *args):
    return subprocess.run(
        ('git', '-C', str(repo), *args), check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    path = str(tmp_path)
    _git(path, 'init', '-q')
    _git(path, 'config', 'user.email', 't@example.org')
    _git(path, 'config', 'user.name', 'tester')
    _git(path, 'config', 'commit.gpgsign', 'false')
    (tmp_path / 'VERSION').write_text('1.0.0\n')
    os.makedirs(tmp_path / '.ocm' / 'release-notes')
    (tmp_path / '.ocm' / 'release-notes' / 'old.yaml').write_text('note\n')
    _git(path, 'add', '-A')
    _git(path, 'commit', '-qm', 'init')
    cwd = os.getcwd()
    os.chdir(path)
    try:
        yield tmp_path
    finally:
        os.chdir(cwd)


def _head(repo_path):
    return subprocess.run(
        ('git', '-C', str(repo_path), 'rev-parse', 'HEAD'),
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def test_bump_scenario_detects_version_and_deletion(repo):
    (repo / 'VERSION').write_text('1.1.0-dev\n')             # version bump
    (repo / '.ocm' / 'release-notes' / 'old.yaml').unlink()  # consumed release-note

    changes, _ = sc.changes_and_tree_from_worktree(parent_sha=_head(repo))
    by_path = {c.path: c for c in changes}

    assert set(by_path) == {'VERSION', '.ocm/release-notes/old.yaml'}
    assert by_path['VERSION'].content == b'1.1.0-dev\n'
    assert by_path['VERSION'].delete is False
    assert by_path['.ocm/release-notes/old.yaml'].delete is True
    assert by_path['.ocm/release-notes/old.yaml'].content is None


def test_detects_untracked_file(repo):
    (repo / 'NEW.txt').write_text('new\n')
    changes, _ = sc.changes_and_tree_from_worktree(parent_sha=_head(repo))
    assert any(c.path == 'NEW.txt' and c.content == b'new\n' for c in changes)


def test_binary_content_preserved(repo):
    (repo / 'b.bin').write_bytes(b'\xff\xfe\x00\x01')
    changes, _ = sc.changes_and_tree_from_worktree(parent_sha=_head(repo))
    binary = next(c for c in changes if c.path == 'b.bin')
    assert binary.content == b'\xff\xfe\x00\x01'


def test_paths_restriction(repo):
    (repo / 'VERSION').write_text('2.0.0\n')
    (repo / 'OTHER.txt').write_text('x\n')
    changes, _ = sc.changes_and_tree_from_worktree(parent_sha=_head(repo), paths=['VERSION'])
    assert [c.path for c in changes] == ['VERSION']


def test_absent_pathspec_is_tolerated(repo):
    (repo / 'VERSION').write_text('2.0.0\n')
    changes, _ = sc.changes_and_tree_from_worktree(
        parent_sha=_head(repo),
        paths=['VERSION', '.ocm/does-not-exist/'],
    )
    assert [c.path for c in changes] == ['VERSION']


def test_no_changes_returns_empty(repo):
    changes, _ = sc.changes_and_tree_from_worktree(parent_sha=_head(repo))
    assert changes == []


# --- create_signed_commit: GraphQL payload (mocked POST) ---

import base64
import functools
import re
import unittest.mock


def _mock_session(response_json):
    captured = {}
    response = unittest.mock.Mock()
    response.json.return_value = response_json

    def post(url, json=None, **kwargs):
        captured['url'] = url
        captured['json'] = json
        return response

    session = unittest.mock.Mock()
    session.post.side_effect = post
    return session, captured


def _patch_api(session):
    api = unittest.mock.Mock()
    api.session = session
    return unittest.mock.patch.object(sc.github, 'github_api', return_value=api)


def _signed_commit_response(oid):
    return {
        'data': {'createCommitOnBranch': {'commit': {
            'oid': oid,
            'signature': {
                'isValid': True,
                'state': 'VALID',
                'wasSignedByGitHub': True,
            },
        }}},
    }


def test_payload_additions_and_deletions():
    ok = _signed_commit_response('deadbeef')
    session, captured = _mock_session(ok)
    with _patch_api(session):
        oid = sc.create_signed_commit(
            token='t', repository='gardener/cc-utils', branch='master',
            expected_head_oid='cafe1234', headline='next version: 1.2.3-dev',
            changes=[
                sc.FileChange(path='VERSION', content=b'1.2.3-dev\n'),
                sc.FileChange(path='.ocm/release-notes/old.yaml', delete=True),
            ],
        )
    assert oid == 'deadbeef'
    inp = captured['json']['variables']['input']
    assert inp['branch'] == {
        'repositoryNameWithOwner': 'gardener/cc-utils', 'branchName': 'master',
    }
    assert inp['expectedHeadOid'] == 'cafe1234'
    assert inp['message'] == {'headline': 'next version: 1.2.3-dev', 'body': ''}
    assert inp['fileChanges']['additions'] == [
        {'path': 'VERSION', 'contents': base64.b64encode(b'1.2.3-dev\n').decode('ascii')},
    ]
    assert inp['fileChanges']['deletions'] == [{'path': '.ocm/release-notes/old.yaml'}]


def test_payload_includes_body_when_given():
    ok = _signed_commit_response('deadbeef')
    session, captured = _mock_session(ok)
    with _patch_api(session):
        sc.create_signed_commit(
            token='t', repository='gardener/cc-utils', branch='master',
            expected_head_oid='cafe1234', headline='pin: rewrite a.yaml',
            body='own-commit: deadbeef',
            changes=[sc.FileChange(path='a', content=b'x')],
        )
    inp = captured['json']['variables']['input']
    assert inp['message'] == {'headline': 'pin: rewrite a.yaml', 'body': 'own-commit: deadbeef'}


def test_payload_binary_base64():
    ok = _signed_commit_response('x')
    session, captured = _mock_session(ok)
    binary = b'\xff\xfe\x00\x01'
    with _patch_api(session):
        sc.create_signed_commit(
            token='t', repository='o/r', branch='b', expected_head_oid='p', headline='m',
            changes=[sc.FileChange(path='bin', content=binary)],
        )
    contents = captured['json']['variables']['input']['fileChanges']['additions'][0]['contents']
    assert base64.b64decode(contents) == binary


def test_empty_changes_rejected_without_allow_empty():
    session, _ = _mock_session({})
    with _patch_api(session):
        with pytest.raises(ValueError):
            sc.create_signed_commit(
                token='t', repository='o/r', branch='b', expected_head_oid='p', headline='m',
                changes=[],
            )
    session.post.assert_not_called()


def test_allow_empty_sends_empty_file_changes():
    ok = _signed_commit_response('empty-oid')
    session, captured = _mock_session(ok)
    with _patch_api(session):
        oid = sc.create_signed_commit(
            token='t', repository='o/r', branch='b', expected_head_oid='p',
            headline='release 1.2.3', changes=[], allow_empty=True,
        )
    assert oid == 'empty-oid'
    # fileChanges MUST be present with empty arrays - omitting it makes GitHub fail server-side
    assert captured['json']['variables']['input']['fileChanges'] == {
        'additions': [], 'deletions': [],
    }


@pytest.mark.parametrize('host,endpoint', [
    (None, 'https://api.github.com/graphql'),
    ('github.tools.sap', 'https://github.tools.sap/api/graphql'),
])
def test_valid_github_signature_is_requested_and_accepted(host, endpoint):
    session, captured = _mock_session(_signed_commit_response('signed-oid'))
    with _patch_api(session):
        oid = sc.create_signed_commit(
            token='t', repository='o/r', branch='b', expected_head_oid='p', headline='m',
            changes=[sc.FileChange(path='a', content=b'x')], host=host,
        )

    assert oid == 'signed-oid'
    assert captured['url'] == endpoint
    # Assert only the signature selection so other commit fields may be added independently.
    selection = re.search(r'\bsignature\s*\{([^{}]*)\}', captured['json']['query'])
    assert selection, 'mutation must request commit signature metadata'
    assert {'isValid', 'state', 'wasSignedByGitHub'} <= set(selection[1].split())


@pytest.mark.parametrize('signature_fields', [
    pytest.param({}, id='missing-signature'),
    pytest.param({'signature': None}, id='null-signature'),
    pytest.param({'signature': {}}, id='empty-signature'),
    pytest.param({'signature': {
        'isValid': False, 'state': 'INVALID', 'wasSignedByGitHub': True,
    }}, id='invalid-signature'),
    pytest.param({'signature': {
        'isValid': True, 'state': 'VALID', 'wasSignedByGitHub': False,
    }}, id='non-github-signature'),
    pytest.param({'signature': {
        'isValid': True, 'state': 'UNKNOWN_KEY', 'wasSignedByGitHub': True,
    }}, id='invalid-state'),
    pytest.param({'signature': {
        'state': 'VALID', 'wasSignedByGitHub': True,
    }}, id='missing-is-valid'),
    pytest.param({'signature': {
        'isValid': True, 'wasSignedByGitHub': True,
    }}, id='missing-state'),
    pytest.param({'signature': {
        'isValid': True, 'state': 'VALID',
    }}, id='missing-github-signer'),
    pytest.param({'signature': {
        'isValid': 'false', 'state': 'VALID', 'wasSignedByGitHub': True,
    }}, id='non-boolean-validity'),
    pytest.param({'signature': {
        'isValid': True, 'state': 'VALID', 'wasSignedByGitHub': 'true',
    }}, id='non-boolean-github-signer'),
])
def test_unverified_signature_fails_after_mutation(signature_fields):
    payload = {'data': {'createCommitOnBranch': {
        'commit': {'oid': 'unverified-oid', **signature_fields},
    }}}
    session, _ = _mock_session(payload)
    with _patch_api(session):
        with pytest.raises(RuntimeError, match='signature') as exc:
            sc.create_signed_commit(
                token='t', repository='o/r', branch='release', expected_head_oid='p',
                headline='m', changes=[sc.FileChange(path='a', content=b'x')],
            )

    message = str(exc.value)
    assert 'unverified-oid' in message
    assert 'o/r' in message
    assert 'release' in message
    assert 'already' in message and 'advanced' in message
    assert 'inspect' in message.lower()
    session.post.assert_called_once()  # never attempt a rollback or repeat the mutation


@pytest.mark.parametrize('include_data', [False, True])
def test_graphql_errors_raise(include_data):
    err = _signed_commit_response('signed-oid') if include_data else {}
    err['errors'] = [{'message': 'Expected branch to point to "abc"'}]
    session, _ = _mock_session(err)
    with _patch_api(session):
        with pytest.raises(RuntimeError, match='createCommitOnBranch failed') as exc:
            sc.create_signed_commit(
                token='t', repository='o/r', branch='b', expected_head_oid='p', headline='m',
                changes=[sc.FileChange(path='a', content=b'x')],
            )
    assert 'Expected branch to point to "abc"' in str(exc.value)


def test_endpoint_defaults_and_ghes():
    assert sc._graphql_endpoint(None) == 'https://api.github.com/graphql'
    assert sc._graphql_endpoint('github.com') == 'https://api.github.com/graphql'
    assert sc._graphql_endpoint('github.tools.sap') == 'https://github.tools.sap/api/graphql'


# --- create_signed_commit: transient-failure retry (gateway statuses + connection errors) ---
import requests.exceptions


def _http_response(status_code, response_json=None):
    '''A Mock response that behaves like requests.Response for status handling: a real
    status_code and a raise_for_status that raises HTTPError for >= 400 (as requests does).'''
    response = unittest.mock.Mock()
    response.status_code = status_code
    response.json.return_value = response_json or {}

    def raise_for_status():
        if status_code >= 400:
            raise requests.exceptions.HTTPError(f'{status_code} Server Error')

    response.raise_for_status.side_effect = raise_for_status
    return response


def _session_returning(responses):
    '''Build a session whose .post returns each entry of `responses` in turn. An entry that is an
    Exception instance is raised instead of returned (to simulate Timeout/ConnectionError).'''
    session = unittest.mock.Mock()
    it = iter(responses)

    def post(url, json=None, **kwargs):
        item = next(it)
        if isinstance(item, Exception):
            raise item
        return item

    session.post.side_effect = post
    return session


def test_retries_on_gateway_status_then_succeeds(monkeypatch):
    monkeypatch.setattr(sc.time, 'sleep', lambda *_: None)  # no real backoff waits
    ok = _http_response(200, _signed_commit_response('signed-after-retry'))
    session = _session_returning([
        _http_response(504), _http_response(502), ok,
    ])
    with _patch_api(session):
        oid = sc.create_signed_commit(
            token='t', repository='o/r', branch='b', expected_head_oid='p', headline='m',
            changes=[sc.FileChange(path='a', content=b'x')],
        )
    assert oid == 'signed-after-retry'
    assert session.post.call_count == 3


def test_retries_on_connection_error_then_succeeds(monkeypatch):
    monkeypatch.setattr(sc.time, 'sleep', lambda *_: None)
    ok = _http_response(200, _signed_commit_response('signed-after-conn-retry'))
    session = _session_returning([
        requests.exceptions.ConnectionError('boom'),
        requests.exceptions.Timeout('slow'),
        ok,
    ])
    with _patch_api(session):
        oid = sc.create_signed_commit(
            token='t', repository='o/r', branch='b', expected_head_oid='p', headline='m',
            changes=[sc.FileChange(path='a', content=b'x')],
        )
    assert oid == 'signed-after-conn-retry'
    assert session.post.call_count == 3


def test_exhausts_retries_on_persistent_gateway_status(monkeypatch):
    monkeypatch.setattr(sc.time, 'sleep', lambda *_: None)
    # 5 mutation attempts, then a (also failing) branch-head reconcile query
    session = _session_returning([_http_response(504) for _ in range(6)])
    with _patch_api(session):
        with pytest.raises(requests.exceptions.HTTPError, match='504'):
            sc.create_signed_commit(
                token='t', repository='o/r', branch='b', expected_head_oid='p', headline='m',
                changes=[sc.FileChange(path='a', content=b'x')],
            )
    # max_attempts + reconcile, then final raise_for_status surfaces the original 504
    assert session.post.call_count == 6


def test_non_retryable_http_status_is_not_retried(monkeypatch):
    monkeypatch.setattr(sc.time, 'sleep', lambda *_: None)
    session = _session_returning([_http_response(422)])  # client error: must not retry
    with _patch_api(session):
        with pytest.raises(requests.exceptions.HTTPError, match='422'):
            sc.create_signed_commit(
                token='t', repository='o/r', branch='b', expected_head_oid='p', headline='m',
                changes=[sc.FileChange(path='a', content=b'x')],
            )
    session.post.assert_called_once()


# These tests keep Git real, and replace only the GitHub GraphQL boundary.
def _commit(repo, message='change'):
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-qm', message)
    return _head(repo)


def _main(monkeypatch, parent, *args):
    monkeypatch.delenv('GITHUB_OUTPUT', raising=False)
    monkeypatch.setattr(sys, 'argv', [
        'signed_commit.py', '--repository', 'o/r', '--branch', 'main',
        '--message', 'signed change', '--expected-head-oid', parent, *args,
    ])
    monkeypatch.setattr(sc.github, 'host_org_and_repo', lambda **kwargs: ('github.com', 'o', 'r'))
    sc.main()


def _git_tree_api(repo, reported_tree=None):
    '''Apply the GraphQL file changes to a real, private Git index.'''
    captured = {}
    session = unittest.mock.Mock()

    def post(url, json, timeout=None):
        captured['query'] = json['query']
        inp = captured['input'] = json['variables']['input']
        parent = inp['expectedHeadOid']
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, 'index'))

            def git(*args, input=None):
                return subprocess.run(
                    ('git', '-C', str(repo), *args), env=env, input=input,
                    capture_output=True, check=True,
                ).stdout

            git('read-tree', parent)
            for deletion in inp['fileChanges']['deletions']:
                git('update-index', '--force-remove', '--', deletion['path'])
            for addition in inp['fileChanges']['additions']:
                path = addition['path']
                old_entry = git('ls-tree', parent, '--', path)
                mode = old_entry.split(b' ', 1)[0].decode() if old_entry else '100644'
                blob = git(
                    'hash-object', '-w', '--stdin',
                    input=base64.b64decode(addition['contents']),
                ).strip().decode()
                git('update-index', '--add', '--cacheinfo', mode, blob, path)
            tree = git('write-tree').strip().decode()
            oid = git('commit-tree', tree, '-p', parent, '-m', 'API commit').strip().decode()
        captured.update(tree=tree, oid=oid)
        response = unittest.mock.Mock()
        payload = _signed_commit_response(oid)
        payload['data']['createCommitOnBranch']['commit']['tree'] = {
            'oid': reported_tree or tree,
        }
        response.json.return_value = payload
        return response

    session.post.side_effect = post
    return session, captured


def test_worktree_reads_normalised_index_blobs(repo):
    (repo / '.gitattributes').write_text('VERSION text eol=lf\n')
    (repo / 'VERSION').write_bytes(b'2.0.0\r\n')
    changes, _ = sc.changes_and_tree_from_worktree(parent_sha=_head(repo))
    assert next(c.content for c in changes if c.path == 'VERSION') == b'2.0.0\n'
    assert (repo / 'VERSION').read_bytes() == b'2.0.0\r\n'


def test_source_commit_signs_exact_tree_and_leaves_workspace_untouched(repo, monkeypatch, tmp_path):
    parent = _head(repo)
    (repo / 'VERSION').write_text('2.0.0\n')
    (repo / 'binary\tname\n.bin').write_bytes(b'\xff\x00\r\n')
    (repo / '.ocm/release-notes/old.yaml').unlink()
    source = _commit(repo)
    expected_tree = _git(repo, 'rev-parse', f'{source}^{{tree}}')
    (repo / 'VERSION').write_text('unrelated staged value\n')
    _git(repo, 'add', 'VERSION')
    (repo / 'VERSION').write_text('unrelated worktree value\n')
    (repo / 'commit-digest').write_text(source)
    index_before = _git(repo, 'write-tree')
    status_before = _git(repo, 'status', '--porcelain=v1', '-z')
    output = tmp_path / '.git' / 'github-output'
    session, captured = _git_tree_api(repo)
    with _patch_api(session):
        _main(monkeypatch, parent, '--source-commit', source, '--github-output', str(output))
    assert captured['tree'] == expected_tree
    assert 'tree' in captured['query']
    assert output.read_text() == f'commit-sha={captured["oid"]}\n'
    assert _head(repo) == source
    assert _git(repo, 'write-tree') == index_before
    assert _git(repo, 'status', '--porcelain=v1', '-z') == status_before
    assert (repo / 'VERSION').read_text() == 'unrelated worktree value\n'


def test_worktree_path_filter_verifies_only_selected_tree(repo, monkeypatch):
    parent = _head(repo)
    (repo / 'unrelated').write_text('already staged\n')
    _git(repo, 'add', 'unrelated')
    (repo / 'VERSION').write_text('2.0.0\n')
    session, captured = _git_tree_api(repo)
    with _patch_api(session):
        _main(monkeypatch, parent, '--paths', 'VERSION')
    assert [a['path'] for a in captured['input']['fileChanges']['additions']] == ['VERSION']
    assert _git(repo, 'ls-tree', captured['tree'], '--', 'unrelated') == ''
    assert _git(repo, 'ls-files', '--', 'unrelated') == 'unrelated'


def _mode_transition(repo, old_mode, new_mode):
    '''Commit `entry` with old_mode (None: absent), then with new_mode. Returns (parent, source).'''
    def entry(mode, value):
        if mode == '160000':
            oid = value
        else:
            oid = subprocess.run(
                ('git', 'hash-object', '-w', '--stdin'), input=value.encode(),
                check=True, capture_output=True,
            ).stdout.decode().strip()
        _git(repo, 'update-index', '--add', '--cacheinfo', mode, oid, 'entry')

    initial = _head(repo)
    if old_mode:
        entry(old_mode, initial if old_mode == '160000' else '/outside/secret')
        _git(repo, 'commit', '-qm', 'old mode')
    parent = _head(repo)
    # The gitlink object is a real commit; the symlink blob is never dereferenced.
    entry(new_mode, parent if new_mode == '160000' else '/different/secret')
    _git(repo, 'commit', '-qm', 'new mode')
    return parent, _head(repo)


@pytest.mark.parametrize('old_mode,new_mode', [('100644', '160000'), ('160000', '100644')])
def test_file_submodule_replacement_fails_before_post(repo, monkeypatch, old_mode, new_mode):
    parent, source = _mode_transition(repo, old_mode, new_mode)
    session, _ = _mock_session({})
    reason = 'replacing a file with a submodule \\(or back\\) is not supported'
    with _patch_api(session):
        with pytest.raises(ValueError, match=f'unsupported Git mode transition.*; {reason}$'):
            _main(monkeypatch, parent, '--source-commit', source)
    session.post.assert_not_called()


@pytest.mark.parametrize('old_mode,new_mode', [
    (None, '100755'), ('100644', '100755'), ('100755', '100644'),
    (None, '120000'), ('100644', '120000'), ('120000', '100644'),
    ('120000', '120000'),
])
def test_file_mode_changes_are_committed_via_rest(repo, monkeypatch, old_mode, new_mode):
    parent, source = _mode_transition(repo, old_mode, new_mode)
    api = _GitRestApi(repo, branch_head=parent)
    with api.patched():
        _main(monkeypatch, parent, '--source-commit', source)
    new_head = api.refs['main']
    assert _git(repo, 'rev-parse', f'{new_head}^{{tree}}') == \
        _git(repo, 'rev-parse', f'{source}^{{tree}}')
    assert _git(repo, 'ls-tree', new_head, '--', 'entry').startswith(f'{new_mode} blob')


def test_new_executables_with_regular_changes_via_rest(repo, monkeypatch):
    # e.g. moving a branch onto a release tree that adds scripts and deletes files
    (repo / 'old-script').write_text('#!/bin/sh\n')
    (repo / 'old-script').chmod(0o755)
    parent = _commit(repo, 'old script')
    (repo / 'old-script').unlink()
    (repo / 'new-script').write_text('#!/bin/sh\nexit 0\n')
    (repo / 'new-script').chmod(0o755)
    (repo / 'VERSION').write_text('2.0.0\n')
    source = _commit(repo, 'release tree')
    api = _GitRestApi(repo, branch_head=parent)
    with api.patched():
        _main(monkeypatch, parent, '--source-commit', source)
    new_head = api.refs['main']
    assert _git(repo, 'rev-parse', f'{new_head}^{{tree}}') == \
        _git(repo, 'rev-parse', f'{source}^{{tree}}')
    assert _git(repo, 'ls-tree', new_head, '--', 'new-script').startswith('100755 blob')
    assert _git(repo, 'ls-tree', new_head, '--', 'old-script') == ''


def test_existing_executable_content_update_preserves_mode(repo, monkeypatch):
    (repo / 'script').write_text('#!/bin/sh\nexit 0\n')
    (repo / 'script').chmod(0o755)
    parent = _commit(repo)
    (repo / 'script').write_text('#!/bin/sh\nexit 1\n')
    source = _commit(repo)
    session, captured = _git_tree_api(repo)
    with _patch_api(session):
        _main(monkeypatch, parent, '--source-commit', source)
    assert captured['tree'] == _git(repo, 'rev-parse', f'{source}^{{tree}}')
    assert _git(repo, 'ls-tree', captured['tree'], '--', 'script').startswith('100755 blob')


def test_unchanged_special_entries_and_symlink_deletion(repo, monkeypatch):
    (repo / 'link').symlink_to('/outside/secret')
    (repo / 'unchanged-link').symlink_to('/outside/also-secret')
    _git(repo, 'add', '-A')
    _git(repo, 'update-index', '--add', '--cacheinfo', '160000', _head(repo), 'submodule')
    _git(repo, 'commit', '-qm', 'special entries')
    parent = _head(repo)
    (repo / 'link').unlink()
    (repo / 'VERSION').write_text('2.0.0\n')
    _git(repo, 'add', '-u', '--', 'link', 'VERSION')
    _git(repo, 'commit', '-qm', 'delete symlink')
    source = _head(repo)
    session, captured = _git_tree_api(repo)
    with _patch_api(session):
        _main(monkeypatch, parent, '--source-commit', source)
    assert captured['tree'] == _git(repo, 'rev-parse', f'{source}^{{tree}}')
    assert captured['input']['fileChanges']['deletions'] == [{'path': 'link'}]


@pytest.mark.parametrize('case', ['wrong-parent', 'root', 'merge', 'paths'])
def test_source_commit_requires_one_matching_parent_and_full_tree(repo, monkeypatch, case):
    parent = _head(repo)
    source = _git(repo, 'commit-tree', 'HEAD^{tree}', '-p', parent, '-m', 'source')
    if case == 'wrong-parent':
        parent = source
    elif case == 'root':
        source = parent
    elif case == 'merge':
        source = _git(repo, 'commit-tree', 'HEAD^{tree}', '-p', parent, '-p', source, '-m', 'merge')
    extra_args = ['--paths', 'VERSION'] if case == 'paths' else []
    session, _ = _mock_session({})
    with _patch_api(session):
        with pytest.raises(ValueError, match='parent|paths'):
            _main(monkeypatch, parent, '--source-commit', source, *extra_args)
    session.post.assert_not_called()


def test_api_tree_mismatch_fails_without_success_output(repo, monkeypatch, tmp_path):
    parent = _head(repo)
    (repo / 'VERSION').write_text('2.0.0\n')
    source = _commit(repo)
    output = tmp_path / '.git' / 'github-output'
    session, _ = _git_tree_api(repo, reported_tree='0' * 40)
    with _patch_api(session):
        with pytest.raises(RuntimeError, match='tree.*mismatch|tree.*does not match'):
            _main(monkeypatch, parent, '--source-commit', source, '--github-output', str(output))
    assert not output.exists()


def _action(name):
    path = os.path.join(os.path.dirname(_ACTION_SCRIPT), '..', name, 'action.yaml')
    with open(path) as f:
        return yaml.safe_load(f)


def _run_step(repo, step, output, **env):
    subprocess.run(
        ('bash', '-c', step['run']), cwd=repo, check=True, capture_output=True, text=True,
        env=dict(os.environ, GITHUB_OUTPUT=str(output), **env),
    )
    return output.read_text()


def test_release_signing_uses_captured_commit_without_reset(repo, tmp_path):
    parent = _head(repo)
    (repo / 'VERSION').write_text('2.0.0\n')
    source = _commit(repo)
    (repo / 'commit-digest').write_text(source)
    steps = {s.get('id'): s for s in _action('release')['runs']['steps'] if 'id' in s}
    values = _run_step(repo, steps['release-parent'], tmp_path / '.git' / 'release-output')
    assert f'parent={parent}\n' in values
    assert f'source-commit={source}\n' in values
    assert _head(repo) == source
    assert steps['sign-release-commit']['with']['source-commit'] == (
        '${{ steps.release-parent.outputs.source-commit }}'
    )


def test_release_bump_amends_note_deletions_before_capture(repo, tmp_path):
    parent = _head(repo)
    (repo / 'VERSION').write_text('2.0.0-dev\n')
    _commit(repo, 'next version: 2.0.0-dev')
    (repo / '.ocm/release-notes/old.yaml').unlink()
    (repo / '.ocm/release-notes').rmdir()
    (repo / 'commit-digest').write_text('capture helper artifact\n')
    steps = _action('release')['runs']['steps']
    capture = next(s for s in steps if s.get('id') == 'push-bump-commit')
    values = _run_step(
        repo, capture, tmp_path / '.git' / 'bump-output',
        RELEASE_NOTES_PATH='.ocm/release-notes',
    )
    source = _head(repo)
    assert f'branch-tip={parent}\n' in values
    assert f'source-commit={source}\n' in values
    assert _git(repo, 'ls-tree', '-r', '--name-only', source) == 'VERSION'
    assert _git(repo, 'log', '-1', '--format=%s') == 'next version: 2.0.0-dev'
    signing = next(s for s in steps if s.get('name') == 'push-bump-commit-signed')
    assert signing['with']['source-commit'] == (
        '${{ steps.push-bump-commit.outputs.source-commit }}'
    )


@pytest.mark.parametrize('notes_path', ['', '.ocm/nonexistent'])
def test_release_bump_tolerates_absent_notes_path(repo, tmp_path, notes_path):
    (repo / 'VERSION').write_text('2.0.0-dev\n')
    source = _commit(repo)
    capture = next(
        s for s in _action('release')['runs']['steps'] if s.get('id') == 'push-bump-commit'
    )
    values = _run_step(
        repo, capture, tmp_path / '.git' / 'bump-output', RELEASE_NOTES_PATH=notes_path,
    )
    assert f'source-commit={source}\n' in values
    assert _head(repo) == source


def test_release_bump_amend_excludes_unrelated_staged_files(repo, tmp_path):
    (repo / 'VERSION').write_text('2.0.0-dev\n')
    _commit(repo)
    (repo / '.ocm/release-notes/old.yaml').unlink()
    (repo / 'unrelated').write_text('already staged\n')
    _git(repo, 'add', 'unrelated')
    capture = next(
        s for s in _action('release')['runs']['steps'] if s.get('id') == 'push-bump-commit'
    )
    _run_step(
        repo, capture, tmp_path / '.git' / 'bump-output',
        RELEASE_NOTES_PATH='.ocm/release-notes',
    )
    assert _git(repo, 'ls-tree', '-r', '--name-only', 'HEAD') == 'VERSION'
    assert _git(repo, 'diff', '--cached', '--name-only') == 'unrelated'


def _signed_commit_step(name):
    return next(
        s for s in _action('signed-commit')['runs']['steps'] if s.get('name') == name
    )


def _run_bash(repo, step, output, **env):
    '''run a step's bash `run:` script, returning the CompletedProcess (does not raise on error).'''
    return subprocess.run(
        ('bash', '-c', step['run']), cwd=repo, capture_output=True, text=True,
        env=dict(os.environ, GITHUB_OUTPUT=str(output), **env),
    )


@pytest.mark.parametrize('branch,manage,expected_head_oid', [
    ('master', 'false', ''),      # existing-branch mode
    ('', 'true', 'p'),            # managed-branch mode
])
def test_validate_inputs_accepts_valid_combinations(
    repo, tmp_path, branch, manage, expected_head_oid,
):
    step = _signed_commit_step('validate-inputs')
    result = _run_bash(
        repo, step, tmp_path / '.git' / 'validate-output',
        BRANCH=branch, MANAGE=manage, EXPECTED_HEAD_OID=expected_head_oid,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('branch,manage,expected_head_oid,reason', [
    ('', 'false', '', 'branch is required'),
    ('master', 'true', 'p', 'must not be combined with an explicit branch'),
    ('', 'true', '', 'requires expected-head-oid'),
])
def test_validate_inputs_rejects_invalid_combinations(
    repo, tmp_path, branch, manage, expected_head_oid, reason,
):
    step = _signed_commit_step('validate-inputs')
    result = _run_bash(
        repo, step, tmp_path / '.git' / 'validate-output',
        BRANCH=branch, MANAGE=manage, EXPECTED_HEAD_OID=expected_head_oid,
    )
    assert result.returncode != 0
    assert reason in result.stdout


def test_create_and_cleanup_gate_on_manage_signing_branch():
    # the throwaway-branch lifecycle steps only run when manage-signing-branch is 'true'.
    create = _signed_commit_step('create-signing-branch')
    cleanup = _signed_commit_step('cleanup-signing-branch')
    assert create['if'] == "${{ inputs.manage-signing-branch == 'true' }}"
    assert cleanup['if'] == (
        "${{ always() && inputs.manage-signing-branch == 'true' "
        "&& steps.signing-branch.outputs.name != '' }}"
    )
    # cleanup deletes the ref at the signed commit, falling back to the branch's initial oid.
    assert cleanup['env']['EXPECTED_OID'] == (
        "${{ steps.commit.outputs.commit-sha || steps.signing-branch.outputs.expected-oid }}"
    )


def test_signed_commit_branch_falls_back_to_managed_branch():
    # the mutation commits onto an explicit branch, or the throwaway one created by the action.
    commit = _signed_commit_step('signed-commit')
    assert commit['env']['BRANCH'] == (
        '${{ inputs.branch || steps.signing-branch.outputs.name }}'
    )


def test_fetch_and_reset_gates_on_fetch_signed_commit():
    fetch = _signed_commit_step('fetch-and-reset')
    assert fetch['if'] == "${{ inputs.fetch-signed-commit == 'true' }}"


# --- create_signed_commit: recovery when a timed-out attempt was actually applied ---

_STALE = {'errors': [{'type': 'STALE_DATA', 'message': 'Expected branch to point to "p"'}]}


def _branch_head_response(oid, parents, tree='t', signed=True):
    return _http_response(200, {'data': {'repository': {'ref': {'target': {
        'oid': oid,
        'tree': {'oid': tree},
        'parents': {'nodes': [{'oid': p} for p in parents]},
        'signature': {'isValid': signed, 'state': 'VALID', 'wasSignedByGitHub': signed},
    }}}}})


def _create(**kwargs):
    return sc.create_signed_commit(
        token='t', repository='o/r', branch='b', expected_head_oid='p', headline='m',
        changes=[sc.FileChange(path='a', content=b'x')], **kwargs,
    )


def test_stale_data_after_gateway_timeout_adopts_applied_commit(monkeypatch):
    monkeypatch.setattr(sc.time, 'sleep', lambda *_: None)
    session = _session_returning([
        _http_response(504),
        _http_response(200, _STALE),
        _branch_head_response('applied-oid', parents=['p'], tree='t'),
    ])
    with _patch_api(session):
        oid = _create(expected_tree_oid='t')
    assert oid == 'applied-oid'
    assert session.post.call_count == 3


def test_gateway_timeout_on_final_attempt_adopts_applied_commit(monkeypatch):
    monkeypatch.setattr(sc.time, 'sleep', lambda *_: None)
    session = _session_returning(
        [_http_response(504)] * 5 + [_branch_head_response('applied-oid', parents=['p'])]
    )
    with _patch_api(session):
        oid = _create(expected_tree_oid='t')
    assert oid == 'applied-oid'
    assert session.post.call_count == 6


def test_gateway_timeout_on_final_attempt_without_applied_commit_raises(monkeypatch):
    monkeypatch.setattr(sc.time, 'sleep', lambda *_: None)
    session = _session_returning(
        [_http_response(504)] * 5 + [_branch_head_response('p', parents=['pp'])]
    )
    with _patch_api(session):
        with pytest.raises(requests.exceptions.HTTPError, match='504'):
            _create(expected_tree_oid='t')


@pytest.mark.parametrize('head', [
    _branch_head_response('x', parents=['other']),
    _branch_head_response('x', parents=['p'], tree='other-tree'),
    _branch_head_response('x', parents=['p'], signed=False),
])
def test_stale_data_after_gateway_timeout_rejects_foreign_head(monkeypatch, head):
    monkeypatch.setattr(sc.time, 'sleep', lambda *_: None)
    session = _session_returning([_http_response(504), _http_response(200, _STALE), head])
    with _patch_api(session):
        with pytest.raises(RuntimeError, match='STALE_DATA'):
            _create(expected_tree_oid='t')


@pytest.mark.parametrize('reconcile', [
    _http_response(502),
    requests.exceptions.ReadTimeout('reconcile timed out'),
])
def test_failing_reconcile_query_falls_back_to_original_error(monkeypatch, reconcile):
    monkeypatch.setattr(sc.time, 'sleep', lambda *_: None)
    session = _session_returning([_http_response(504), _http_response(200, _STALE), reconcile])
    with _patch_api(session):
        with pytest.raises(RuntimeError, match='STALE_DATA'):
            _create(expected_tree_oid='t')


def test_stale_data_without_prior_transient_failure_is_not_recovered(monkeypatch):
    session = _session_returning([_http_response(200, _STALE)])
    with _patch_api(session):
        with pytest.raises(RuntimeError, match='STALE_DATA'):
            _create()
    session.post.assert_called_once()


# --- submodule gitlinks: committed via the REST Git Data API ---

class _GitRestApi:
    '''Fake REST Git Data API that creates real Git objects in the test repository.'''

    def __init__(self, repo, branch_head, verification=None, ref_moved_to=None):
        self.repo = repo
        self.refs = {'main': branch_head}
        self.verification = (
            {'verified': True, 'reason': 'valid'} if verification is None else verification
        )
        self.ref_moved_to = ref_moved_to
        self.calls = []
        self.patch_responses = []  # optional queue of responses/exceptions for PATCH
        self.session = unittest.mock.Mock()
        for method in ('get', 'post', 'patch'):
            getattr(self.session, method).side_effect = functools.partial(
                self.request, method.upper(),
            )

    def _git(self, *args, input=None, env=None):
        return subprocess.run(
            ('git', '-C', str(self.repo), *args), input=input, env=env,
            capture_output=True, check=True,
        ).stdout.decode().strip()

    def request(self, method, url, json=None, timeout=None):
        assert not url.endswith('/graphql'), 'GraphQL must not be used for REST-only changes'
        path = url.split('/repos/o/r/', 1)[1]
        self.calls.append((method, path, json))
        if method == 'POST' and path == 'git/blobs':
            sha = self._git('hash-object', '-w', '--stdin', input=base64.b64decode(json['content']))
            return _http_response(201, {'sha': sha})
        if method == 'GET' and path.startswith('git/commits/'):
            return _http_response(200, {'tree': {'sha': self._git(
                'rev-parse', f'{path.removeprefix("git/commits/")}^{{tree}}',
            )}})
        if method == 'POST' and path == 'git/trees':
            with tempfile.TemporaryDirectory() as tmp:
                env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, 'index'))
                self._git('read-tree', json['base_tree'], env=env)
                for entry in json['tree']:
                    if entry['sha'] is None:
                        self._git('update-index', '--force-remove', '--', entry['path'], env=env)
                    else:
                        self._git(
                            'update-index', '--add', '--cacheinfo',
                            entry['mode'], entry['sha'], entry['path'], env=env,
                        )
                return _http_response(201, {'sha': self._git('write-tree', env=env)})
        if method == 'POST' and path == 'git/commits':
            assert set(json) == {'message', 'tree', 'parents'}  # no author/committer/signature
            sha = self._git(
                'commit-tree', json['tree'], *[a for p in json['parents'] for a in ('-p', p)],
                '-m', json['message'],
            )
            return _http_response(201, {
                'sha': sha, 'tree': {'sha': json['tree']}, 'verification': self.verification,
            })
        if method == 'GET' and path == 'git/refs/heads/main':
            if self.ref_moved_to:
                self.refs['main'] = self.ref_moved_to
            return _http_response(200, {'object': {'sha': self.refs['main']}})
        if method == 'PATCH' and path == 'git/refs/heads/main':
            if self.patch_responses:
                item = self.patch_responses.pop(0)
                if item == 'apply-then-timeout':
                    self.refs['main'] = json['sha']
                    raise requests.exceptions.Timeout()
                return item
            assert json['force'] is False
            self.refs['main'] = json['sha']
            return _http_response(200, {'object': {'sha': json['sha']}})
        raise AssertionError(f'unexpected request {method} {path}')

    def patched(self):
        return _patch_api(self.session)

    def methods(self):
        return [(m, p) for m, p, _ in self.calls]


def _nested_repo(path):
    '''A checked-out submodule: a nested repository with two commits. Returns their oids.'''
    path.mkdir()
    _git(path, 'init', '-q')
    _git(path, 'config', 'user.email', 't@example.org')
    _git(path, 'config', 'user.name', 'tester')
    _git(path, 'config', 'commit.gpgsign', 'false')
    oids = []
    for version in ('1', '2'):
        (path / 'file').write_text(version)
        _git(path, 'add', '-A')
        _git(path, 'commit', '-qm', version)
        oids.append(_git(path, 'rev-parse', 'HEAD'))
    return oids


def _submodule_upgrade(repo):
    '''Commit submodule `base`, then move it and change a file. Returns (parent, new oid).'''
    old, new = _nested_repo(repo / 'base')
    _git(repo / 'base', 'checkout', '-q', old)
    _git(repo, 'add', '-A')
    parent = _commit(repo, 'add submodule')
    assert _git(repo, 'ls-tree', parent, '--', 'base').startswith('160000 commit')
    _git(repo / 'base', 'checkout', '-q', new)
    (repo / 'VERSION').write_text('2.0.0\n')
    return parent, new


def test_gitlink_update_is_a_supported_change(repo):
    parent, new = _submodule_upgrade(repo)
    changes, _ = sc.changes_and_tree_from_worktree(parent_sha=parent)
    gitlink = next(c for c in changes if c.path == 'base')
    assert gitlink.is_gitlink and gitlink.gitlink_oid == new and gitlink.content is None
    assert next(c for c in changes if c.path == 'VERSION').mode == '100644'


def test_gitlink_commit_is_created_via_rest_with_exact_tree(repo, monkeypatch, tmp_path):
    parent, new = _submodule_upgrade(repo)
    _git(repo, 'add', '-A')
    expected_tree = _git(repo, 'write-tree')
    output = tmp_path / '.git' / 'github-output'
    api = _GitRestApi(repo, branch_head=parent)
    with api.patched():
        _main(monkeypatch, parent, '--github-output', str(output))
    new_head = api.refs['main']
    assert _git(repo, 'rev-parse', f'{new_head}^{{tree}}') == expected_tree
    assert _git(repo, 'rev-parse', f'{new_head}^') == parent
    assert _git(repo, 'ls-tree', new_head, '--', 'base') == f'160000 commit {new}\tbase'
    assert output.read_text() == f'commit-sha={new_head}\n'
    # the branch only moves after the commit was checked
    assert api.methods()[-3:] == [
        ('POST', 'git/commits'), ('GET', 'git/refs/heads/main'), ('PATCH', 'git/refs/heads/main'),
    ]


def test_gitlink_addition_and_removal_via_rest(repo, monkeypatch):
    initial = _head(repo)
    # index-only gitlinks (no submodule checkout): commit without `git add -A`
    _git(repo, 'update-index', '--add', '--cacheinfo', '160000', initial, 'old-sub')
    _git(repo, 'commit', '-qm', 'add old-sub')
    parent = _head(repo)
    _git(repo, 'update-index', '--force-remove', '--', 'old-sub')
    _git(repo, 'update-index', '--add', '--cacheinfo', '160000', parent, 'new-sub')
    _git(repo, 'commit', '-qm', 'swap submodules')
    source = _head(repo)
    api = _GitRestApi(repo, branch_head=parent)
    with api.patched():
        _main(monkeypatch, parent, '--source-commit', source)
    assert _git(repo, 'rev-parse', f'{api.refs["main"]}^{{tree}}') == \
        _git(repo, 'rev-parse', f'{source}^{{tree}}')


def test_gitlink_commit_preserves_executable_mode_and_binary_content(repo, monkeypatch):
    (repo / 'script').write_text('#!/bin/sh\n')
    (repo / 'script').chmod(0o755)
    parent = _commit(repo, 'script')
    (repo / 'script').write_text('#!/bin/sh\nexit 1\n')
    (repo / 'bin').write_bytes(b'\xff\x00\r\n')
    _git(repo, 'add', '-A')
    _git(repo, 'update-index', '--add', '--cacheinfo', '160000', parent, 'base')
    _git(repo, 'commit', '-qm', 'upgrade')
    source = _head(repo)
    api = _GitRestApi(repo, branch_head=parent)
    with api.patched():
        _main(monkeypatch, parent, '--source-commit', source)
    assert _git(repo, 'rev-parse', f'{api.refs["main"]}^{{tree}}') == \
        _git(repo, 'rev-parse', f'{source}^{{tree}}')


@pytest.mark.parametrize('verification', [
    {'verified': False, 'reason': 'unsigned'},
    {'verified': True, 'reason': 'unknown_key'},
    {},
])
def test_unsigned_rest_commit_never_moves_branch(repo, monkeypatch, tmp_path, verification):
    parent, new = _submodule_upgrade(repo)
    output = tmp_path / '.git' / 'github-output'
    api = _GitRestApi(repo, branch_head=parent, verification=verification)
    with api.patched():
        with pytest.raises(RuntimeError, match='not GitHub-signed'):
            _main(monkeypatch, parent, '--github-output', str(output))
    assert api.refs['main'] == parent
    assert not any(m == 'PATCH' for m, _ in api.methods())
    assert not output.exists()


def test_rest_tree_mismatch_never_moves_branch(repo, monkeypatch):
    parent, new = _submodule_upgrade(repo)
    changes, _ = sc.changes_and_tree_from_worktree(parent_sha=parent)
    api = _GitRestApi(repo, branch_head=parent)
    with api.patched():
        with pytest.raises(RuntimeError, match='tree mismatch'):
            sc.create_signed_commit(
                token='t', repository='o/r', branch='main', expected_head_oid=parent,
                headline='m', changes=changes, expected_tree_oid='0' * 40,
            )
    assert api.refs['main'] == parent
    assert ('POST', 'git/commits') not in api.methods()


def test_rest_refuses_to_move_branch_that_advanced(repo, monkeypatch):
    parent, new = _submodule_upgrade(repo)
    changes, tree = sc.changes_and_tree_from_worktree(parent_sha=parent)
    foreign = _git(repo, 'commit-tree', f'{parent}^{{tree}}', '-p', parent, '-m', 'foreign')
    api = _GitRestApi(repo, branch_head=parent, ref_moved_to=foreign)
    with api.patched():
        with pytest.raises(RuntimeError, match='expected'):
            sc.create_signed_commit(
                token='t', repository='o/r', branch='main', expected_head_oid=parent,
                headline='m', changes=changes, expected_tree_oid=tree,
            )
    assert api.refs['main'] == foreign
    assert not any(m == 'PATCH' for m, _ in api.methods())


def test_rest_ref_update_adopts_ambiguously_applied_patch(repo, monkeypatch):
    monkeypatch.setattr(sc.time, 'sleep', lambda *_: None)
    parent, new = _submodule_upgrade(repo)
    changes, tree = sc.changes_and_tree_from_worktree(parent_sha=parent)
    api = _GitRestApi(repo, branch_head=parent)
    # first PATCH is applied but times out, the retry is rejected
    api.patch_responses = ['apply-then-timeout', _http_response(422)]
    with api.patched():
        oid = sc.create_signed_commit(
            token='t', repository='o/r', branch='main', expected_head_oid=parent,
            headline='m', changes=changes, expected_tree_oid=tree, body='details',
        )
    assert api.refs['main'] == oid
    assert _git(repo, 'log', '-1', '--format=%B', oid) == 'm\n\ndetails'


def test_rest_ref_update_rejection_without_prior_failure_raises(repo, monkeypatch):
    parent, new = _submodule_upgrade(repo)
    changes, tree = sc.changes_and_tree_from_worktree(parent_sha=parent)
    api = _GitRestApi(repo, branch_head=parent)
    api.patch_responses = [_http_response(422)]
    with api.patched():
        with pytest.raises(requests.exceptions.HTTPError, match='422'):
            sc.create_signed_commit(
                token='t', repository='o/r', branch='main', expected_head_oid=parent,
                headline='m', changes=changes, expected_tree_oid=tree,
            )
    assert api.refs['main'] == parent


@pytest.mark.parametrize('host,base', [
    (None, 'https://api.github.com/repos/o/r/'),
    ('github.com', 'https://api.github.com/repos/o/r/'),
    ('github.example.org', 'https://github.example.org/api/v3/repos/o/r/'),
])
def test_rest_endpoint_defaults_and_ghes(host, base):
    session = unittest.mock.Mock()
    session.get.side_effect = RuntimeError('stop')
    with _patch_api(session):
        with pytest.raises(RuntimeError, match='stop'):
            sc.create_signed_commit(
                token='t', repository='o/r', branch='main', expected_head_oid='p',
                headline='m', host=host,
                changes=[sc.FileChange(path='base', mode='160000', gitlink_oid='a' * 40)],
            )
    assert session.get.call_args.args[0] == f'{base}git/commits/p'
