# SPDX-FileCopyrightText: Contributors to the Gardener project
#
# SPDX-License-Identifier: Apache-2.0

import os
import subprocess
import sys

import pytest

sys.path.insert(
    0,
    os.path.abspath(
        os.path.join(os.path.dirname(__file__), '..', '..', '..', '.github', 'actions',
                     'pin-actions-and-workflows')
    ),
)

import pin


def _git(path, *args):
    return subprocess.run(
        ('git', '-C', str(path), *args), check=True, capture_output=True, text=True,
    ).stdout.strip()


def _write(repo, rel, text):
    abspath = os.path.join(str(repo), rel)
    os.makedirs(os.path.dirname(abspath), exist_ok=True)
    with open(abspath, 'w') as f:
        f.write(text)


def _init_repo(tmp_path):
    path = str(tmp_path)
    _git(path, 'init', '-q')
    _git(path, 'config', 'user.email', 't@example.org')
    _git(path, 'config', 'user.name', 'tester')
    _git(path, 'config', 'commit.gpgsign', 'false')
    _git(path, 'remote', 'add', 'origin', 'git@github.com:myorg/myrepo.git')
    return path


# leaf action (no internal deps) + a workflow depending on it via @master
_LEAF = '''\
name: leaf
runs:
  using: composite
  steps:
    - run: echo leaf
'''

_PARENT = '''\
name: parent
on: push
jobs:
  j:
    runs-on: ubuntu-latest
    steps:
      - uses: myorg/myrepo/.github/actions/leaf@master
'''


@pytest.fixture
def tmp_repo(tmp_path):
    path = _init_repo(tmp_path)
    _write(path, '.github/actions/leaf/action.yaml', _LEAF)
    _write(path, '.github/workflows/parent.yaml', _PARENT)
    _git(path, 'add', '-A')
    _git(path, 'commit', '-qm', 'init')
    return path


@pytest.fixture
def tmp_repo_already_pinned(tmp_path):
    # parent already references leaf by a SHA -> nothing to rewrite
    path = _init_repo(tmp_path)
    _write(path, '.github/actions/leaf/action.yaml', _LEAF)
    _git(path, 'add', '-A')
    _git(path, 'commit', '-qm', 'init')
    head = _git(path, 'rev-parse', 'HEAD')
    pinned_parent = _PARENT.replace('@master', f'@{head}')
    _write(path, '.github/workflows/parent.yaml', pinned_parent)
    _git(path, 'add', '-A')
    _git(path, 'commit', '-qm', 'add pinned parent')
    return path


def test_chain_uses_previous_signed_oid_as_parent(tmp_repo, monkeypatch):
    own_digest = _git(tmp_repo, 'rev-parse', 'HEAD')
    calls = []

    def fake_sign(**kw):
        calls.append(kw)
        return f'oid{len(calls)}'

    monkeypatch.setattr(pin.sign_pin_commit, 'sign_file_commit', fake_sign)
    monkeypatch.setattr(pin, '_create_signing_branch', lambda **kw: 'sign-xyz')
    monkeypatch.setattr(pin, '_delete_signing_branch', lambda **kw: None)

    pin.create_pinned_branch(
        repo_root=tmp_repo, own_ref='HEAD',
        own_org='myorg', own_repo='myrepo', token='t', host='github.com',
    )

    assert len(calls) >= 1
    assert calls[0]['expected_head_oid'] == own_digest
    # each subsequent commit builds on the previously returned signed oid (oid1, oid2, ...)
    for i, call in enumerate(calls[1:], start=1):
        assert call['expected_head_oid'] == f'oid{i}'


def test_host_derived_from_env_when_not_given(tmp_repo, monkeypatch):
    # host=None must be resolved from the environment (GHE support), not left as None
    # (which would send createCommitOnBranch to api.github.com).
    calls = []
    monkeypatch.setattr(pin.sign_pin_commit, 'sign_file_commit',
                        lambda **kw: calls.append(kw) or f'oid{len(calls)}')
    monkeypatch.setattr(pin, '_create_signing_branch', lambda **kw: 'sign-xyz')
    monkeypatch.setattr(pin, '_delete_signing_branch', lambda **kw: None)
    monkeypatch.setenv('GITHUB_SERVER_URL', 'https://github.tools.sap')
    monkeypatch.setenv('GITHUB_REPOSITORY', 'gardener/cc-utils')

    pin.create_pinned_branch(
        repo_root=tmp_repo, own_ref='HEAD',
        own_org='myorg', own_repo='myrepo', token='t',  # host NOT passed
    )
    assert calls, 'expected at least one signed commit'
    assert all(c['host'] == 'github.tools.sap' for c in calls)


