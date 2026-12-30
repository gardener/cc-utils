import base64
import copy
import dataclasses
import datetime
import functools
import hashlib
import io
import json
import unittest.mock

import pytest
import requests

import oci.client
import oci.digest
import ocm
import ocm.access
import ocm.sign


CONTENT = b'content bound by the resource digest'
HASH = hashlib.sha256(CONTENT).hexdigest()
DIGEST = f'sha256:{HASH}'


@pytest.fixture
def client():
    client = oci.client.Client()
    client.calls = []
    client.responses = []
    client.content = CONTENT

    def request(**kwargs):
        client.calls.append(kwargs)
        response = requests.Response()
        response.status_code = 200
        response.raw = io.BytesIO(client.content)
        response.headers['Docker-Content-Digest'] = DIGEST
        response.close = unittest.mock.Mock(wraps=response.close)
        client.responses.append(response)
        return response

    with unittest.mock.patch.object(client, '_request', side_effect=request):
        yield client
    client.session.close()


@pytest.fixture
def component():
    return ocm.Component(
        name='example.com/component', version='1.0.0', provider='test',
        repositoryContexts=[ocm.OciOcmRepository(baseUrl='registry.example.com/ocm')],
        resources=[], sources=[], componentReferences=[],
    )


def blob_access(global_access=False):
    return ocm.LocalBlobAccess(
        localReference=DIGEST, size=len(CONTENT),
        globalAccess=ocm.LocalBlobGlobalAccess(
            ref='mirror.example.com/blobs:1', type='ociBlob', digest=DIGEST,
            size=len(CONTENT), mediaType='application/data',
        ) if global_access else None,
    )


def digest_spec(normalisation=ocm.NormalisationAlgorithm.GENERIC_BLOB_DIGEST, value=HASH):
    return ocm.DigestSpec(
        hashAlgorithm='SHA-256', normalisationAlgorithm=normalisation, value=value,
    )


def resource(access=None, digest=None):
    return ocm.Resource(
        name='resource', version='1.0.0', type='blob', relation=ocm.ResourceRelation.LOCAL,
        access=access, digest=digest,
    )


def normalise(component, client, **kwargs):
    return ocm.sign.normalise_component_descriptor(
        component_descriptor=ocm.ComponentDescriptor(meta=ocm.Metadata(), component=component),
        component_descriptor_lookup=lambda identity: None,
        access_to_digest_lookup=functools.partial(
            ocm.access.access_to_digest_lookup, oci_client=client,
        ),
        **kwargs,
    )


@pytest.mark.parametrize('global_access', [False, True])
def test_local_blob_hashes_bytes(client, component, global_access):
    access = blob_access(global_access)
    original = copy.deepcopy(access)
    actual = ocm.access.access_to_digest_lookup(access, client, component=component, chunk_size=3)
    assert actual == digest_spec()
    assert access == original
    assert len(client.calls) == 1
    ref = client.calls[0]['image_reference']
    expected = 'mirror.example.com/blobs:1' if global_access else str(
        component.current_ocm_repo.component_version_oci_ref(component)
    )
    assert str(ref) == expected
    assert client.responses[0].raw.closed


@pytest.mark.parametrize('global_access', [False, True])
def test_local_blob_rejects_lying_registry(client, component, global_access):
    client.content = b'replaced bytes'
    with pytest.raises(oci.digest.DigestMismatchError):
        ocm.access.access_to_digest_lookup(blob_access(global_access), client, component=component)
    assert client.responses[0].raw.closed


def test_local_blob_requires_component_context(client):
    with pytest.raises(ValueError, match='owning component'):
        ocm.access.access_to_digest_lookup(blob_access(), client)
    assert client.calls == []


@pytest.mark.parametrize('as_dict', [False, True])
def test_global_access_must_match_local_digest(client, component, as_dict):
    access = blob_access(True)
    access.globalAccess.digest = 'sha256:' + 'a' * 64
    if as_dict:
        access.globalAccess = dataclasses.asdict(access.globalAccess)
    with pytest.raises(ValueError, match='same content'):
        ocm.access.access_to_digest_lookup(access, client, component=component)
    assert client.calls == []


def test_global_access_dictionary_supported(client, component):
    access = blob_access(True)
    access.globalAccess = dataclasses.asdict(access.globalAccess)
    assert ocm.access.access_to_digest_lookup(access, client, component=component) == digest_spec()


