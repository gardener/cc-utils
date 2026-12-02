# SPDX-FileCopyrightText: Contributors to the Gardener project
#
# SPDX-License-Identifier: Apache-2.0


import contextlib
import dataclasses
import enum
import functools
import json
import logging
import os
import re
import shlex
import tempfile
import threading
import time
import urllib.parse

import git
import git.objects.util
import git.remote
import requests

from ci.util import random_str

logger = logging.getLogger(__name__)


class AuthType(enum.StrEnum):
    '''
    SSH: credentials for use via SSH (typically a RSA-key w/ no explicit username)
    HTTP_TOKEN: API-Token as understood by GitHub
    PRESET: assume existing .git/config contains needed cfg
    '''
    SSH = 'ssh'
    HTTP_TOKEN = 'http-token'
    PRESET = 'preset'


@dataclasses.dataclass(kw_only=True)
class GitCfg:
    '''
    Configuration for interacting w/ a git-repository. This class intentionally leaves it to caller
    whether or not to specify any values. If no values are set, this will tell `GitHelper` to
    assume underlying git-repository's `.git/config` (or effective git-config) was already
    adequately prepared. If values _are_ passed, they will be used transiently (i.e. .git/config
    will not be altered) (with the notable exception of usage in context of clone_into).

    For obvious reasons, GitHelper.clone_into will fail if repo_url is not present.

    It is left to the user to ensure repo_url matches the auth_type (e.g. if auth_type is SSH,
    repo_url *must* have ssh-scheme)

    repo_url: if set, use as remote. Note: auth_type needs to match url-schema
    user_name: if set, use as user.name
    user_email: if set user as user.email
    auth: if set, use for interactions w/ remote
    auth_type: type of auth

    SSH host-keys are checked strictly. github.com keys are obtained from its HTTPS metadata API;
    other hosts require trusted keys in the caller's SSH known-hosts configuration.
    '''
    repo_url: str | None = None
    user_name: str | None = None
    user_email: str | None = None
    auth: str | None = None
    auth_type: AuthType = AuthType.PRESET


def _ssh_host(repo_url: str) -> tuple[str, int | None]:
    '''
    parses the ssh-host (and port, if explicitly given) from the given repo-url, which may either
    be of scp-like shorthand form (`git@host:org/repo`) or an explicit ssh-url
    (`ssh://git@host[:port]/org/repo`). the scp-like form cannot carry a port, so port is None there.
    '''
    if '://' in repo_url:
        parsed = urllib.parse.urlparse(repo_url)
        host = parsed.hostname if parsed.scheme == 'ssh' else None
        port = parsed.port if host else None
    else:
        # scp-like shorthand: [user@]host:path -- require a non-empty host and path
        host, separator, path = repo_url.rsplit('@', 1)[-1].partition(':')
        host = host if separator and path else None
        port = None

    if not host:
        raise ValueError(f'not an SSH repository URL: {repo_url}')
    return host, port


_github_ssh_keys_lock = threading.Lock()
# cached github.com ssh host-keys. the keys change rarely; caching avoids hitting `/meta` once per
# git-operation (unauthenticated limit: 60 req/h per source-IP), which matters on shared-IP runners.
_github_ssh_keys_cache: tuple[float, list[str]] | None = None
_GITHUB_SSH_KEYS_TTL = 3600  # seconds

# a single known-hosts key-entry: `<key-type> <base64-key>` (no host-prefix, no trailing comment),
# which is the shape `/meta`'s `ssh_keys` entries have.
_SSH_HOST_KEY_PATTERN = re.compile(
    r'(?:ssh-rsa|ssh-ed25519|ecdsa-sha2-nistp(?:256|384|521)) [A-Za-z0-9+/]+={0,2}'
)


