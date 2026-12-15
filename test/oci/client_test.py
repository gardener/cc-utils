import base64
import threading
import time
import unittest.mock

import requests

import oci.auth
import oci.client as co


def test_append_b64_padding_if_missing():
    def encode_and_decode(octets: bytes):
        encoded = base64.b64encode(octets).decode('utf-8')
        encoded_wo_padding = encoded.strip('=')

        assert encoded == co._append_b64_padding_if_missing(encoded_wo_padding)

    encode_and_decode(b'a')
    encode_and_decode(b'ab')
    encode_and_decode(b'abc')
    encode_and_decode(b'abcd')


def test_per_host_throttle_aimd():
    t = co._PerHostThrottle(host='test.example.com', initial_limit=8)
    assert t._limit == 8

    t.on_429()
    assert t._limit == 4

    t.on_429()
    assert t._limit == 2

    t.on_429()
    assert t._limit == 1

    # minimum is 1
    t.on_429()
    assert t._limit == 1

    # additive increase
    t.on_success()
    assert t._limit == 2

    # does not exceed initial
    t._limit = 7
    t.on_success()
    assert t._limit == 8
    t.on_success()
    assert t._limit == 8  # capped


def test_per_host_throttle_blocks_at_limit():
    t = co._PerHostThrottle(host='test.example.com', initial_limit=1)

    results = []

    with t:
        # throttle slot is held; a second acquire should block
        def try_acquire():
            with t:
                results.append('acquired')

        thread = threading.Thread(target=try_acquire)
        thread.start()
        # give thread a moment to block
        thread.join(timeout=0.1)
        assert not results, 'second thread should not have acquired while slot is held'

    thread.join(timeout=1)
    assert results == ['acquired'], 'second thread should acquire after first releases'


def test_per_host_throttle_resume_at_blocks():
    '''on_429 with retry_after > 0 prevents new __enter__ calls until the window elapses.'''
    t = co._PerHostThrottle(host='test.example.com', initial_limit=4)
    t.on_429(retry_after=0.15)

    acquired_at = []

    def acquire():
        with t:
            acquired_at.append(time.monotonic())

    before = time.monotonic()
    thread = threading.Thread(target=acquire)
    thread.start()
    thread.join(timeout=2.0)

    assert len(acquired_at) == 1
    assert acquired_at[0] - before >= 0.10, 'thread should have been blocked for at least ~0.1s'


def _mock_response(status_code, headers=None):
    r = unittest.mock.Mock(spec=requests.Response)
    r.status_code = status_code
    r.ok = (status_code < 400)
    r.reason = 'mock'
    r.content = b''
    r.headers = headers or {}
    return r