@pytest.mark.parametrize('access_type', ['s3', 'unknown', None])
def test_invalid_global_access_type_rejected(client, component, access_type):
    access = blob_access(True)
    access.globalAccess.type = access_type
    with pytest.raises((ValueError, TypeError)):
        ocm.access.access_to_digest_lookup(access, client, component=component)
    assert client.calls == []


@pytest.mark.parametrize('pinned', [False, True])
def test_oci_manifest_hashes_actual_content(client, pinned):
    access = ocm.OciAccess(imageReference=f'registry.example.com/image@{DIGEST}' if pinned
                           else 'registry.example.com/image:tag')
    with unittest.mock.patch.object(client, 'to_digest_hash', side_effect=AssertionError()):
        assert ocm.access.access_to_digest_lookup(access, client) == digest_spec(
            ocm.NormalisationAlgorithm.OCI_ARTIFACT_DIGEST,
        )
    assert len(client.calls) == 1
    client.responses[0].close.assert_called_once()


def test_oci_blob_supported(client):
    access = ocm.OciBlobAccess(
        imageReference='registry.example.com/image:tag', digest=DIGEST,
        size=len(CONTENT), mediaType='application/data',
    )
    assert ocm.access.access_to_digest_lookup(access, client) == digest_spec()


def test_relative_oci_access_resolved(client, component):
    access = ocm.RelativeOciAccess(reference='images/resource:tag')
    assert ocm.access.access_to_digest_lookup(access, client, component=component) == digest_spec(
        ocm.NormalisationAlgorithm.OCI_ARTIFACT_DIGEST,
    )
    assert str(client.calls[0]['image_reference']) == 'registry.example.com/images/resource:tag'
    with pytest.raises(ValueError, match='owning component'):
        ocm.access.access_to_digest_lookup(access, client)


@pytest.mark.parametrize('access', [ocm.AccessDict(type='unknown/v1', url='https://example.com'),
                                   ocm.HTTPAccess(url='https://example.com'), ocm.Access(), None])
def test_unsupported_access_never_silently_excluded(client, access):
    with pytest.raises(ValueError):
        ocm.access.access_to_digest_lookup(access, client)
    assert client.calls == []


@pytest.mark.parametrize('access', [ocm.S3Access(bucket='bucket', key='key'),
                                   ocm.LegacyS3Access(bucketName='bucket', objectKey='key'),
                                   ocm.S3Access(bucket='bucket', key='key', type='s3/v2')])
def test_s3_content_still_hashed_and_closed(access):
    body = unittest.mock.Mock()
    body.iter_chunks.return_value = iter([CONTENT[:3], CONTENT[3:]])
    client = unittest.mock.Mock()
    client.get_object.return_value = {'Body': body}
    assert ocm.access.access_to_digest_lookup(access, s3_client=client) == digest_spec()
    client.get_object.assert_called_once_with(Bucket='bucket', Key='key')
    body.close.assert_called_once()


def test_local_blob_normalisation_preserves_signed_format(client, component):
    component.resources = [resource(blob_access(), digest_spec())]
    original = copy.deepcopy(component)
    expected = normalise(component, client, verify_digests=False)
    assert normalise(component, client) == expected
    assert component == original
    assert len(client.calls) == 1


@pytest.mark.parametrize('field,value', [
    ('hashAlgorithm', 'SHA-512'), ('normalisationAlgorithm', 'different/v1'), ('value', 'a' * 64),
])
def test_complete_digest_spec_verified(client, component, field, value):
    component.resources = [resource(blob_access(), digest_spec())]
    setattr(component.resources[0].digest, field, value)
    original = copy.deepcopy(component)
    with pytest.raises(ocm.sign.DigestMismatchException):
        normalise(component, client)
    assert component == original


def test_s3_to_local_blob_swap_cannot_echo_signed_digest(client, component):
    original = resource(ocm.S3Access(bucket='bucket', key='key'), digest_spec())
    component.resources = [original]
    signed_form = normalise(component, client, verify_digests=False)
    client.content = b'attacker blob'
    attacker_digest = f'sha256:{hashlib.sha256(client.content).hexdigest()}'
    original.access = ocm.LocalBlobAccess(localReference=attacker_digest)
    assert normalise(component, client, verify_digests=False) == signed_form
    with pytest.raises(ocm.sign.DigestMismatchException):
        normalise(component, client)


