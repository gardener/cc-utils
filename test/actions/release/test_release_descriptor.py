import hashlib
import importlib.util
import pathlib
import subprocess
import sys

import pytest
import yaml

import ocm


ROOT = pathlib.Path(__file__).resolve().parents[3]
ACTION_PATH = ROOT / '.github/actions/release'
spec = importlib.util.spec_from_file_location(
    'release_descriptor', ACTION_PATH / 'release_descriptor.py',
)
release_descriptor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release_descriptor)

RELEASE_COMMIT = 'a' * 40
OCM_REPO = 'example.com/ocm'


def blob_digest(content: bytes) -> str:
    return f'sha256:{hashlib.sha256(content).hexdigest()}'


def descriptor_dict(
    commit: str=RELEASE_COMMIT,
    blobs: tuple[bytes, ...]=(),
) -> dict:
    return {
        'meta': {'schemaVersion': 'v2'},
        'component': {
            'name': 'example.com/project', 'version': '1.2.3', 'provider': 'internal',
            'repositoryContexts': [{'type': 'OCIRegistry', 'baseUrl': OCM_REPO}],
            'componentReferences': [],
            'sources': [{
                'name': 'source', 'version': '1.2.3', 'type': 'git',
                'access': {
                    'type': 'github', 'repoUrl': 'github.com/example/project',
                    'ref': 'refs/tags/1.2.3', 'commit': commit,
                },
            }],
            'resources': [{
                'name': f'blob-{index}', 'version': '1.2.3', 'type': 'application/data',
                'relation': 'local',
                'access': {
                    'type': 'localBlob/v1', 'localReference': blob_digest(content),
                    'size': len(content), 'mediaType': 'application/data',
                },
            } for index, content in enumerate(blobs)],
        },
    }


def descriptor(**kwargs) -> ocm.ComponentDescriptor:
    return ocm.ComponentDescriptor.from_dict(descriptor_dict(**kwargs))


class Response:
    def __init__(self, content: bytes):
        self.content = content

    def iter_content(self, chunk_size: int):
        for offset in range(0, len(self.content), chunk_size):
            yield self.content[offset:offset + chunk_size]


class FakeOciClient:
    def __init__(self, blobs: dict[str, bytes]=None):
        self.blobs = blobs or {}
        self.fetched = []

    def blob(self, image_reference: str, digest: str) -> Response:
        self.fetched.append((image_reference, digest))
        return Response(self.blobs[digest])


@pytest.fixture
def published(monkeypatch):
    holder = {'descriptor': None, 'lookups': []}

    def lookup(component_id, ocm_repos, oci_client, absent_ok):
        assert absent_ok is True
        holder['lookups'].append((component_id, tuple(ocm_repos)))
        return holder['descriptor']

    monkeypatch.setattr(release_descriptor.ocm.retrieve, 'component_descriptor_from_oci', lookup)
    return holder


def test_nothing_published_means_upload(published, tmp_path):
    client = FakeOciClient()
    assert release_descriptor.reuse_published_descriptor(
        component_descriptor=descriptor(),
        release_commit=RELEASE_COMMIT,
        blobs_dir=str(tmp_path),
        oci_client=client,
    ) is None
    (component_id, ocm_repos), = published['lookups']
    assert component_id == ocm.ComponentIdentity(name='example.com/project', version='1.2.3')
    assert [repo.baseUrl for repo in ocm_repos] == [OCM_REPO]
    assert not client.fetched


def test_descriptor_of_same_release_is_reused_and_missing_blobs_fetched(published, tmp_path):
    present, missing = b'present blob', b'blob only in registry'
    (tmp_path / blob_digest(present)).write_bytes(present)
    published['descriptor'] = descriptor(blobs=(present, missing))
    client = FakeOciClient({blob_digest(missing): missing})

    result = release_descriptor.reuse_published_descriptor(
        component_descriptor=descriptor(blobs=(b'rebuilt blob',)),
        release_commit=RELEASE_COMMIT,
        blobs_dir=str(tmp_path),
        oci_client=client,
    )

    assert result is published['descriptor']
    assert client.fetched == [(
        f'{OCM_REPO}/component-descriptors/example.com/project:1.2.3', blob_digest(missing),
    )]
    assert (tmp_path / blob_digest(missing)).read_bytes() == missing


