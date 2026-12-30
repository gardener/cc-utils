import copy
import importlib.util
import json
import pathlib
import typing
import unittest.mock

import pytest
import requests
import yaml


ROOT = pathlib.Path(__file__).resolve().parents[3]
POLICY_PATH = ROOT / '.github/actions/authorize-release/policy.py'
spec = importlib.util.spec_from_file_location('release_authorization_policy', POLICY_PATH)
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)


def workflow(
    name: str,
) -> dict[str, typing.Any]:
    return yaml.safe_load((ROOT / '.github/workflows' / name).read_text())


@pytest.fixture
def settings() -> dict[str, typing.Any]:
    return dict(
        event_name='workflow_dispatch', ref='refs/heads/master', ref_type='branch',
        default_branch='master',
        environment={
            'protection_rules': [{
                'type': 'required_reviewers', 'prevent_self_review': True,
                'reviewers': [{'type': 'Team', 'reviewer': {'id': 123}}],
            }],
            'deployment_branch_policy': {'custom_branch_policies': True},
        },
        branch_policies={
            'total_count': 1, 'branch_policies': [{'name': 'master', 'type': 'branch'}],
        },
    )


def test_valid_release_policy(
    settings: dict[str, typing.Any],
) -> None:
    policy.validate_policy(**settings)


@pytest.mark.parametrize('ref,ref_type', [
    ('refs/heads/scratch', 'branch'), ('refs/heads/master-evil', 'branch'),
    ('refs/tags/master', 'tag'), ('refs/tags/1.2.3', 'tag'), ('refs/pull/1/merge', 'branch'),
    ('', ''),
])
def test_non_default_refs_denied(
    settings: dict[str, typing.Any],
    ref: str,
    ref_type: str,
) -> None:
    settings.update(ref=ref, ref_type=ref_type)
    with pytest.raises(ValueError, match='default branch'):
        policy.validate_policy(**settings)


@pytest.mark.parametrize('event', ['push', 'pull_request', 'pull_request_target', 'schedule', ''])
def test_non_dispatch_events_denied(
    settings: dict[str, typing.Any],
    event: str,
) -> None:
    settings['event_name'] = event
    with pytest.raises(ValueError, match='manual dispatch'):
        policy.validate_policy(**settings)


def test_default_branch_is_not_hardcoded(
    settings: dict[str, typing.Any],
) -> None:
    settings.update(default_branch='main', ref='refs/heads/main')
    settings['branch_policies']['branch_policies'][0]['name'] = 'main'
    policy.validate_policy(**settings)


@pytest.mark.parametrize('change', ['missing-reviewers', 'self-review', 'no-rules', 'no-policy'])
def test_unprotected_environment_denied(
    settings: dict[str, typing.Any],
    change: str,
) -> None:
    environment = settings['environment']
    if change == 'missing-reviewers':
        environment['protection_rules'][0]['reviewers'] = []
    elif change == 'self-review':
        environment['protection_rules'][0]['prevent_self_review'] = False
    elif change == 'no-rules':
        environment['protection_rules'] = []
    else:
        environment['deployment_branch_policy'] = None
    with pytest.raises(ValueError):
        policy.validate_policy(**settings)


@pytest.mark.parametrize('rules', [
    [], [{'name': '*', 'type': 'branch'}], [{'name': 'master', 'type': 'tag'}],
    [{'name': 'master'}], [{'name': 'release-*', 'type': 'branch'}],
    [{'name': 'master', 'type': 'branch'}, {'name': 'scratch', 'type': 'branch'}],
])
def test_broad_branch_policies_denied(
    settings: dict[str, typing.Any],
    rules: list[dict[str, str]],
) -> None:
    settings['branch_policies'] = {'total_count': len(rules), 'branch_policies': rules}
    with pytest.raises(ValueError, match='only the default branch'):
        policy.validate_policy(**settings)


def test_incomplete_branch_policy_response_denied(
    settings: dict[str, typing.Any],
) -> None:
    settings['branch_policies']['total_count'] = 101
    with pytest.raises(ValueError):
        policy.validate_policy(**settings)