def _fetch_github_ssh_keys() -> list[str]:
    '''
    fetches and validates github.com's published SSH host-keys over certificate-verified HTTPS.
    results are cached in-process for _GITHUB_SSH_KEYS_TTL seconds (see _github_ssh_keys_cache).
    API failures are fatal: never fall back to scanning or accepting unverified keys.
    '''
    global _github_ssh_keys_cache

    with _github_ssh_keys_lock:
        if _github_ssh_keys_cache is not None:
            expiry, cached_keys = _github_ssh_keys_cache
            if time.monotonic() < expiry:
                return cached_keys

        headers = {'Accept': 'application/vnd.github+json'}
        # /meta works unauthenticated, but the unauthenticated limit is 60 req/h per source-IP
        # (shared across everything behind a runner's egress IP). an optional token -- mounted into
        # GITHUB_TOKEN as CI secrets conventionally are -- raises this to 5000 req/h. the token
        # only affects rate-limiting here, not the returned keys, so it stays optional and its
        # absence is fine.
        if token := os.environ.get('GITHUB_TOKEN'):
            headers['Authorization'] = f'Bearer {token}'

        with requests.get(
            'https://api.github.com/meta',
            headers=headers,
            timeout=(5, 30),
            verify=True,
            allow_redirects=False,
        ) as response:
            response.raise_for_status()
            if response.status_code != 200:
                raise RuntimeError(f'unexpected GitHub metadata status: {response.status_code}')
            metadata = response.json()

        # validate the structure: `ssh_keys` must be a non-empty list of strings ...
        keys = metadata.get('ssh_keys') if isinstance(metadata, dict) else None
        if not isinstance(keys, list) or not keys or not all(
            isinstance(key, str) for key in keys
        ):
            raise RuntimeError('GitHub metadata contains no valid SSH host-keys')

        # ... and the content: every entry must look like a `<type> <base64>` host-key.
        if not all(_SSH_HOST_KEY_PATTERN.fullmatch(key) for key in keys):
            raise RuntimeError('GitHub metadata contains a malformed SSH host-key')

        _github_ssh_keys_cache = (time.monotonic() + _GITHUB_SSH_KEYS_TTL, keys)
        return keys


def _github_com_known_hosts(port: int | None = None) -> tempfile._TemporaryFileWrapper:
    '''
    writes github.com's published SSH keys (see _fetch_github_ssh_keys) into a temporary file.
    '''
    keys = _fetch_github_ssh_keys()

    # github serves the same host-keys under several names/ports, and a user's ~/.ssh/config may
    # rewrite `github.com` to e.g. `ssh.github.com:443` (ssh-over-https). ssh looks up known-hosts
    # by the *resolved* host (and port, as `[host]:port` when non-default), so emit an entry for
    # every form the connection may use -- otherwise a rewritten config or a non-standard port
    # would fail verification despite the identical key.
    hostnames = ['github.com', 'ssh.github.com', '[ssh.github.com]:443']
    if port is not None and port != 22:
        hostnames.append(f'[github.com]:{port}')

    known_hosts = tempfile.NamedTemporaryFile(mode='w', delete=False) # noqa; callers must unlink
    try:
        with known_hosts:
            known_hosts.writelines(
                f'{hostname} {key}\n' for hostname in hostnames for key in keys
            )
    except BaseException:
        os.unlink(known_hosts.name)
        raise
    return known_hosts


def _github_com_ssh_config(known_hosts_name: str) -> tempfile._TemporaryFileWrapper:
    '''
    writes an ssh-config that verifies github.com against the given known-hosts file, while leaving
    all other hosts to the caller's existing ssh-/known-hosts configuration (which is still
    honoured via the `Include`s -- relevant e.g. for submodules on other hosts).
    '''
    ssh_config = tempfile.NamedTemporaryFile(mode='w', delete=False) # noqa; callers must unlink
    try:
        with ssh_config:
            ssh_config.write(
                'Host github.com\n'
                f'  UserKnownHostsFile {json.dumps(known_hosts_name)}\n'
                '  GlobalKnownHostsFile /dev/null\n'
                'Host *\n'
                '  Include ~/.ssh/config\n'
                '  Include /etc/ssh/ssh_config\n'
            )
    except BaseException:
        os.unlink(ssh_config.name)
        raise
    return ssh_config