@pytest.mark.parametrize('access', [blob_access(), ocm.AccessDict(type='unknown/v1')])
def test_explicitly_excluded_resource_rejected_in_verification(client, component, access):
    component.resources = [resource(access, ocm.ExcludeFromSignatureDigest())]
    with pytest.raises(ValueError, match='excluded'):
        normalise(component, client)
    assert client.calls == []
    # Explicit representation-only normalisation retains the historical signed form.
    normalise(component, client, verify_digests=False)
    assert client.calls == []


def test_custom_lookup_cannot_silently_exclude_resource():
    with pytest.raises(ValueError, match='excluded'):
        ocm.sign.normalise_resource(
            resource(ocm.OciAccess(imageReference='registry.example.com/image:tag')),
            lambda access: ocm.ExcludeFromSignatureDigest(),
        )


@pytest.mark.parametrize('access', [None, ocm.Access()])
def test_digest_without_content_access_cannot_be_verified(client, component, access):
    component.resources = [resource(access, digest_spec())]
    with pytest.raises(ValueError, match='without content access'):
        normalise(component, client)


def test_unknown_access_with_existing_digest_rejected(client, component):
    component.resources = [resource(ocm.AccessDict(type='unknown/v1'), digest_spec())]
    with pytest.raises(ValueError, match='Unsupported access type'):
        normalise(component, client)


def test_missing_resource_digest_calculated(client, component):
    component.resources = [resource(blob_access())]
    normalised = json.dumps(normalise(component, client))
    assert HASH in normalised
    assert component.resources[0].digest is None


def test_recursive_local_blob_resolution_uses_child_repository(client, component):
    child = copy.deepcopy(component)
    child.name = 'example.com/child'
    child.repositoryContexts = [ocm.OciOcmRepository(baseUrl='child.example.com/ocm')]
    child.resources = [resource(blob_access(), digest_spec())]
    child_descriptor = ocm.ComponentDescriptor(meta=ocm.Metadata(), component=child)
    component.componentReferences = [ocm.ComponentReference(
        name='child', componentName=child.name, version=child.version,
    )]
    ocm.sign.normalise_component_descriptor(
        component_descriptor=ocm.ComponentDescriptor(meta=ocm.Metadata(), component=component),
        component_descriptor_lookup=lambda identity: child_descriptor,
        access_to_digest_lookup=functools.partial(
            ocm.access.access_to_digest_lookup, oci_client=client,
        ),
    )
    assert str(client.calls[0]['image_reference']).startswith('child.example.com/ocm/')


def test_single_argument_custom_lookup_still_supported(component):
    component.resources = [resource(blob_access(), digest_spec())]
    lookup = unittest.mock.Mock(return_value=digest_spec())
    ocm.sign.normalise_component(
        component, component_descriptor_lookup=lambda identity: None, access_to_digest_lookup=lookup,
    )
    access = lookup.call_args.args[0]
    assert isinstance(access, ocm.OciBlobAccess)
    assert access.digest == DIGEST


@pytest.mark.parametrize('field,value', [('hashAlgorithm', 'SHA-512'),
                                        ('normalisationAlgorithm', 'different/v1')])
def test_component_reference_digest_metadata_verified(component, field, value):
    child = ocm.ComponentDescriptor(meta=ocm.Metadata(), component=component)
    lookup = lambda access: digest_spec()
    child_hash = ocm.sign.component_descriptor_digest(child, lambda identity: None, lookup)
    reference = ocm.ComponentReference(
        name='child', componentName=component.name, version=component.version,
        digest=digest_spec(ocm.NormalisationAlgorithm.JSON_NORMALISATION, child_hash),
    )
    setattr(reference.digest, field, value)
    with pytest.raises(ocm.sign.DigestMismatchException):
        ocm.sign.normalise_component_reference(reference, lambda identity: child, lookup)


@pytest.mark.parametrize('access_type', ['localBlob', 'LocalBlob', 'localBlob/v1'])
def test_access_dictionary_aliases_supported(client, component, access_type):
    access = ocm.AccessDict(type=access_type, localReference=DIGEST, size=len(CONTENT))
    assert ocm.access.access_to_digest_lookup(access, client, component=component) == digest_spec()


def test_s3_failure_closes_body():
    body = unittest.mock.Mock()

    def chunks(**kwargs):
        yield b'partial'
        raise RuntimeError('download failed')

    body.iter_chunks.side_effect = chunks
    client = unittest.mock.Mock()
    client.get_object.return_value = {'Body': body}
    with pytest.raises(RuntimeError, match='download failed'):
        ocm.access.access_to_digest_lookup(
            ocm.S3Access(bucket='bucket', key='key'), s3_client=client,
        )
    body.close.assert_called_once()