@pytest.fixture
def api(
    settings: dict[str, typing.Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> unittest.mock.Mock:
    event = tmp_path / 'event.json'
    event.write_text(json.dumps({'repository': {'full_name': 'gardener/cc-utils'}}))
    env = dict(
        GITHUB_EVENT_PATH=str(event), GITHUB_REPOSITORY='gardener/cc-utils',
        GITHUB_API_URL='https://api.github.com', GH_TOKEN='fake-token',
        GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_REF='refs/heads/master',
        GITHUB_REF_TYPE='branch',
    )
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    responses = [
        {'default_branch': settings['default_branch']},
        settings['environment'], settings['branch_policies'],
    ]
    mock = unittest.mock.Mock(side_effect=[http_response(r) for r in responses])
    monkeypatch.setattr(policy.requests, 'get', mock)
    return mock


def http_response(
    data: dict[str, typing.Any],
    status: int=200,
) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.url = 'https://api.github.com'
    response._content = json.dumps(data).encode()
    response._content_consumed = True
    return response


def test_main_reads_current_policy(
    api: unittest.mock.Mock,
) -> None:
    policy.main()
    assert api.call_count == 3
    assert [call.args[0] for call in api.call_args_list] == [
        'https://api.github.com/repos/gardener/cc-utils/',
        'https://api.github.com/repos/gardener/cc-utils/environments/release',
        'https://api.github.com/repos/gardener/cc-utils/environments/release/'
        'deployment-branch-policies?per_page=100',
    ]
    for call in api.call_args_list:
        assert call.kwargs['timeout'] == 30
        assert call.kwargs['headers'] == {
            'Authorization': 'Bearer fake-token',
            'Accept': 'application/vnd.github+json',
        }


@pytest.mark.parametrize('status', [401, 403, 404, 429, 500])
def test_api_failure_aborts_authorization(
    api: unittest.mock.Mock,
    status: int,
) -> None:
    api.side_effect = None
    api.return_value = http_response({'message': 'error'}, status=status)
    with pytest.raises(requests.HTTPError):
        policy.main()


@pytest.mark.parametrize('error', [requests.Timeout, requests.ConnectionError])
def test_connection_failure_aborts_authorization(
    api: unittest.mock.Mock,
    error: type[requests.RequestException],
) -> None:
    api.side_effect = error('connection failed')
    with pytest.raises(error):
        policy.main()


@pytest.mark.parametrize('url', ['http://api.github.com', 'file:///etc/passwd',
                               'ftp://example.com', 'https:///missing-host'])
def test_non_https_api_url_rejected(
    api: unittest.mock.Mock,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
) -> None:
    monkeypatch.setenv('GITHUB_API_URL', url)
    with pytest.raises(ValueError, match='HTTPS'):
        policy.main()
    api.assert_not_called()


@pytest.mark.parametrize('entry', ['release-cc-utils.yaml', 'release-ocm.yaml'])
def test_release_builds_depend_on_authorization(
    entry: str,
) -> None:
    definition = workflow(entry)
    jobs = definition['jobs']
    assert jobs['authorize']['uses'] == './.github/workflows/authorize-release.yaml'
    assert jobs['build']['needs'] == 'authorize'
    assert jobs['build']['with']['github-environment'] == 'release'
    assert jobs['release-to-github-and-bump']['with']['github-environment'] == 'release'
    assert definition['concurrency']['group'] == 'release-${{ github.repository }}'
    assert definition['concurrency']['cancel-in-progress'] is False
    # Every publishing job must transitively depend on successful authorization.

    def depends_on_authorize(
        name: str,
    ) -> bool:
        needs = jobs[name].get('needs', [])
        if isinstance(needs, str):
            needs = [needs]
        return 'authorize' in needs or any(depends_on_authorize(n) for n in needs)
    for name in jobs:
        if name != 'authorize':
            assert depends_on_authorize(name), name


def test_gate_precedes_tokens_and_uses_protected_environment() -> None:
    job = workflow('authorize-release.yaml')['jobs']['authorize']
    assert "github.event_name == 'workflow_dispatch'" in job['if']
    assert "github.ref_type == 'branch'" in job['if']
    assert 'github.event.repository.default_branch' in job['if']
    assert job['environment'] == 'release'
    assert job['permissions'] == {'actions': 'read', 'contents': 'read'}


def test_cc_utils_signing_and_pypi_jobs_use_release_environment() -> None:
    jobs = workflow('release-cc-utils.yaml')['jobs']
    assert jobs['sign-release-commit']['environment'] == 'release'
    assert jobs['pypi']['environment'] == 'release'
    assert jobs['pin']['with']['github-environment'] == 'release'


def test_release_environment_propagates_to_credential_jobs() -> None:
    build = workflow('build-and-test.yaml')['jobs']
    assert build['prepare']['with']['github-environment'] == '${{ inputs.github-environment }}'
    assert build['package']['environment'] == "${{ inputs.github-environment || 'build' }}"
    build = workflow('build-ocm.yaml')['jobs']
    for name in ('prepare', 'build-ocm-oci-image'):
        assert build[name]['with']['github-environment'] == '${{ inputs.github-environment }}'
    for name in ('build-bundle', 'pin'):
        assert workflow('pin-actions-and-workflows.yaml')['jobs'][name]['environment'] == (
            "${{ inputs.github-environment || '' }}"
        )
    for name in ('preprocess', 'build-images', 'collect-images'):
        assert workflow('oci-ocm.yaml')['jobs'][name]['environment'] == (
            '${{ inputs.github-environment }}'
        )


def test_unprotected_live_configuration_is_rejected(
    settings: dict[str, typing.Any],
) -> None:
    # A named environment alone does not provide protection.
    unprotected = copy.deepcopy(settings)
    unprotected['environment'] = {'protection_rules': [], 'deployment_branch_policy': None}
    with pytest.raises(ValueError):
        policy.validate_policy(**unprotected)
