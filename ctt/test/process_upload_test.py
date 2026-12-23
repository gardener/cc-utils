import concurrent.futures
import copy
import hashlib
import json
import threading
import unittest.mock

import pytest
import requests

import ctt.model
import ctt.process_dependencies as pdeps
import oci.client
import oci.digest
import oci.model as om
import ocm


SOURCE = 'source.example.com/image:1.0'
TARGET = 'target.example.com/image:1.0'
MANIFEST = json.dumps({
    'schemaVersion': 2, 'mediaType': om.OCI_MANIFEST_SCHEMA_V2_MIME,
    'config': {'digest': 'sha256:' + 'a' * 64, 'size': 0, 'mediaType': 'application/json'},
    'layers': [],
}).encode()


def digest(content=MANIFEST):
    return f'sha256:{hashlib.sha256(content).hexdigest()}'


@pytest.fixture
def resource():
    source = ocm.Resource(
        name='image', version='1.0', type='ociImage', relation=ocm.ResourceRelation.EXTERNAL,
        access=ocm.OciAccess(imageReference=SOURCE),
    )
    target = copy.deepcopy(source)
    target.access = ocm.OciAccess(imageReference=TARGET)
    return ctt.model.ReplicationResourceElement(
        source=source, target=target, component_id=ocm.ComponentIdentity('example.com/test', '1.0'),
        src_ocm_repo=ocm.OciOcmRepository(baseUrl='source.example.com/components'),
    )


@pytest.fixture
def registry(monkeypatch):
    class Registry:
        source = MANIFEST
        target = MANIFEST
        status = 200
        header_digest = 'sha256:' + 'f' * 64
        calls = []
        responses = {}

    state = Registry()
    client = oci.client.Client()

    def request(image_reference, **kwargs):
        ref = str(image_reference)
        state.calls.append(ref)
        response = requests.Response()
        response.headers['Content-Type'] = om.OCI_MANIFEST_SCHEMA_V2_MIME
        response.headers['Docker-Content-Digest'] = state.header_digest
        if ref in state.responses:
            response._content, response.status_code = state.responses[ref]
        elif ref.startswith('source.example.com/'):
            response.status_code = 200
            response._content = state.source
        else:
            response.status_code = state.status
            response._content = state.target
        response._content_consumed = True
        if kwargs.get('raise_for_status', True):
            response.raise_for_status()
        return response

    monkeypatch.setattr(client, '_request', request)
    monkeypatch.setattr(client, 'head_manifest', unittest.mock.Mock(
        side_effect=AssertionError('digest headers must not be trusted'),
    ))
    state.client = client
    try:
        yield state
    finally:
        client.session.close()


@pytest.fixture
def filter_image(monkeypatch, resource):
    mock = unittest.mock.Mock(return_value=(None, str(resource.tgt_ref), MANIFEST))
    monkeypatch.setattr(pdeps.ctt.oci_util, 'filter_image', mock)
    return mock


@pytest.mark.parametrize('header', [None, digest(), 'sha256:' + 'f' * 64])
def test_identical_target_reused_from_bytes(resource, registry, filter_image, header):
    registry.header_digest = header
    # A stale planning hint must not supply the trusted digest either.
    resource.digest = 'sha256:' + 'f' * 64
    assert pdeps.process_upload_request(resource, registry.client) == digest()
    filter_image.assert_not_called()
    assert registry.calls == [TARGET, SOURCE]


@pytest.mark.parametrize('header', [None, digest(), 'sha256:' + 'f' * 64])
def test_preplanted_target_rejected(resource, registry, filter_image, header):
    registry.target = MANIFEST.replace(b'"size": 0', b'"size": 1')
    registry.header_digest = header
    with pytest.raises(oci.digest.DigestMismatchError) as error:
        pdeps.process_upload_request(resource, registry.client)
    assert error.value.expected_digest == digest()
    assert error.value.actual_digest == digest(registry.target)
    filter_image.assert_not_called()
    assert resource.source.digest is None
    assert resource.target.digest is None


@pytest.mark.parametrize('status', [401, 403, 429, 500, 503])
def test_target_probe_errors_abort(resource, registry, filter_image, status):
    registry.status = status
    with pytest.raises(requests.HTTPError):
        pdeps.process_upload_request(resource, registry.client)
    filter_image.assert_not_called()


def test_missing_target_replicated(resource, registry, filter_image):
    registry.status = 404
    assert pdeps.process_upload_request(resource, registry.client) == digest()
    filter_image.assert_called_once()
    assert registry.calls == [TARGET]


