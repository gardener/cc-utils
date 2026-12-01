import git
import os
import pytest
import shlex
import shutil
import subprocess
from unittest.mock import MagicMock

import requests

import gitutil


@pytest.fixture
def git_repo(tmpdir):
    repo = git.Repo.init(tmpdir)

    repo.index.commit('first commit')

    return repo


@pytest.fixture
def git_helper(git_repo):
    return gitutil.GitHelper(
        repo=git_repo,
        git_cfg=None,
    )


def test_index_to_commit(git_helper):
    repo = git_helper.repo
    repo_dir = repo.working_tree_dir

    original_head_commit = repo.head.commit

    commit = git_helper.index_to_commit('empty commit')

    assert commit.message == 'empty commit'

    # index_to_commit should not change index
    assert repo.head.commit == original_head_commit

    new_file = os.path.join(repo_dir, 'new_file.txt')
    with open(new_file, 'w') as f:
        f.write('new_file')

    commit = git_helper.index_to_commit('add new_file')

    # file should be left in working_tree (but not added to index)
    assert os.path.isfile(new_file)
    os.unlink(new_file)

    repo.head.reset(commit, working_tree=True)
    # check "new_file.txt" was actually added to returned commit
    assert os.path.isfile(new_file)
    with open(new_file) as f:
        assert f.read() == 'new_file'

    # add "another" file to initial commit
    another_file = os.path.join(repo_dir, 'another_file')
    with open(another_file, 'w') as f:
        f.write('another_file')

    commit_with_another_file = git_helper.index_to_commit(
        message='add another file',
        parent_commits=(original_head_commit,)
    )

    assert commit_with_another_file.parents == [original_head_commit]

    # try the same, but pass commit-digest
    commit_with_another_file = git_helper.index_to_commit(
        message='add another file',
        parent_commits=(original_head_commit.hexsha,)
    )

    assert commit_with_another_file.parents == [original_head_commit]


@pytest.fixture
def ssh_tmpdir(tmp_path, monkeypatch):
    path = tmp_path / 'ssh files'
    path.mkdir()
    monkeypatch.setattr(gitutil.tempfile, 'tempdir', str(path))
    return path


@pytest.fixture
def github_metadata(monkeypatch):
    # the fetched keys are cached module-wide; reset it so each test observes its own mock and does
    # not serve keys cached by an earlier test (which would mask the mocked failure paths).
    monkeypatch.setattr(gitutil, '_github_ssh_keys_cache', None)
    # default to no token so the request shape is deterministic regardless of the caller's env; the
    # token path is exercised explicitly in test_github_meta_uses_token.
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)
    response = MagicMock()
    response.__enter__.return_value = response
    response.status_code = 200
    response.json.return_value = {
        'ssh_keys': [
            'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA',
        ],
    }
    get = MagicMock(return_value=response)
    monkeypatch.setattr(gitutil.requests, 'get', get)
    return get, response


def ssh_cfg(url='git@github.com:org/repo'):
    return gitutil.GitCfg(repo_url=url, auth='test private key', auth_type=gitutil.AuthType.SSH)


@pytest.mark.parametrize('url, expected', (
    ('git@github.com:org/repo', ('github.com', None)),
    ('github.com:org/repo', ('github.com', None)),
    ('ssh://git@GITHUB.COM:22/org/repo', ('github.com', 22)),
    ('ssh://git@github.com:2222/org/repo', ('github.com', 2222)),
    ('ssh://git@github.com/org/repo', ('github.com', None)),
))
def test_ssh_host(url, expected):
    assert gitutil._ssh_host(url) == expected


@pytest.mark.parametrize('url', ('https://github.com/org/repo', 'ssh:///org/repo', 'github.com'))
def test_invalid_ssh_url(url, ssh_tmpdir):
    with pytest.raises(ValueError):
        gitutil._ssh_auth_env(ssh_cfg(url))
    assert not list(ssh_tmpdir.iterdir())