def test_signing_branch_cleaned_up_on_commit_failure(tmp_repo, monkeypatch):
    # if sign_file_commit raises mid-chain, the already-created signing branch must be deleted.
    deleted = []
    monkeypatch.setattr(pin, '_create_signing_branch', lambda **kw: 'sign-leak')
    monkeypatch.setattr(pin, '_delete_signing_branch',
                        lambda *, repo, branch: deleted.append(branch))

    def boom(**kw):
        raise RuntimeError('createCommitOnBranch failed mid-chain')

    monkeypatch.setattr(pin.sign_pin_commit, 'sign_file_commit', boom)

    with pytest.raises(RuntimeError):
        pin.create_pinned_branch(
            repo_root=tmp_repo, own_ref='HEAD',
            own_org='myorg', own_repo='myrepo', token='t', host='github.com',
        )
    assert deleted == ['sign-leak']


def test_empty_run_no_signing_branch(tmp_repo_already_pinned, monkeypatch):
    called = []
    monkeypatch.setattr(pin, '_create_signing_branch',
                        lambda **kw: called.append('branch') or 'b')
    monkeypatch.setattr(pin.sign_pin_commit, 'sign_file_commit',
                        lambda **kw: called.append('sign') or 'x')

    pin.create_pinned_branch(
        repo_root=tmp_repo_already_pinned, own_ref='HEAD',
        own_org='myorg', own_repo='myrepo', token='t',
    )
    assert called == []  # nothing to rewrite -> no branch, no signing


# --- create_pinned_branch returns the pinned tip (so a downstream job can tag it); None on no-op ---

def test_returns_tip_on_success(tmp_repo, monkeypatch):
    # the tip is the last signed oid in the chain (what the target branch is moved to)
    calls = []
    monkeypatch.setattr(pin.sign_pin_commit, 'sign_file_commit',
                        lambda **kw: calls.append(kw) or f'oid{len(calls)}')
    monkeypatch.setattr(pin, '_create_signing_branch', lambda **kw: 'sign-xyz')
    monkeypatch.setattr(pin, '_delete_signing_branch', lambda **kw: None)

    tip = pin.create_pinned_branch(
        repo_root=tmp_repo, own_ref='HEAD',
        own_org='myorg', own_repo='myrepo', token='t', host='github.com',
    )
    assert tip == f'oid{len(calls)}'  # last signed oid


def test_returns_none_on_noop(tmp_repo_already_pinned, monkeypatch):
    monkeypatch.setattr(pin, '_create_signing_branch', lambda **kw: 'b')
    monkeypatch.setattr(pin.sign_pin_commit, 'sign_file_commit', lambda **kw: 'x')

    tip = pin.create_pinned_branch(
        repo_root=tmp_repo_already_pinned, own_ref='HEAD',
        own_org='myorg', own_repo='myrepo', token='t',
    )
    assert tip is None


# --- main() exposes the tip via $GITHUB_OUTPUT (the pin-tip step-output), nothing on a no-op ---

def test_main_writes_pin_tip_to_github_output(tmp_path, monkeypatch):
    output_file = tmp_path / 'gh_output'
    output_file.write_text('')
    monkeypatch.setenv('GITHUB_OUTPUT', str(output_file))
    monkeypatch.setattr(pin, 'create_pinned_branch', lambda **kw: 'tipsha')
    monkeypatch.setattr(pin, 'parse_args', lambda argv=None: _args_ns())

    pin.main([])

    assert output_file.read_text() == 'pin-tip=tipsha\n'


def test_main_writes_nothing_on_noop(tmp_path, monkeypatch):
    output_file = tmp_path / 'gh_output'
    output_file.write_text('')
    monkeypatch.setenv('GITHUB_OUTPUT', str(output_file))
    monkeypatch.setattr(pin, 'create_pinned_branch', lambda **kw: None)
    monkeypatch.setattr(pin, 'parse_args', lambda argv=None: _args_ns())

    pin.main([])

    assert output_file.read_text() == ''


def _args_ns():
    import argparse
    return argparse.Namespace(
        repo_root='.', own_ref='master', own_org=None,
        own_repo=None, token='t', host=None, bundle_dir=None, verbose=False,
    )