def _ssh_auth_env(git_cfg: GitCfg):
    credentials = git_cfg.auth
    logger.debug(f'using github-credentials with {git_cfg.user_name=}')

    tmp_id = tempfile.NamedTemporaryFile(mode='w', delete=False) # noqa; callers must unlink
    try:
        with tmp_id:
            tmp_id.write(credentials)
            tmp_id.flush()
            os.chmod(tmp_id.name, 0o400)

        host, port = _ssh_host(git_cfg.repo_url)
        argv = ['ssh', '-i', tmp_id.name, '-o', 'StrictHostKeyChecking=yes',
                '-o', 'IdentitiesOnly=yes']

        # github.com's host-keys are pinned from its HTTPS metadata-API; all other hosts rely on
        # the environment's existing (trusted) known-hosts configuration.
        if host.lower() == 'github.com':
            known_hosts = _github_com_known_hosts(port)
            tmp_id.known_hosts_name = known_hosts.name
            ssh_config = _github_com_ssh_config(known_hosts_name=known_hosts.name)
            tmp_id.ssh_config_name = ssh_config.name
            argv += ['-F', ssh_config.name]

        cmd_env = os.environ.copy()
        cmd_env['GIT_SSH_COMMAND'] = shlex.join(argv)
    except BaseException:
        _cleanup_ssh_auth_env(tmp_id)
        raise
    return (cmd_env, tmp_id)


def _cleanup_ssh_auth_env(tmp_id):
    '''
    removes the private-key, known-hosts, and SSH-config tempfiles created by _ssh_auth_env.
    safe to call after partial setup or more than once.
    '''
    tmp_id.close()
    for path in (
        tmp_id.name,
        getattr(tmp_id, 'known_hosts_name', None),
        getattr(tmp_id, 'ssh_config_name', None),
    ):
        if path is None:
            continue
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