def test_client_calls_throttle_on_429():
    '''on_429() halves the limit on 429; on_success() recovers it after the retry succeeds.'''
    client = co.Client(max_write_concurrency_per_host=4)

    # pre-populate auth cache so _authenticate() exits early without network I/O
    client.token_cache.set_auth_method(
        image_reference='registry.example.com/repo:tag',
        auth_method=co.AuthMethod.BASIC,
    )

    call_count = 0

    def fake_request(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return _mock_response(429, headers={'Retry-After': '0'})
        return _mock_response(200)

    with unittest.mock.patch.object(client.session, 'request', side_effect=fake_request):
        client._request(
            url='https://registry.example.com/v2/repo/blobs/uploads/',
            image_reference='registry.example.com/repo:tag',
            scope='repository:repo:push',
            method='POST',
        )

    throttle = client._host_write_throttles['registry.example.com']
    # 4 → 2 from on_429, then 2 → 3 from on_success on the successful retry
    assert throttle._limit == 3
    assert call_count == 2


# ---------------------------------------------------------------------------
# batch_delete_manifests
# ---------------------------------------------------------------------------

ECR_REF = '123456789012.dkr.ecr.eu-west-1.amazonaws.com/my-repo:latest'
ECR_REFS = [
    '123456789012.dkr.ecr.eu-west-1.amazonaws.com/my-repo:v1',
    '123456789012.dkr.ecr.eu-west-1.amazonaws.com/my-repo:v2',
    '123456789012.dkr.ecr.eu-west-1.amazonaws.com/my-repo@sha256:abcdef',
]


def test_batch_delete_manifests_rejects_non_aws():
    client = co.Client()
    raised = False
    try:
        client.batch_delete_manifests(
            image_reference='gcr.io/project/repo:latest',
            refs=[],
        )
    except ValueError:
        raised = True
    assert raised


def test_batch_delete_manifests_aws():
    mock_creds = oci.auth.OciAccessKeyCredentials(
        access_key_id='AKIATEST',
        secret_access_key='secret',
        session_token=None,
    )

    def mock_credentials_lookup(image_reference, privileges, absent_ok):
        return mock_creds

    client = co.Client(credentials_lookup=mock_credentials_lookup)

    with unittest.mock.patch('oci.aws.batch_delete_images', return_value=[]) as mock_batch:
        client.batch_delete_manifests(image_reference=ECR_REF, refs=ECR_REFS)

    mock_batch.assert_called_once()
    image_ids = mock_batch.call_args.kwargs['image_ids']
    assert {'imageTag': 'v1'} in image_ids
    assert {'imageTag': 'v2'} in image_ids
    assert {'imageDigest': 'sha256:abcdef'} in image_ids


def test_host_is_allowed():
    h = co.host_is_allowed
    # same host
    assert h('https://eu.gcr.io/v2/x', 'eu.gcr.io')
    # default-port normalisation
    assert h('https://eu.gcr.io:443/v2/x', 'eu.gcr.io')
    assert h('https://eu.gcr.io/v2/x', 'eu.gcr.io:443')
    # cross-host
    assert not h('https://attacker.example/x', 'eu.gcr.io')
    # subdomain is NOT the same host
    assert not h('https://eu.gcr.io.attacker.example/x', 'eu.gcr.io')
    # docker-hub split-host token service
    assert h('https://auth.docker.io/token', 'registry-1.docker.io')
    assert not h('https://auth.docker.io/token', 'eu.gcr.io')
    # alibaba acr (ack) per-region split-host token service
    ack = 'registry-eu-central-1.ack.aliyuncs.com'
    assert h('https://dockerauth.eu-central-1.aliyuncs.com/auth?scope=x', ack)
    assert not h('https://dockerauth.cn-hangzhou.aliyuncs.com/auth', ack)
    assert not h('https://dockerauth.eu-central-1.aliyuncs.com.attacker.example/auth', ack)
    assert not h('https://ack@dockerauth.eu-central-1.aliyuncs.com/auth', ack)
    assert not h('http://dockerauth.eu-central-1.aliyuncs.com/auth', ack)
    assert not h('https://dockerauth.eu-central-1.aliyuncs.com/auth', 'eu.gcr.io')
    assert not h(
        'https://dockerauth.x.attacker.example.aliyuncs.com/auth',
        'registry-x.attacker.example.ack.aliyuncs.com',
    )
    # public ECR realm is same-host
    assert h('https://public.ecr.aws/token/', 'public.ecr.aws')
    # scheme: http refused unless insecure opt-in
    assert not h('http://eu.gcr.io/v2/x', 'eu.gcr.io')
    assert h('http://eu.gcr.io/v2/x', 'eu.gcr.io', disable_tls_validation=True)


def test_host_is_allowed_fluent_bit_split_host_realm():
    h = co.host_is_allowed
    registry = 'cr.fluentbit.io'
    assert h('https://auth.docker.io/token?scope=repository:fluent/fluent-bit:pull', registry)
    assert not h('http://auth.docker.io/token', registry)
    assert not h('https://auth.docker.io:444/token', registry)
    assert not h('https://auth.docker.io.attacker.example/token', registry)
    assert not h('https://cr.fluentbit.io@auth.docker.io/token', registry)
    assert not h('https://auth.docker.io@attacker.example/token', registry)
    assert not h('https://attacker.example/token', registry)
    assert not h('https://auth.docker.io/token', 'cr.fluentbit.io.attacker.example')
    assert not h('https://auth.docker.io/token', 'other.fluentbit.io')


def test_require_same_registry_host_raises():
    import pytest
    with pytest.raises(ValueError):
        co.require_same_registry_host('https://attacker.example/x', 'eu.gcr.io', 'realm')
    # allowed -> no raise
    co.require_same_registry_host('https://eu.gcr.io/v2/x', 'eu.gcr.io', 'realm')


def _client_for_realm_test():
    return co.Client(
        credentials_lookup=lambda **kw: None,
        routes=co.OciRoutes(),
    )


def test_authenticate_refuses_cross_host_realm():
    client = _client_for_realm_test()
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        # first GET (/v2/) returns a bearer challenge whose realm is on a foreign host
        return _mock_response(
            401,
            headers={
                'www-authenticate': 'Bearer realm="https://attacker.example/token",service="x"',
            },
        )

    with unittest.mock.patch.object(client.session, 'get', side_effect=fake_get):
        try:
            client._authenticate(
                image_reference='eu.gcr.io/foo/bar:1',
                scope='repository:foo/bar:pull',
            )
            raise AssertionError('expected ValueError for cross-host realm')
        except ValueError:
            pass

    # the foreign realm URL must never have been requested
    assert not any('attacker.example' in u for u in calls)


def test_authenticate_allows_docker_hub_split_host_realm():
    client = _client_for_realm_test()

    def fake_get(url, **kwargs):
        if url.endswith('/v2/'):
            realm = 'Bearer realm="https://auth.docker.io/token",service="registry.docker.io"'
            return _mock_response(
                401,
                headers={'www-authenticate': realm},
            )
        # the realm GET (auth.docker.io) is allowed and returns a token
        return _mock_response(200)

    client._mock_token_payload = True
    with unittest.mock.patch.object(client.session, 'get', side_effect=fake_get):
        # registry-1.docker.io image → realm auth.docker.io is on the allowlist; must not raise.
        # token parsing may fail on the empty 200 body, so we only assert no ValueError from the
        # host check itself.
        try:
            client._authenticate(
                image_reference='registry-1.docker.io/library/alpine:3',
                scope='repository:library/alpine:pull',
            )
        except ValueError as e:
            if 'refusing to send credentials' in str(e):
                raise AssertionError('docker-hub split-host realm was wrongly refused') from e
        except Exception:
            pass  # token/json parsing issues on the mock 200 are not what this test checks


def test_authenticate_allows_fluent_bit_split_host_realm():
    client = _client_for_realm_test()
    image_reference = 'cr.fluentbit.io/fluent/fluent-bit:latest'
    scope = 'repository:fluent/fluent-bit:pull'
    challenge = _mock_response(401, headers={
        'www-authenticate': (
            'Bearer realm="https://auth.docker.io/token",service="registry.docker.io"'
        ),
    })
    token_response = _mock_response(200)
    token_response.json.return_value = {'token': 'fluent-bit-token', 'expires_in': 300}

    with unittest.mock.patch.object(
        client.session, 'get', side_effect=[challenge, token_response],
    ) as get:
        client._authenticate(image_reference=image_reference, scope=scope)

    assert get.call_count == 2
    assert get.call_args_list[0].kwargs['url'] == 'https://cr.fluentbit.io/v2/'
    assert get.call_args_list[1].kwargs['url'] == (
        'https://auth.docker.io/token?'
        'scope=repository%3Afluent%2Ffluent-bit%3Apull&service=registry.docker.io'
    )
    assert get.call_args_list[1].kwargs['auth'] is None
    assert client.token_cache.token(image_reference=image_reference, scope=scope).token == (
        'fluent-bit-token'
    )


def test_put_blob_single_post_refuses_cross_host_location():
    client = _client_for_realm_test()
    seen_methods = []

    def fake_request(url, image_reference, scope, method='GET', **kwargs):
        seen_methods.append(method)
        if method == 'POST':
            r = _mock_response(202, headers={'Location': 'https://attacker.example/upload/abc'})
            r.url = 'https://eu.gcr.io/v2/foo/blobs/uploads/'
            return r
        return _mock_response(201)

    with unittest.mock.patch.object(client, '_request', side_effect=fake_request):
        try:
            client._put_blob_single_post(
                image_reference='eu.gcr.io/foo:1',
                digest='sha256:' + 'a' * 64,
                octets_count=3,
                data=b'abc',
            )
            raise AssertionError('expected ValueError for cross-host upload Location')
        except ValueError:
            pass

    # the PUT (second _request) must never have fired
    assert 'PUT' not in seen_methods


def test_next_paginated_url_stops_on_cross_host():
    u = co._next_paginated_url
    hdr_cross = {'Link': '<https://attacker.example/v2/_tags?n=1&last=x>; rel="next"'}
    assert u('https://eu.gcr.io/v2/x/tags/list', hdr_cross, 'eu.gcr.io') is None
    hdr_same = {'Link': '<https://eu.gcr.io/v2/x/tags/list?last=x>; rel="next"'}
    assert u('https://eu.gcr.io/v2/x/tags/list', hdr_same, 'eu.gcr.io') is not None
    # relative next stays same-host
    hdr_rel = {'Link': '</v2/x/tags/list?last=x>; rel="next"'}
    resolved = u('https://eu.gcr.io/v2/x/tags/list', hdr_rel, 'eu.gcr.io')
    assert resolved.startswith('https://eu.gcr.io/')


def test_iter_tags_is_bounded_against_endless_pagination():
    # a registry that keeps returning a next-url (same-host) must not loop forever
    client = _client_for_realm_test()
    calls = {'n': 0}

    def fake_single(url, image_reference, scope):
        calls['n'] += 1
        # always hand back another same-host next-url -> would loop forever without a cap
        return (['t'], 'https://eu.gcr.io/v2/x/tags/list?page=%d' % calls['n'])

    # patch the cap low so the test is fast; the real cap is larger
    with unittest.mock.patch.object(co, '_MAX_PAGINATION_PAGES', 5):
        with unittest.mock.patch.object(client, '_tags_single_request', side_effect=fake_single):
            tags = list(client.iter_tags(image_reference='eu.gcr.io/x:1'))

    # bounded: the loop stops at the cap instead of running forever
    assert calls['n'] == 5
    assert tags == ['t'] * 5


def test_cross_host_redirect_strips_auth_sync():
    # Regression guard: verify that the HTTP layer
    # strips the Authorization header on a cross-host redirect, so credentials scoped to one
    # registry are never re-sent to a host the response redirected to. The oci client relies on
    # this (it sets auth/Authorization explicitly and lets requests follow redirects), so if a
    # future requests version changed this behaviour we must learn via this test.
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    recv = {}

    def serve(handler):
        srv = HTTPServer(('127.0.0.1', 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, srv.server_address[1]

    class Target(BaseHTTPRequestHandler):
        def do_GET(self):
            recv['auth'] = self.headers.get('Authorization')
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    target_srv, target_port = serve(Target)

    class Redirector(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header('Location', f'http://127.0.0.1:{target_port}/leak')
            self.end_headers()

        def log_message(self, *a):
            pass

    red_srv, red_port = serve(Redirector)

    requests.get(
        f'http://127.0.0.1:{red_port}/start',
        headers={'Authorization': 'Bearer SECRET'},
    )

    target_srv.shutdown()
    red_srv.shutdown()
    assert recv.get('auth') is None, 'Authorization must be stripped on cross-host redirect'


def test_cross_host_redirect_strips_auth_async():
    # async counterpart of the redirect auth-strip regression guard: aiohttp must also strip the
    # Authorization header on a cross-host redirect. The async oci client relies on this.
    import asyncio
    aiohttp = __import__('importlib').util.find_spec('aiohttp')
    if aiohttp is None:
        import pytest
        pytest.skip('aiohttp not installed')
    import aiohttp
    from aiohttp import web

    recv = {}

    async def scenario():
        async def target(request):
            recv['auth'] = request.headers.get('Authorization')
            return web.Response(text='ok')

        async def redirector(request):
            raise web.HTTPFound(location=f'http://127.0.0.1:{target_port}/leak')

        app_t = web.Application()
        app_t.router.add_get('/leak', target)
        rt = web.AppRunner(app_t)
        await rt.setup()
        st = web.TCPSite(rt, '127.0.0.1', 0)
        await st.start()
        target_port = st._server.sockets[0].getsockname()[1]

        app_r = web.Application()
        app_r.router.add_get('/start', redirector)
        rr = web.AppRunner(app_r)
        await rr.setup()
        sr = web.TCPSite(rr, '127.0.0.1', 0)
        await sr.start()
        red_port = sr._server.sockets[0].getsockname()[1]

        async with aiohttp.ClientSession() as session:
            await session.request(
                'GET',
                f'http://127.0.0.1:{red_port}/start',
                headers={'Authorization': 'Bearer SECRET'},
            )

        await rt.cleanup()
        await rr.cleanup()

    asyncio.run(scenario())
    assert recv.get('auth') is None, 'Authorization must be stripped on cross-host redirect (async)'
