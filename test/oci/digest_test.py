# SPDX-FileCopyrightText: Contributors to the Gardener project
# SPDX-License-Identifier: Apache-2.0

import asyncio
import hashlib
import http.server
import io
import json
import threading
import unittest.mock

import pytest
import requests

import oci.client
import oci.digest
import oci.model as om


CONTENT = b'{"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json",' \
    b'"config":{"digest":"sha256:abc","size":0,"mediaType":"application/json"},"layers":[]}'
IMAGE = 'registry.example.com/repo'


def digest(content=CONTENT, algorithm='sha256'):
    return f'{algorithm}:{hashlib.new(algorithm, content).hexdigest()}'


@pytest.fixture(params=[False, True], ids=['sync', 'async'])
def async_client(request):
    return request.param


@pytest.fixture
def registry():
    class Registry:
        body = CONTENT
        status = 200
        extra_length = 0
        requests = 0

    state = Registry()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.respond()

        def do_HEAD(self):
            self.respond(head=True)

        def respond(self, head=False):
            state.requests += 1
            self.send_response(state.status)
            self.send_header('Content-Type', om.OCI_MANIFEST_SCHEMA_V2_MIME)
            self.send_header('Content-Length', str(len(state.body) + state.extra_length))
            # Deliberately claim the expected digest even when serving incorrect bytes.
            self.send_header('Docker-Content-Digest', digest())
            self.end_headers()
            if not head:
                self.wfile.write(state.body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(
        target=lambda: server.serve_forever(poll_interval=0.01), daemon=True,
    )
    thread.start()
    state.url = f'http://127.0.0.1:{server.server_port}/content'
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def run_client(async_client, registry, scenario):
    async def run():
        if async_client:
            aiohttp = pytest.importorskip('aiohttp')
            from oci import client_async
            async with aiohttp.ClientSession() as session:
                client = client_async.Client(session=session)

                async def request(method='GET', raise_for_status=True, **kwargs):
                    response = await session.request(method, registry.url)
                    if raise_for_status:
                        response.raise_for_status()
                    return response

                with unittest.mock.patch.object(client, '_request', side_effect=request):
                    await scenario(client)
        else:
            client = oci.client.Client()

            def request(method='GET', stream=False, raise_for_status=True, **kwargs):
                response = requests.request(method, registry.url, stream=stream)
                if raise_for_status:
                    response.raise_for_status()
                return response

            try:
                with unittest.mock.patch.object(client, '_request', side_effect=request):
                    await scenario(client)
            finally:
                client.session.close()

    asyncio.run(run())


async def call(client, method, **kwargs):
    result = getattr(client, method)(**kwargs)
    if asyncio.iscoroutine(result):
        return await result
    return result


@pytest.mark.parametrize('algorithm', ['sha256', 'sha512'])
@pytest.mark.parametrize('mixed', [False, True])
def test_manifest_digest_verified(async_client, registry, algorithm, mixed):
    async def scenario(client):
        ref = f'{IMAGE}{":tag" if mixed else ""}@{digest(algorithm=algorithm)}'
        response = await call(client, 'manifest_raw', image_reference=ref)
        try:
            if async_client:
                assert await response.read() == CONTENT
                assert await response.json() == json.loads(CONTENT)
            else:
                assert response.content == CONTENT
                assert response.json() == json.loads(CONTENT)
        finally:
            response.close()

    run_client(async_client, registry, scenario)


@pytest.mark.parametrize('method', ['manifest_raw', 'manifest', 'to_digest_hash', 'blob'])
def test_wrong_content_rejected_before_return(async_client, registry, method):
    registry.body = b'attacker content'

    async def scenario(client):
        kwargs = {'image_reference': f'{IMAGE}@{digest()}'}
        if method == 'blob':
            kwargs['digest'] = digest()
        with pytest.raises(oci.digest.DigestMismatchError) as error:
            await call(client, method, **kwargs)
        assert error.value.expected_digest == digest()
        assert error.value.actual_digest == digest(registry.body)

    run_client(async_client, registry, scenario)


@pytest.mark.parametrize('pinned', [False, True])
def test_to_digest_hash_fetches_content(async_client, registry, pinned):
    async def scenario(client):
        ref = f'{IMAGE}@{digest()}' if pinned else f'{IMAGE}:tag'
        assert await call(client, 'to_digest_hash', image_reference=ref) == f'{IMAGE}@{digest()}'
        assert registry.requests == 1

    run_client(async_client, registry, scenario)


@pytest.mark.parametrize('access', ['read', 'chunks', 'raw', 'json'])
@pytest.mark.parametrize('stream', [False, True])
def test_blob_response_api_preserved(async_client, registry, access, stream):
    async def scenario(client):
        kwargs = {'image_reference': IMAGE, 'digest': digest()}
        if not async_client:
            kwargs['stream'] = stream
        response = await call(client, 'blob', **kwargs)
        try:
            assert response.headers['Docker-Content-Digest'] == digest()
            if async_client:
                import aiohttp
                assert isinstance(response, aiohttp.ClientResponse)
                buffer = response.content.buffer
                if access == 'read':
                    assert await response.read() == CONTENT
                    assert await response.read() == CONTENT
                elif access == 'chunks':
                    chunks = [chunk async for chunk in response.content.iter_chunked(7)]
                    assert b''.join(chunks) == CONTENT
                elif access == 'raw':
                    assert await response.content.readexactly(3) == CONTENT[:3]
                    assert await response.content.read() == CONTENT[3:]
                    assert response.content.at_eof()
                else:
                    assert (await response.json())['schemaVersion'] == 2
            else:
                assert isinstance(response, requests.Response)
                buffer = response.raw.buffer
                if access == 'read':
                    assert response.content == CONTENT
                    assert response.content == CONTENT
                elif access == 'chunks':
                    assert b''.join(response.iter_content(7)) == CONTENT
                elif access == 'raw':
                    assert response.raw.read(3) == CONTENT[:3]
                    assert response.raw.read() == CONTENT[3:]
                else:
                    assert response.json()['schemaVersion'] == 2
        finally:
            response.close()
        assert buffer.closed

    run_client(async_client, registry, scenario)


def test_large_blob_spills_to_disk(async_client, registry, monkeypatch):
    monkeypatch.setattr(oci.digest, 'SPOOL_MAX_SIZE', 8)
    monkeypatch.setattr(oci.digest, 'CHUNK_SIZE', 7)

    async def scenario(client):
        response = await call(client, 'blob', image_reference=IMAGE, digest=digest())
        try:
            buffer = response.content.buffer if async_client else response.raw.buffer
            assert buffer._rolled
            content = await response.read() if async_client else response.content
            assert content == CONTENT
        finally:
            response.close()

    run_client(async_client, registry, scenario)


@pytest.mark.parametrize('method', ['head_manifest', 'manifest_raw', 'blob'])
@pytest.mark.parametrize('status', [401, 403, 404, 429, 500, 503])
@pytest.mark.parametrize('absent_ok', [False, True])
def test_only_404_is_absence(async_client, registry, method, status, absent_ok):
    registry.status = status

    async def scenario(client):
        kwargs = {'image_reference': f'{IMAGE}:tag', 'absent_ok': absent_ok}
        if method == 'blob':
            kwargs['digest'] = digest()
        if status == 404 and absent_ok:
            assert await call(client, method, **kwargs) is None
        else:
            if method == 'manifest_raw' and status == 404:
                error = om.OciImageNotFoundException
            elif async_client:
                import aiohttp
                error = aiohttp.ClientResponseError
            else:
                error = requests.HTTPError
            with pytest.raises(error):
                await call(client, method, **kwargs)

    run_client(async_client, registry, scenario)


def test_head_manifest_metadata_preserved(async_client, registry):
    async def scenario(client):
        ref = await call(client, 'head_manifest', image_reference=f'{IMAGE}:tag', absent_ok=True)
        assert ref.digest == digest()
        assert ref.size == len(CONTENT)
        assert ref.mediaType == om.OCI_MANIFEST_SCHEMA_V2_MIME

    run_client(async_client, registry, scenario)


@pytest.mark.parametrize('method', ['blob', 'manifest_raw'])
def test_truncated_download_rejected(async_client, registry, method):
    registry.extra_length = 10

    async def scenario(client):
        kwargs = {'image_reference': f'{IMAGE}@{digest()}'}
        if method == 'blob':
            kwargs['digest'] = digest()
        if async_client:
            import aiohttp
            error = aiohttp.ClientPayloadError
        else:
            error = requests.exceptions.ChunkedEncodingError
        with pytest.raises(error):
            await call(client, method, **kwargs)

    run_client(async_client, registry, scenario)


@pytest.mark.parametrize('requested', [None, '', 'sha256:abc', 'sha256:' + 'g' * 64,
                                       'md5:' + 'a' * 32, 'shake_128:' + 'a' * 64])
def test_invalid_digest_rejected(requested):
    with pytest.raises(ValueError):
        oci.digest.DigestVerifier(requested, IMAGE)


def test_digest_case_normalised():
    verifier = oci.digest.DigestVerifier(digest().upper().replace('SHA256', 'sha256'), IMAGE)
    verifier.update(CONTENT)
    verifier.verify()


def test_sync_mismatch_closes_response_and_spool(monkeypatch):
    buffer = io.BytesIO()
    monkeypatch.setattr(oci.digest.tempfile, 'SpooledTemporaryFile', lambda **kwargs: buffer)
    response = requests.Response()
    response.raw = io.BytesIO(b'bad content')
    raw = response.raw
    with pytest.raises(oci.digest.DigestMismatchError):
        oci.digest.verify_response(response, oci.digest.DigestVerifier(digest(), IMAGE))
    assert buffer.closed
    assert raw.closed


@pytest.mark.parametrize('algorithm', ['sha256', 'sha512'])
def test_empty_blob_verified(async_client, registry, algorithm):
    registry.body = b''

    async def scenario(client):
        response = await call(client, 'blob', image_reference=IMAGE, digest=digest(b'', algorithm))
        try:
            content = await response.read() if async_client else response.content
            assert content == b''
        finally:
            response.close()

    run_client(async_client, registry, scenario)


def test_async_cancelled_download_closes_response_and_spool(monkeypatch):
    buffer = io.BytesIO()
    monkeypatch.setattr(oci.digest.tempfile, 'SpooledTemporaryFile', lambda **kwargs: buffer)
    response = unittest.mock.Mock()

    async def chunks(*args):
        yield b'partial'
        raise asyncio.CancelledError()

    response.content.iter_chunked = chunks
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(oci.digest.verify_response_async(
            response, oci.digest.DigestVerifier(digest(), IMAGE),
        ))
    assert buffer.closed
    response.close.assert_called_once()


def test_async_content_reader_api():
    content = b'a' * 8191 + b'\r\nsecond\nlast'

    def reader():
        return oci.digest._VerifiedAsyncContent(io.BytesIO(content), len(content))

    async def scenario():
        stream = reader()
        assert stream.is_eof()
        assert not stream.at_eof()
        assert await stream.readuntil(b'\r\n') == b'a' * 8191 + b'\r\n'
        assert await stream.readline() == b'second\n'
        assert await stream.readany() == b'last'
        assert stream.at_eof()
        assert await stream.readchunk() == (b'', False)
        stream = reader()
        assert b''.join([chunk async for chunk in stream.iter_any()]) == content
        stream = reader()
        assert b''.join([chunk async for chunk, _ in stream.iter_chunks()]) == content
        stream = reader()
        assert b''.join([line async for line in stream]) == content
        stream = reader()
        with pytest.raises(asyncio.IncompleteReadError) as error:
            await stream.readexactly(len(content) + 1)
        assert error.value.partial == content
        error = RuntimeError('closed')
        stream.set_exception(error)
        assert stream.exception() is error
        assert stream.buffer.closed
        with pytest.raises(RuntimeError, match='closed'):
            stream.read_nowait()

    asyncio.run(scenario())


@pytest.mark.parametrize('max_chunk', [1, 1024])
def test_verified_blob_can_be_uploaded(async_client, registry, max_chunk):
    async def scenario(client):
        response = await call(client, 'blob', image_reference=IMAGE, digest=digest())
        uploaded = []

        def upload(data, **kwargs):
            uploaded.append(data.read() if hasattr(data, 'read') else data)

        async def upload_async(**kwargs):
            upload(**kwargs)

        try:
            with (
                unittest.mock.patch.object(
                    client, 'head_blob',
                    **({'new': unittest.mock.AsyncMock(return_value=unittest.mock.Mock(ok=False))}
                       if async_client else {'return_value': unittest.mock.Mock(ok=False)}),
                ),
                unittest.mock.patch.object(
                    client, '_put_blob_single_post',
                    side_effect=upload_async if async_client else upload,
                ),
            ):
                await call(
                    client, 'put_blob', image_reference=IMAGE, digest=digest(),
                    octets_count=len(CONTENT), data=response, max_chunk=max_chunk,
                )
            assert uploaded == [CONTENT]
        finally:
            response.close()

    run_client(async_client, registry, scenario)


@pytest.mark.parametrize('consumer', ['sign-append', 'sign-skip', 'upload-skip', 'upload-fail',
                                     'replicate'])
@pytest.mark.parametrize('status', [403, 500, 'connection-error'])
def test_probe_errors_prevent_publication(consumer, status):
    import cosign
    import ctt.replicate
    import ocm
    import ocm.upload

    client = oci.client.Client()
    response = requests.Response()
    response.status_code = status if isinstance(status, int) else 0
    repository = ocm.OciOcmRepository(baseUrl=IMAGE)
    component = ocm.Component(
        name='example.com/component', version='1.0.0', provider='test',
        repositoryContexts=[repository], sources=[], resources=[], componentReferences=[],
    )
    descriptor = ocm.ComponentDescriptor(meta=ocm.Metadata(), component=component)
    request_error = requests.ConnectionError('registry unreachable')

    try:
        with (
            unittest.mock.patch.object(
                client, '_request', return_value=response,
                side_effect=request_error if status == 'connection-error' else None,
            ),
            unittest.mock.patch.object(client, 'to_digest_hash', return_value=f'{IMAGE}@{digest()}'),
            unittest.mock.patch.object(client, 'put_blob') as put_blob,
            unittest.mock.patch.object(client, 'put_manifest') as put_manifest,
        ):
            with pytest.raises(requests.RequestException):
                if consumer.startswith('sign-'):
                    cosign.sign_image(
                        image_reference=f'{IMAGE}@{digest()}', signature='test-signature',
                        on_exist=consumer.removeprefix('sign-'), oci_client=client,
                    )
                elif consumer.startswith('upload-'):
                    ocm.upload.upload_component_descriptor(
                        descriptor, oci_client=client,
                        on_exist=consumer.removeprefix('upload-'),
                    )
                else:
                    ctt.replicate.replicate_oci_artifact_with_patched_component_descriptor(
                        src_name=component.name, src_version=component.version,
                        patched_component_descriptor=descriptor, src_ocm_repo=repository,
                        oci_client=client,
                    )
            put_blob.assert_not_called()
            put_manifest.assert_not_called()
    finally:
        client.session.close()


@pytest.mark.parametrize('tampered', [False, True])
def test_replication_verifies_submanifest_before_transforming(tampered):
    import oci

    index = json.dumps({
        'schemaVersion': 2,
        'mediaType': om.OCI_IMAGE_INDEX_MIME,
        'manifests': [{
            'digest': digest(), 'size': len(CONTENT), 'mediaType': om.OCI_MANIFEST_SCHEMA_V2_MIME,
        }],
    }).encode()

    def request(image_reference, **kwargs):
        response = requests.Response()
        response.status_code = 200
        if image_reference.has_digest_tag:
            content = CONTENT.replace(b'"size":0', b'"size":1') if tampered else CONTENT
        else:
            content = index
        response._content = content
        response.headers['Content-Type'] = om.OCI_MANIFEST_SCHEMA_V2_MIME
        return response

    client = oci.client.Client()
    try:
        with (
            unittest.mock.patch.object(client, '_request', side_effect=request),
            unittest.mock.patch.object(
                client, 'head_blob', return_value=unittest.mock.Mock(ok=True),
            ),
            unittest.mock.patch.object(client, 'put_blob') as put_blob,
            unittest.mock.patch.object(client, 'put_manifest') as put_manifest,
        ):
            kwargs = dict(
                src_image_reference=f'{IMAGE}:tag',
                tgt_image_reference='target.example.com/repo:tag',
                oci_client=client, annotations={'test': 'legitimate-transformation'},
            )
            if tampered:
                with pytest.raises(oci.digest.DigestMismatchError):
                    oci.replicate_artifact(**kwargs)
                put_manifest.assert_not_called()
                put_blob.assert_not_called()
            else:
                oci.replicate_artifact(**kwargs)
                assert put_manifest.call_count == 2
                submanifest = put_manifest.call_args_list[0].kwargs['manifest']
                assert json.loads(submanifest)['annotations'] == kwargs['annotations']
                published_index = json.loads(put_manifest.call_args_list[1].kwargs['manifest'])
                assert published_index['manifests'][0]['digest'] == digest(submanifest.encode())
    finally:
        client.session.close()