@pytest.mark.parametrize('port, extra_hostnames', (
    (None, ()),
    (22, ()),
    (2222, ('[github.com]:2222',)),
))
def test_github_published_host_keys(port, extra_hostnames, github_metadata, ssh_tmpdir):
    get, response = github_metadata
    # github serves the same host-keys under several names/ports; an entry is emitted for each so
    # a `~/.ssh/config` rewrite (ssh-over-https) or a non-standard URL port still verifies against
    # the identical key. a non-default port adds a `[github.com]:<port>` entry.
    hostnames = ('github.com', 'ssh.github.com', '[ssh.github.com]:443', *extra_hostnames)
    known_hosts = gitutil._github_com_known_hosts(port)
    try:
        assert known_hosts.closed
        with open(known_hosts.name) as f:
            assert f.read() == ''.join(
                f'{hostname} {key}\n'
                for hostname in hostnames
                for key in response.json.return_value['ssh_keys']
            )
        get.assert_called_once_with(
            'https://api.github.com/meta',
            headers={'Accept': 'application/vnd.github+json'},
            timeout=(5, 30),
            verify=True,
            allow_redirects=False,
        )
        response.raise_for_status.assert_called_once_with()
    finally:
        os.unlink(known_hosts.name)


def test_github_meta_uses_token(github_metadata, ssh_tmpdir, monkeypatch):
    # an optional GITHUB_TOKEN (mounted as a CI secret) must be sent as a Bearer header to raise the
    # /meta rate-limit; without it, no Authorization header is sent (see github_metadata default).
    get, _ = github_metadata
    monkeypatch.setenv('GITHUB_TOKEN', 'secret-token')
    os.unlink(gitutil._github_com_known_hosts().name)
    _, kwargs = get.call_args
    assert kwargs['headers'].get('Authorization') == 'Bearer secret-token'


def test_github_meta_without_token_sends_no_auth(github_metadata, ssh_tmpdir):
    get, _ = github_metadata
    os.unlink(gitutil._github_com_known_hosts().name)
    _, kwargs = get.call_args
    assert 'Authorization' not in kwargs['headers']


@pytest.mark.parametrize('metadata, match', (
    ({}, 'no valid SSH host-keys'),
    ({'ssh_keys': []}, 'no valid SSH host-keys'),
    ({'ssh_keys': 'ssh-rsa AAAA'}, 'no valid SSH host-keys'),
    ({'ssh_keys': [None]}, 'no valid SSH host-keys'),
    ([], 'no valid SSH host-keys'),
    ({'ssh_keys': ['@cert-authority * ssh-rsa AAAA']}, 'malformed SSH host-key'),
    ({'ssh_keys': ['ssh-rsa AAAA\nattacker.example ssh-rsa AAAA']}, 'malformed SSH host-key'),
))
def test_invalid_github_keys_fail_closed(metadata, match, github_metadata, ssh_tmpdir):
    _, response = github_metadata
    response.json.return_value = metadata
    with pytest.raises(RuntimeError, match=match):
        gitutil._ssh_auth_env(ssh_cfg())
    assert not list(ssh_tmpdir.iterdir())


def test_non_standard_port_url_pins_bracketed_host(github_metadata, ssh_tmpdir):
    # a non-standard port is looked up by ssh as `[github.com]:<port>`; the known-hosts file must
    # carry that form or verification fails despite the identical key (gardener/cc-utils#1859).
    env, tmp_id = gitutil._ssh_auth_env(ssh_cfg('ssh://git@github.com:2222/org/repo'))
    try:
        with open(tmp_id.known_hosts_name) as f:
            known_hosts = f.read()
        assert any(
            line.startswith('[github.com]:2222 ') for line in known_hosts.splitlines()
        )
    finally:
        gitutil._cleanup_ssh_auth_env(tmp_id)
    assert not list(ssh_tmpdir.iterdir())


@pytest.mark.parametrize('error', (
    requests.exceptions.SSLError('untrusted certificate'),
    requests.exceptions.Timeout('timed out'),
    requests.exceptions.ConnectionError('unreachable'),
))
def test_github_request_failure_cleans_private_key(error, github_metadata, ssh_tmpdir):
    get, _ = github_metadata
    get.side_effect = error
    with pytest.raises(type(error)):
        gitutil._ssh_auth_env(ssh_cfg())
    assert not list(ssh_tmpdir.iterdir())


def test_github_http_failure(github_metadata, ssh_tmpdir):
    _, response = github_metadata
    response.raise_for_status.side_effect = requests.exceptions.HTTPError('rate limited')
    with pytest.raises(requests.exceptions.HTTPError):
        gitutil._ssh_auth_env(ssh_cfg())
    assert not list(ssh_tmpdir.iterdir())


def test_github_redirect_rejected(github_metadata, ssh_tmpdir):
    _, response = github_metadata
    response.status_code = 302
    with pytest.raises(RuntimeError, match='unexpected GitHub metadata status'):
        gitutil._ssh_auth_env(ssh_cfg())
    response.json.assert_not_called()
    assert not list(ssh_tmpdir.iterdir())