@pytest.mark.parametrize('hash_algorithm', ['SHA-256', 'SHA-512'])
def test_source_descriptor_digest_checked(resource, registry, filter_image, hash_algorithm):
    algorithm = {'SHA-256': 'sha256', 'SHA-512': 'sha512'}[hash_algorithm]
    resource.source.digest = ocm.DigestSpec(
        hashAlgorithm=hash_algorithm,
        normalisationAlgorithm=ocm.NormalisationAlgorithm.OCI_ARTIFACT_DIGEST,
        value=hashlib.new(algorithm, MANIFEST).hexdigest(),
    )
    assert pdeps.process_upload_request(resource, registry.client) == digest()
    registry.source = registry.target = MANIFEST.replace(b'"size": 0', b'"size": 1')
    with pytest.raises(oci.digest.DigestMismatchError):
        pdeps.process_upload_request(resource, registry.client)
    filter_image.assert_not_called()


def test_digest_pinned_source_still_verified(resource, registry, filter_image):
    resource.source.access.imageReference = f'source.example.com/image@{digest()}'
    registry.source = MANIFEST.replace(b'"size": 0', b'"size": 1')
    with pytest.raises(oci.digest.DigestMismatchError):
        pdeps.process_upload_request(resource, registry.client)
    filter_image.assert_not_called()


@pytest.mark.parametrize('transformation', [
    'remove_files', 'remove_file_globs', 'strip_manifest_attributes', 'append_files',
    'platform_filter', 'inject_ocm_coordinates_into_oci_manifests', 'normalise',
])
def test_transformed_images_replicated_instead_of_trusting_target(
    resource, registry, filter_image, transformation,
):
    options = {}
    if transformation == 'platform_filter':
        options[transformation] = lambda platform: True
    elif transformation == 'inject_ocm_coordinates_into_oci_manifests':
        options[transformation] = True
    elif transformation == 'normalise':
        options['replication_mode'] = pdeps.oci.ReplicationMode.NORMALISE_TO_MULTIARCH
    else:
        setattr(resource, transformation, ['test'])
    registry.target = b'preplanted image'
    assert pdeps.process_upload_request(resource, registry.client, **options) == digest()
    filter_image.assert_called_once()
    assert registry.calls == []


def test_legacy_image_is_not_skipped(resource, registry, filter_image):
    registry.source = registry.target = b'{"schemaVersion":1}'
    assert pdeps.process_upload_request(resource, registry.client) == digest()
    filter_image.assert_called_once()


def test_dry_run_does_not_access_registry(resource, registry, filter_image):
    resource.digest = digest()
    assert pdeps.process_upload_request(
        resource, registry.client, processing_mode=pdeps.ProcessingMode.DRY_RUN,
    ) == 'sha256:<dummy-digest>'
    assert registry.calls == []
    filter_image.assert_not_called()


def test_completed_upload_does_not_cache_target_only_digest(resource, registry, filter_image):
    registry.status = 404
    assert pdeps.process_upload_request(resource, registry.client) == digest()
    registry.status = 200
    registry.source = MANIFEST.replace(b'"size": 0', b'"size": 1')
    with pytest.raises(oci.digest.DigestMismatchError):
        pdeps.process_upload_request(resource, registry.client)
    filter_image.assert_called_once()


def test_failure_releases_shared_target_lock(resource, registry, filter_image):
    registry.status = 404
    filter_image.side_effect = [RuntimeError('upload failed'), (None, TARGET, MANIFEST)]
    with pytest.raises(RuntimeError, match='upload failed'):
        pdeps.process_upload_request(resource, registry.client)
    # A subsequent job must not wait forever on an unset completion event.
    assert pdeps.process_upload_request(resource, registry.client) == digest()


def test_shared_target_jobs_are_serialized(resource, registry, filter_image):
    registry.status = 404
    entered = threading.Event()
    release = threading.Event()
    active = 0
    maximum = 0

    def upload(**kwargs):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        entered.set()
        assert release.wait(timeout=5)
        active -= 1
        return None, TARGET, MANIFEST

    filter_image.side_effect = upload
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(pdeps.process_upload_request, resource, registry.client)
        assert entered.wait(timeout=5)
        second = executor.submit(pdeps.process_upload_request, resource, registry.client)
        release.set()
        assert first.result(timeout=5) == digest()
        assert second.result(timeout=5) == digest()
    assert maximum == 1