@pytest.fixture
def signing_key_and_certificate(tmp_path):
    import cryptography.x509 as x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.oid.NameOID.COMMON_NAME, 'test signing key')])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(
        key.public_key()
    ).serial_number(x509.random_serial_number()).not_valid_before(
        now - datetime.timedelta(days=1)
    ).not_valid_after(now + datetime.timedelta(days=1)).sign(key, hashes.SHA256())
    certificate_file = tmp_path / 'certificate.pem'
    certificate_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    return key, certificate_file


def signed_descriptor(component, client, key):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, utils

    canonical = json.dumps(normalise(component, client, verify_digests=False), separators=(',', ':'))
    digest = hashlib.sha256(canonical.encode()).digest()
    signature = key.sign(
        digest, padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.MAX_LENGTH),
        utils.Prehashed(hashes.SHA256()),
    )
    signature_pem = (
        '-----BEGIN SIGNATURE-----\nSignature Algorithm: RSASSA-PSS\n\n'
        f'{base64.b64encode(signature).decode()}\n-----END SIGNATURE-----'
    )
    return ocm.ComponentDescriptor(meta=ocm.Metadata(), component=component, signatures=[
        ocm.Signature(
            name='test', digest=digest_spec(ocm.NormalisationAlgorithm.JSON_NORMALISATION,
                                          digest.hex()),
            signature=ocm.SignatureSpec(algorithm='RSASSA-PSS', value=signature_pem,
                                        mediaType='application/vnd.ocm.signature.rsa'),
        ),
    ])


def validate_descriptor(descriptor, client, certificate_file, verify_digests=True):
    import argparse
    import ocm.__main__ as cli

    parsed = argparse.Namespace(
        name=f'{descriptor.component.name}:{descriptor.component.version}',
        ocm_repository='registry.example.com/ocm', docker_cfg=None,
        ca_file=str(certificate_file), validate_digests=verify_digests,
    )
    with (
        unittest.mock.patch.object(cli.oci.client, 'Client', return_value=client),
        unittest.mock.patch.object(cli.oci.auth, 'docker_credentials_lookup', return_value=None),
        unittest.mock.patch.object(
            cli.ocm.retrieve, 'create_default_component_descriptor_lookup',
            return_value=lambda identity: descriptor,
        ),
    ):
        cli.validate(parsed)


def test_valid_signature_and_local_content_remain_compatible(
    component, client, signing_key_and_certificate, capsys,
):
    key, certificate_file = signing_key_and_certificate
    component.resources = [resource(blob_access(), digest_spec())]
    descriptor = signed_descriptor(component, client, key)
    validate_descriptor(descriptor, client, certificate_file)
    assert 'was valid' in capsys.readouterr().out
    assert len(client.calls) == 1


@pytest.mark.parametrize('attack', ['global-pointer', 'access-type-swap', 'unknown-access',
                                  'excluded-resource'])
def test_signature_verification_rejects_unverified_resource_content(
    component, client, signing_key_and_certificate, attack,
):
    key, certificate_file = signing_key_and_certificate
    component.resources = [resource(blob_access(), digest_spec())]
    if attack == 'excluded-resource':
        component.resources[0].digest = ocm.ExcludeFromSignatureDigest()
    descriptor = signed_descriptor(component, client, key)
    signed_resource = descriptor.component.resources[0]
    if attack == 'global-pointer':
        signed_resource.access = blob_access(True)
        client.content = b'attacker content'
    elif attack == 'access-type-swap':
        client.content = b'attacker content'
        signed_resource.access = ocm.LocalBlobAccess(
            localReference=f'sha256:{hashlib.sha256(client.content).hexdigest()}',
        )
    elif attack == 'unknown-access':
        signed_resource.access = ocm.AccessDict(type='future/v1')
    with pytest.raises((ValueError, ocm.sign.DigestMismatchException)):
        validate_descriptor(descriptor, client, certificate_file)


def test_explicit_signature_only_validation_warns(
    component, client, signing_key_and_certificate, capsys,
):
    key, certificate_file = signing_key_and_certificate
    component.resources = [resource(blob_access(), ocm.ExcludeFromSignatureDigest())]
    descriptor = signed_descriptor(component, client, key)
    validate_descriptor(descriptor, client, certificate_file, verify_digests=False)
    captured = capsys.readouterr()
    assert 'was valid' in captured.out
    assert 'not resource content' in captured.err
    assert client.calls == []