def test_github_invalid_json(github_metadata, ssh_tmpdir):
    _, response = github_metadata
    response.json.side_effect = ValueError('invalid JSON')
    with pytest.raises(ValueError, match='invalid JSON'):
        gitutil._ssh_auth_env(ssh_cfg())
    assert not list(ssh_tmpdir.iterdir())


@pytest.mark.parametrize('url', (
    'git@github.wdf.sap.corp:org/repo',
    'ssh://git@gitlab.example:2222/org/repo',
    'git@github.com.attacker.example:org/repo',
    'git@ssh.github.com:org/repo',
))
def test_other_hosts_keep_ssh_configuration(url, github_metadata, ssh_tmpdir):
    get, _ = github_metadata
    env, tmp_id = gitutil._ssh_auth_env(ssh_cfg(url))
    try:
        argv = shlex.split(env['GIT_SSH_COMMAND'])
        assert 'StrictHostKeyChecking=yes' in argv
        assert 'IdentitiesOnly=yes' in argv
        assert '-F' not in argv
        assert not any('KnownHostsFile=' in arg for arg in argv)
        assert os.stat(tmp_id.name).st_mode & 0o777 == 0o400
        with open(tmp_id.name) as f:
            assert f.read() == 'test private key'
        get.assert_not_called()
    finally:
        gitutil._cleanup_ssh_auth_env(tmp_id)
    gitutil._cleanup_ssh_auth_env(tmp_id) # cleanup is idempotent
    assert not list(ssh_tmpdir.iterdir())


@pytest.mark.skipif(not shutil.which('ssh'), reason='OpenSSH client required')
def test_github_config_preserves_other_hosts(github_metadata, ssh_tmpdir, tmp_path):
    env, tmp_id = gitutil._ssh_auth_env(ssh_cfg())
    try:
        user_config = tmp_path / 'config'
        user_config.write_text('Host *\n  UserKnownHostsFile /custom/known_hosts\n')
        # Use a controlled config instead of reading the developer's SSH configuration.
        with open(tmp_id.ssh_config_name) as f:
            config = f.read()
        config = config.replace('Include ~/.ssh/config', f'Include "{user_config}"')
        config = config.replace('Include /etc/ssh/ssh_config', '')
        with open(tmp_id.ssh_config_name, 'w') as f:
            f.write(config)

        for host, expected in (
            ('github.com', tmp_id.known_hosts_name),
            ('internal.example', '/custom/known_hosts'),
        ):
            result = subprocess.run(
                [*shlex.split(env['GIT_SSH_COMMAND']), '-G', f'git@{host}'],
                capture_output=True,
                text=True,
                check=True,
            )
            options = dict(line.split(' ', 1) for line in result.stdout.splitlines())
            assert options['stricthostkeychecking'] == 'true'
            assert options['userknownhostsfile'] == expected
            if host == 'github.com':
                assert options['globalknownhostsfile'] == '/dev/null'
    finally:
        gitutil._cleanup_ssh_auth_env(tmp_id)
    assert not list(ssh_tmpdir.iterdir())


@pytest.mark.parametrize('url', ('git@github.com:org/repo', 'git@internal.example:org/repo'))
def test_clone_failure_cleans_ssh_files(url, github_metadata, ssh_tmpdir, monkeypatch):
    command = MagicMock()
    command.clone.side_effect = RuntimeError('clone failed')
    monkeypatch.setattr(gitutil.git, 'Git', MagicMock(return_value=command))
    with pytest.raises(RuntimeError, match='clone failed'):
        gitutil.GitHelper.clone_into('/unused', ssh_cfg(url))
    assert not list(ssh_tmpdir.iterdir())


@pytest.mark.parametrize('failure', ('add', 'operation', 'delete'))
def test_authenticated_remote_failure_cleans_ssh_files(
    failure, git_repo, github_metadata, ssh_tmpdir, monkeypatch,
):
    helper = gitutil.GitHelper(repo=git_repo, git_cfg=ssh_cfg())
    if failure == 'add':
        monkeypatch.setattr(gitutil.git.remote.Remote, 'add', MagicMock(
            side_effect=RuntimeError('add failed'),
        ))
    elif failure == 'delete':
        monkeypatch.setattr(git_repo, 'delete_remote', MagicMock(
            side_effect=RuntimeError('delete failed'),
        ))

    with pytest.raises(RuntimeError, match=f'{failure} failed'):
        with helper._authenticated_remote():
            if failure == 'operation':
                raise RuntimeError('operation failed')
    assert not list(ssh_tmpdir.iterdir())