def test_pipeline_does_not_trust_existing_target_header(resource, registry):
    component = ocm.Component(
        name=resource.component_id.name, version=resource.component_id.version,
        provider='test', sources=[], resources=[resource.source], componentReferences=[],
        repositoryContexts=[resource.src_ocm_repo],
    )
    pipeline = pdeps.processing_pipeline({
        'name': 'test', 'filter': {'type': 'MatchAllFilter'},
        'target': {'type': 'RegistriesTarget', 'kwargs': {'registries': ['target.example.com']}},
        'upload': {'type': 'RepositoryUploader', 'kwargs': {'repository': 'image'}},
    })
    result = pipeline.process(component, resource.source, ['target.example.com'], registry.client)
    assert result is not None
    assert result.digest is None
    assert registry.calls == []


def plan(resource):
    descriptor = ocm.ComponentDescriptor(
        meta=ocm.Metadata(),
        component=ocm.Component(
            name=resource.component_id.name, version=resource.component_id.version,
            provider='test', sources=[], resources=[resource.source], componentReferences=[],
            repositoryContexts=[resource.src_ocm_repo],
        ),
    )
    step = ctt.model.ReplicationPlanStep(
        target_ocm_repository='target.example.com/components', resources=(resource,),
        components=(ctt.model.ReplicationComponentElement(
            source=descriptor, target=copy.deepcopy(descriptor),
        ),),
    )
    return descriptor, step


def test_preplanted_target_cannot_be_written_into_descriptor(
    resource, registry, filter_image, monkeypatch,
):
    resource.source.digest = ocm.DigestSpec(
        hashAlgorithm='SHA-256',
        normalisationAlgorithm=ocm.NormalisationAlgorithm.OCI_ARTIFACT_DIGEST,
        value=digest().removeprefix('sha256:'),
    )
    resource.target.digest = copy.deepcopy(resource.source.digest)
    registry.target = MANIFEST.replace(b'"size": 0', b'"size": 1')
    # The attack can claim the expected header digest; the content must still be rejected.
    registry.header_digest = digest()
    descriptor, step = plan(resource)
    publisher = unittest.mock.Mock()
    monkeypatch.setattr(
        pdeps.ctt.replicate, 'replicate_oci_artifact_with_patched_component_descriptor', publisher,
    )
    with pytest.raises(oci.digest.DigestMismatchError):
        list(pdeps.process_replication_plan_step(
            step, descriptor, registry.client, lambda *args, **kwargs: None,
            skip_cd_validation=True, max_workers=1,
        ))
    publisher.assert_not_called()
    filter_image.assert_not_called()
    assert resource.target.digest.value == digest().removeprefix('sha256:')


@pytest.mark.parametrize('existing', ['matching', 'different', 'missing'])
def test_extra_tag_skip_depends_on_bytes(resource, registry, filter_image, monkeypatch, existing):
    resource.extra_tags = ['extra']
    descriptor, step = plan(resource)
    digest_ref = f'target.example.com/image@{digest()}'
    extra_ref = 'target.example.com/image:extra'
    registry.responses[digest_ref] = (MANIFEST, 200)
    registry.responses[extra_ref] = (
        (MANIFEST, 200) if existing == 'matching'
        else (b'preplanted extra tag', 200) if existing == 'different'
        else (b'', 404)
    )
    registry.header_digest = digest()
    put_manifest = unittest.mock.Mock()
    monkeypatch.setattr(registry.client, 'put_manifest', put_manifest)
    list(pdeps.process_replication_plan_step(
        step, descriptor, registry.client, lambda *args, **kwargs: None,
        skip_component_upload=lambda component: True, skip_cd_validation=True, max_workers=1,
    ))
    if existing == 'matching':
        put_manifest.assert_not_called()
    else:
        put_manifest.assert_called_once_with(image_reference=extra_ref, manifest=MANIFEST)


def test_distinct_targets_can_upload_in_parallel(resource, registry, filter_image):
    registry.status = 404
    other = copy.deepcopy(resource)
    other.target.access.imageReference = 'target.example.com/other:1.0'
    both_entered = threading.Barrier(2)

    def upload(**kwargs):
        both_entered.wait(timeout=5)
        return None, str(kwargs['target_ref']), MANIFEST

    filter_image.side_effect = upload
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        jobs = [
            executor.submit(pdeps.process_upload_request, r, registry.client)
            for r in (resource, other)
        ]
        assert [job.result(timeout=5) for job in jobs] == [digest(), digest()]
