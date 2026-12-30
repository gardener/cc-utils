import importlib.util
import io
import pathlib
import subprocess
import sys
import typing
import unittest.mock

import pytest
import requests
import yaml


ROOT = pathlib.Path(__file__).resolve().parents[3]
ACTION_PATH = ROOT / '.github/actions/release'
sys.path.insert(0, str(ACTION_PATH))
spec = importlib.util.spec_from_file_location('release_tag_creation', ACTION_PATH / 'release_tag.py')
release_tag = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release_tag)


def git(
    path: pathlib.Path,
    *args: str,
) -> str:
    return subprocess.check_output(['git', '-C', str(path), *args], text=True).strip()


@pytest.fixture
def repo(
    tmp_path: pathlib.Path,
) -> pathlib.Path:
    git(tmp_path, 'init', '-q')
    git(tmp_path, 'config', 'user.name', 'tester')
    git(tmp_path, 'config', 'user.email', 'tester@example.org')
    git(tmp_path, 'config', 'commit.gpgsign', 'false')
    (tmp_path / 'VERSION').write_text('1.0.0')
    git(tmp_path, 'add', 'VERSION')
    git(tmp_path, 'commit', '-qm', 'release')
    return tmp_path


@pytest.fixture
def api(
    repo: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> unittest.mock.Mock:
    def request(
        url: str,
        **kwargs: typing.Any,
    ) -> requests.Response:
        payload = kwargs['json']
        result = subprocess.run(
            ['git', '-C', str(repo), 'update-ref', payload['ref'], payload['sha'], ''],
            capture_output=True,
        )
        response = requests.Response()
        response.status_code = 201 if result.returncode == 0 else 422
        response.raw = io.BytesIO()
        response.json = lambda: {'ref': payload['ref'], 'object': {'sha': payload['sha']}}
        return response

    monkeypatch.chdir(repo)
    mock = unittest.mock.Mock(side_effect=request)
    monkeypatch.setattr(release_tag.requests, 'post', mock)
    return mock


def create_tag(
    commit: str='HEAD',
) -> None:
    release_tag.create_release_tag(
        tag_ref='refs/tags/1.0.0',
        commit=commit,
        repository='example/project',
        token='fake-token',
        api_url='https://api.github.com',
    )


def test_tag_creation_is_create_only_even_for_same_commit(
    repo: pathlib.Path,
    api: unittest.mock.Mock,
) -> None:
    create_tag()
    published = git(repo, 'rev-parse', 'refs/tags/1.0.0')
    with pytest.raises(requests.HTTPError):
        create_tag()
    assert git(repo, 'rev-parse', 'refs/tags/1.0.0') == published
    assert api.call_args.kwargs['timeout'] == 30


def test_losing_release_does_not_move_tag(
    repo: pathlib.Path,
    api: unittest.mock.Mock,
) -> None:
    create_tag()
    published = git(repo, 'rev-parse', 'HEAD')
    (repo / 'VERSION').write_text('different build')
    git(repo, 'commit', '-qam', 'another release')
    with pytest.raises(requests.HTTPError):
        create_tag()
    assert git(repo, 'rev-parse', 'refs/tags/1.0.0') == published


@pytest.mark.parametrize('tag', ['refs/heads/main', 'not-a-tag', 'refs/tags/invalid tag'])
def test_invalid_tag_rejected_before_api_call(
    repo: pathlib.Path,
    api: unittest.mock.Mock,
    tag: str,
) -> None:
    with pytest.raises((ValueError, subprocess.CalledProcessError)):
        release_tag.create_release_tag(
            tag_ref=tag,
            commit='HEAD',
            repository='example/project',
            token='fake',
            api_url='https://api.github.com',
        )
    api.assert_not_called()


@pytest.mark.parametrize('status', [403, 422, 500])
def test_api_errors_abort_before_publication(
    repo: pathlib.Path,
    api: unittest.mock.Mock,
    status: int,
) -> None:
    response = requests.Response()
    response.status_code = status
    response._content_consumed = True
    api.side_effect = None
    api.return_value = response
    with pytest.raises(requests.HTTPError):
        create_tag()
    assert not git(repo, 'for-each-ref', 'refs/tags/')


@pytest.mark.parametrize('mismatch', ['status', 'ref', 'sha', 'missing-object'])
def test_unexpected_success_response_is_rejected(
    repo: pathlib.Path,
    api: unittest.mock.Mock,
    mismatch: str,
) -> None:
    response = requests.Response()
    response.status_code = 200 if mismatch == 'status' else 201
    response._content_consumed = True
    result = {'ref': 'refs/tags/1.0.0', 'object': {'sha': git(repo, 'rev-parse', 'HEAD')}}
    if mismatch == 'ref':
        result['ref'] = 'refs/tags/other'
    elif mismatch == 'sha':
        result['object']['sha'] = 'a' * 40
    elif mismatch == 'missing-object':
        result.pop('object')
    response.json = lambda: result
    api.side_effect = None
    api.return_value = response
    with pytest.raises(ValueError, match='unexpected response'):
        create_tag()


@pytest.mark.parametrize('error', [requests.Timeout, requests.ConnectionError])
def test_transport_failure_aborts_tag_creation(
    repo: pathlib.Path,
    api: unittest.mock.Mock,
    error: type[requests.RequestException],
) -> None:
    api.side_effect = error('request failed')
    with pytest.raises(error):
        create_tag()
    assert not git(repo, 'for-each-ref', 'refs/tags/')


def test_descriptor_publication_follows_tag_creation() -> None:
    action = yaml.safe_load((ACTION_PATH / 'action.yaml').read_text())
    names = [step.get('name') for step in action['runs']['steps']]
    assert names.index('patch-descriptor-main-source-commit') < names.index('push tag-ref')
    assert names.index('push tag-ref') < names.index('publish OCM Component-Descriptor')
    tag_step = next(step for step in action['runs']['steps'] if step.get('name') == 'push tag-ref')
    assert tag_step['if'] == "${{ steps.existing-release-commit.outputs.digest == '' }}"
    assert 'release_tag.py' in tag_step['run']


def test_release_concurrency_groups_do_not_conflict() -> None:
    def workflow(
        name: str,
    ) -> dict[str, typing.Any]:
        return yaml.safe_load((ROOT / '.github/workflows' / name).read_text())

    publication = workflow('release.yaml')['jobs']['release-and-bump']['concurrency']
    assert publication['cancel-in-progress'] is False
    assert publication['group'] == (
        'publish-release-${{ github.repository }}-${{ github.ref }}-'
        '${{ inputs.github-tag-template }}'
    )
    for name in ('release-cc-utils.yaml', 'release-ocm.yaml'):
        outer = workflow(name)['concurrency']
        assert outer['cancel-in-progress'] is False
        assert outer['group'] == 'release-${{ github.repository }}'
        assert outer['group'] != publication['group']