class GitHelper:
    def __init__(
        self,
        repo,
        git_cfg: GitCfg,
    ):
        if repo is None:
            raise ValueError(repo)
        if isinstance(repo, str):
            repo = git.Repo(repo)
        if not isinstance(repo, git.Repo):
            raise ValueError(repo)

        self.repo = repo
        self.git_cfg = git_cfg

    @staticmethod
    def clone_into(
        target_directory: str,
        git_cfg: GitCfg,
        checkout_branch: str = None,
    ) -> 'GitHelper':
        if not git_cfg.repo_url:
            raise ValueError('repo-url must not be None')

        auth_type = git_cfg.auth_type
        if auth_type is AuthType.SSH:
            url = git_cfg.repo_url
        elif auth_type is AuthType.HTTP_TOKEN:
            url = _url_with_credentials(git_cfg)
        elif auth_type is AuthType.PRESET:
            url = git_cfg.repo_url
        else:
            raise NotImplementedError

        args = ['--quiet']
        if checkout_branch is not None:
            args += ['--branch', checkout_branch, '--single-branch']
        args += [url, target_directory]

        tmp_id = None
        try:
            repo = git.Git()
            if auth_type is AuthType.SSH:
                cmd_env, tmp_id = _ssh_auth_env(git_cfg=git_cfg)
                with repo.custom_environment(**cmd_env):
                    repo.clone(*args)
            else:
                repo.clone(*args)
        finally:
            if tmp_id is not None:
                _cleanup_ssh_auth_env(tmp_id)

        return GitHelper(
            repo=git.Repo(target_directory),
            git_cfg=git_cfg,
        )

    def _changed_file_paths(self):
        lines = git.cmd.Git(self.repo.working_tree_dir).status('--porcelain=1', '-z').split('\x00')
        # output of git status --porcelain=1 and -z is guaranteed to not change in the future
        return [line[3:] for line in lines if line]

    @contextlib.contextmanager
    def _authenticated_remote(self):
        auth_type = self.git_cfg.auth_type

        cmd_env = os.environ.copy()
        if auth_type is AuthType.SSH:
            url = self.git_cfg.repo_url
            cmd_env, tmp_id = _ssh_auth_env(git_cfg=self.git_cfg)
        elif auth_type is AuthType.HTTP_TOKEN:
            url = _url_with_credentials(
                git_cfg=self.git_cfg,
            )
        elif auth_type is AuthType.PRESET:
            cmd_env = os.environ.copy()
            if (user := self.git_cfg.user_name):
                if not 'GIT_AUTHOR_NAME' in cmd_env:
                    cmd_env['GIT_AUTHOR_NAME'] = user
                if not 'GIT_COMMITTER_NAME' in cmd_env:
                    cmd_env['GIT_COMMITTER_NAME'] = user
            if (email := self.git_cfg.user_email):
                if not 'GIT_AUTHOR_EMAIL' in cmd_env:
                    cmd_env['GIT_AUTHOR_EMAIL'] = email
                if not 'GIT_COMMITTER_EMAIL' in cmd_env:
                    cmd_env['GIT_COMMITTER_EMAIL'] = email
            yield cmd_env, self.repo.remotes[0]
            return
        else:
            raise NotImplementedError

        if (user := self.git_cfg.user_name):
            cmd_env['GIT_AUTHOR_NAME'] = user
            cmd_env['GIT_COMMITTER_NAME'] = user
        if (email := self.git_cfg.user_email):
            cmd_env['GIT_AUTHOR_EMAIL'] = email
            cmd_env['GIT_COMMITTER_EMAIL'] = email

        remote = None
        try:
            remote = git.remote.Remote.add(
                repo=self.repo,
                name=random_str(),
                url=url,
            )
            logger.debug(f'authenticated {remote.name=} using {auth_type=}')
            yield (cmd_env, remote)
        finally:
            try:
                if remote is not None:
                    self.repo.delete_remote(remote)
            finally:
                if auth_type is AuthType.SSH:
                    _cleanup_ssh_auth_env(tmp_id)

    def submodule_update(self):
        auth_type = self.git_cfg.auth_type
        tmp_id = None
        if auth_type is AuthType.SSH:
            cmd_env, tmp_id = _ssh_auth_env(git_cfg=self.git_cfg)
        else:
            cmd_env = {}

        try:
            with self.repo.git.custom_environment(**cmd_env):
                # avoid GitPython's submodule implementation due to bugs and lack of maintenance as
                # recommended by maintainers:
                # https://github.com/gitpython-developers/GitPython/discussions/1536
                self.repo.git.submodule('update')
        finally:
            if tmp_id is not None:
                _cleanup_ssh_auth_env(tmp_id)

    def _actor(self):
        if not (git_cfg := self.git_cfg):
            return None

        if (user := git_cfg.user_name) and (email := git_cfg.user_email):
            return git.Actor(user, email)

        return None

    def index_to_commit(self, message, parent_commits=None) -> git.Commit:
        '''moves all diffs from worktree to a new commit without modifying branches.
        The worktree remains unchanged after the method returns.

        @param parent_commits: optional iterable of parent commits; head is used if absent
        @return the git.Commit object representing the newly created commit
        '''
        if not parent_commits:
            parent_commits = [self.repo.head.commit]
        else:
            def to_commit(commit: git.Commit | str):
                if isinstance(commit, git.Commit):
                    return commit
                elif isinstance(commit, str):
                    return self.repo.commit(commit)
                else:
                    raise ValueError(commit)
            parent_commits = [to_commit(commit) for commit in parent_commits]

        # add all changes
        git.cmd.Git(self.repo.working_tree_dir).add('.')
        tree = self.repo.index.write_tree()

        if (actor := self._actor()):
            create_commit = functools.partial(
                git.Commit.create_from_tree,
                author=actor,
                committer=actor,
            )
        else:
            create_commit = git.Commit.create_from_tree

        commit = create_commit(
            repo=self.repo,
            tree=tree,
            parent_commits=parent_commits,
            message=message
        )
        self.repo.index.reset()
        return commit

    def add_and_commit(self, message):
        '''
        adds changed and new files (`git add .`) and creates a commit, potentially updating the
        current branch (`git commit`). If a git_cfg is present, author and committer are set.

        see `index_to_commit` for an alternative implementation that will leave less side-effects
        in the underlying git repository and worktree.
        '''
        self.repo.git.add(self.repo.working_tree_dir)

        actor = self._actor()
        return self.repo.index.commit(
            message=message,
            author=actor,
            committer=actor,
        )

    def push(self, from_ref, to_ref):
        with self._authenticated_remote() as (cmd_env, remote):
            with remote.repo.git.custom_environment(**cmd_env):
                results = remote.push(':'.join((from_ref, to_ref)))
                if not results:
                    return # according to remote.push's documentation, empty results indicate
                    # an error. however, the documentation seems to be wrong
                if len(results) > 1:
                    raise NotImplementedError('more than one result (do not know how to handle')

                push_info: git.remote.PushInfo = results[0]
                if push_info.flags & push_info.ERROR:
                    raise RuntimeError('git-push failed (see stderr output)')

    def rebase(self, commit_ish: str):
        git_cfg = self.git_cfg
        cmd_env = os.environ.copy()
        if (username := git_cfg.user_name):
            cmd_env["GIT_AUTHOR_NAME"] = username
            cmd_env['GIT_COMMITTER_NAME'] = username
        if (email := git_cfg.user_email):
            cmd_env["GIT_AUTHOR_EMAIL"] = email
            cmd_env['GIT_COMMITTER_EMAIL'] = email

        with self.repo.git.custom_environment(**cmd_env):
            self.repo.git.rebase('--quiet', commit_ish)

    def add_note(self, body: str, commit: str):
        with self._authenticated_remote() as (cmd_env, remote):
            with remote.repo.git.custom_environment(**cmd_env):
                remote.repo.git.notes('add', '-f', '-m', body, commit.hexsha)

    def fetch_head(self, ref: str):
        with self._authenticated_remote() as (cmd_env, remote):
            with remote.repo.git.custom_environment(**cmd_env):
                fetch_result = remote.fetch(ref)[0]
                return fetch_result.commit

    def fetch_tags(self):
        with self._authenticated_remote() as (cmd_env, remote):
            with remote.repo.git.custom_environment(**cmd_env):
                remote.fetch(tags=True, recurse_submodules='no')

    @property
    def repo_path(self) -> str | None:
        return self.repo.working_tree_dir


def _url_with_credentials(
    git_cfg: GitCfg,
):
    if git_cfg.auth_type is AuthType.PRESET:
        return git_cfg.repo_url
    elif git_cfg.auth_type is AuthType.SSH:
        raise ValueError('auth-url cannot be created for auth-type SSH')
    elif git_cfg.auth_type is AuthType.HTTP_TOKEN:
        pass # ok to proceed
    else:
        raise ValueError(f'not implemented: {git_cfg.auth_type=}')

    base_url = urllib.parse.urlparse(git_cfg.repo_url)
    scheme = base_url.scheme
    if not scheme:
        if git_cfg.auth_type is AuthType.SSH:
            scheme = 'ssh'
        elif git_cfg.auth_type is AuthType.HTTP_TOKEN:
            scheme = 'https'
        else:
            logger.warning(f'{git_cfg.repo_url=} does not contain a scheme')

    user, secret = git_cfg.auth
    credentials_str = f'{user}:{secret}'

    url = f'{scheme}://{credentials_str}@{base_url.netloc}{base_url.path}'
    return url