def test_submodule_failure_cleans_ssh_files(git_repo, github_metadata, ssh_tmpdir, monkeypatch):
    helper = gitutil.GitHelper(repo=git_repo, git_cfg=ssh_cfg())
    monkeypatch.setattr(gitutil.git.Git, 'submodule', MagicMock(
        side_effect=RuntimeError('submodule failed'),
    ), raising=False)
    with pytest.raises(RuntimeError, match='submodule failed'):
        helper.submodule_update()
    assert not list(ssh_tmpdir.iterdir())


def test_known_hosts_write_failure_cleans_files(github_metadata, ssh_tmpdir, monkeypatch):
    def fail_write(file, lines):
        file.file.write(next(iter(lines)))
        raise OSError('disk full')

    monkeypatch.setattr(
        gitutil.tempfile._TemporaryFileWrapper, 'writelines', fail_write, raising=False,
    )
    with pytest.raises(OSError, match='disk full'):
        gitutil._ssh_auth_env(ssh_cfg())
    assert not list(ssh_tmpdir.iterdir())


def test_ssh_config_creation_failure_cleans_files(github_metadata, ssh_tmpdir, monkeypatch):
    create_file = gitutil.tempfile.NamedTemporaryFile
    calls = 0

    def fail_config_creation(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise OSError('disk full')
        return create_file(*args, **kwargs)

    monkeypatch.setattr(gitutil.tempfile, 'NamedTemporaryFile', fail_config_creation)
    with pytest.raises(OSError, match='disk full'):
        gitutil._ssh_auth_env(ssh_cfg())
    assert not list(ssh_tmpdir.iterdir())


def test_clone_success_cleans_ssh_files(github_metadata, ssh_tmpdir, tmp_path, monkeypatch):
    target = tmp_path / 'clone'

    # assert the ssh-command is propagated to the clone invocation. clone_into applies it via
    # `custom_environment` on the git.Git instance performing the clone, so we need `self` to read
    # the env back -- a plain MagicMock set on the class drops `self`, so use a wrapper function
    # that records the call into a MagicMock for the assertion below.
    clone = MagicMock()

    def fake_clone(self, *args):
        clone(*args)
        argv = shlex.split(self.environment()['GIT_SSH_COMMAND'])
        assert 'StrictHostKeyChecking=yes' in argv
        assert 'IdentitiesOnly=yes' in argv
        assert os.path.isfile(argv[argv.index('-i') + 1])
        assert os.path.isfile(argv[argv.index('-F') + 1])
        return git.Repo.init(args[-1])

    monkeypatch.setattr(gitutil.git.Git, 'clone', fake_clone, raising=False)
    helper = gitutil.GitHelper.clone_into(str(target), ssh_cfg(), checkout_branch='main')
    assert helper.repo.working_tree_dir == str(target)
    clone.assert_called_once_with(
        '--quiet', '--branch', 'main', '--single-branch', 'git@github.com:org/repo', str(target),
    )
    assert not list(ssh_tmpdir.iterdir())


@pytest.mark.parametrize('operation', ('remote', 'submodule'))
def test_ssh_operation_success_cleans_files(
    operation, git_repo, github_metadata, ssh_tmpdir, monkeypatch,
):
    helper = gitutil.GitHelper(repo=git_repo, git_cfg=ssh_cfg())
    if operation == 'remote':
        with helper._authenticated_remote() as (env, remote):
            assert 'StrictHostKeyChecking=yes' in env['GIT_SSH_COMMAND']
            assert remote.url == helper.git_cfg.repo_url
            assert len(list(ssh_tmpdir.iterdir())) == 3
        assert not git_repo.remotes
    else:
        # assert the ssh-command is in effect *during* the submodule call (it is only set within
        # submodule_update's `custom_environment` scope), mirroring the `remote` branch above.
        def check_ssh_env(*args):
            argv = shlex.split(helper.repo.git.environment()['GIT_SSH_COMMAND'])
            assert 'StrictHostKeyChecking=yes' in argv
            assert 'IdentitiesOnly=yes' in argv
            assert os.path.isfile(argv[argv.index('-i') + 1])
            assert os.path.isfile(argv[argv.index('-F') + 1])
            assert len(list(ssh_tmpdir.iterdir())) == 3

        submodule = MagicMock(side_effect=check_ssh_env)
        monkeypatch.setattr(gitutil.git.Git, 'submodule', submodule, raising=False)
        helper.submodule_update()
        submodule.assert_called_once_with('update')
    assert not list(ssh_tmpdir.iterdir())