def test_descriptor_of_other_commit_is_rejected(published, tmp_path):
    published['descriptor'] = descriptor(commit='b' * 40)
    with pytest.raises(ValueError, match='already published for commit'):
        release_descriptor.reuse_published_descriptor(
            component_descriptor=descriptor(),
            release_commit=RELEASE_COMMIT,
            blobs_dir=str(tmp_path),
            oci_client=FakeOciClient(),
        )


def test_fetched_blob_with_wrong_digest_is_rejected(published, tmp_path):
    expected = b'published blob'
    published['descriptor'] = descriptor(blobs=(expected,))
    client = FakeOciClient({blob_digest(expected): b'tampered blob'})
    with pytest.raises(ValueError, match='has digest'):
        release_descriptor.reuse_published_descriptor(
            component_descriptor=descriptor(),
            release_commit=RELEASE_COMMIT,
            blobs_dir=str(tmp_path),
            oci_client=client,
        )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('reused', (True, False))
def test_main_replaces_local_descriptor_only_when_reused(published, tmp_path, monkeypatch, reused):
    local = tmp_path / 'component-descriptor.yaml'
    local.write_text(yaml.safe_dump(descriptor_dict(blobs=(b'local',))))
    original = local.read_text()
    if reused:
        published['descriptor'] = descriptor(blobs=())
    output = tmp_path / 'output'
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    monkeypatch.setattr(release_descriptor.oci.auth, 'docker_credentials_lookup', lambda: None)
    monkeypatch.setattr(
        sys, 'argv', [
            'release_descriptor.py', '--component-descriptor', str(local),
            '--blobs-dir', str(tmp_path / 'blobs'), '--release-commit', RELEASE_COMMIT,
        ],
    )

    release_descriptor.main()

    assert output.read_text() == f'reused={"true" if reused else "false"}\n'
    written = yaml.safe_load(local.read_text())
    if reused:
        assert written['component']['resources'] == []
    else:
        assert local.read_text() == original


def test_action_reuses_descriptor_only_on_retries():
    steps = yaml.safe_load((ACTION_PATH / 'action.yaml').read_text())['runs']['steps']
    names = [step.get('name') for step in steps]
    by_name = {step.get('name'): step for step in steps}

    reuse = by_name['reuse-published-component-descriptor']
    assert reuse['if'] == (
        "${{ steps.existing-release-commit.outputs.digest != '' "
        "&& inputs.on-existing-component-descriptor == 'fail' }}"
    )
    assert 'release_descriptor.py' in reuse['run']
    assert by_name['publish OCM Component-Descriptor']['if'] == (
        "${{ steps.published-descriptor.outputs.reused != 'true' }}"
    )
    assert 'if' not in by_name['archive OCM Component-Descriptor']
    assert (
        names.index('push tag-ref')
        < names.index('reuse-published-component-descriptor')
        < names.index('publish OCM Component-Descriptor')
        < names.index('archive OCM Component-Descriptor')
        < names.index('upload OCM Component-Descriptor as artifact')
    )


def test_github_release_step_survives_retries():
    steps = yaml.safe_load((ACTION_PATH / 'action.yaml').read_text())['runs']['steps']
    script = next(step for step in steps if step.get('name') == 'create github-release')['run']
    # an already published (sealed) release is left alone
    assert 'repository.release_from_tag(release_tag_name)' in script
    # the draft keeps its draft-name until it is published, so further retries find it
    edits = script.split('gh_release.edit(')[1:]
    assert 'name=draft_tag_name' in edits[0]
    assert 'draft=False' in edits[-1] and 'name=release_tag_name' in edits[-1]


def test_release_descriptor_script_runs_standalone(tmp_path):
    # the action calls the script directly, so its imports must resolve with cc-utils installed
    result = subprocess.run(
        (sys.executable, str(ACTION_PATH / 'release_descriptor.py'), '--help'),
        capture_output=True, text=True, cwd=tmp_path, env={'PYTHONPATH': str(ROOT)},
    )
    assert result.returncode == 0, result.stderr
