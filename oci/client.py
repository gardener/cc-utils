import base64
import collections
import collections.abc
import dataclasses
import datetime
import enum
import hashlib
import io
import json
import logging
import random
import re
import tempfile
import threading
import time
import urllib.parse

import dacite
import dateutil.parser
import requests
import requests.adapters
import requests.auth
import www_authenticate

import oci.auth as oa
import oci.aws
import oci.digest
import oci.model as om
import oci.util

urljoin = oci.util.urljoin

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

oci_request_logger = logging.getLogger('oci.client.request_logger')


def _append_b64_padding_if_missing(b64_str: str):
    if b64_str[-1] == '=':
        return b64_str

    if (mod4 := len(b64_str) % 4) == 2:
        return b64_str + '=' * 2
    elif mod4 == 3:
        return b64_str + '='
    elif mod4 == 0:
        return b64_str
    else:
        raise ValueError('this is a bug')


class AuthMethod(enum.Enum):
    AWS_BASIC = 'aws_basic'
    BEARER = 'bearer'
    BASIC = 'basic'


@dataclasses.dataclass
class OauthToken:
    token: str
    scope: str
    expires_in: int = None
    issued_at: str = None

    def valid(self):
        issued_at = dateutil.parser.isoparse(self.issued_at)
        # pessimistically deduct 30s, to be on the safe side
        expiry_date = issued_at + datetime.timedelta(seconds=self.expires_in - 30)

        now = datetime.datetime.now(tz=datetime.timezone.utc)
        return now < expiry_date

    def __post_init__(self):
        if not self.issued_at:
            self.issued_at = datetime.datetime.now(tz=datetime.timezone.utc).isoformat()
        if not self.expires_in:
            # check if format seems to be jwt
            if self.token.count('.') >= 2:
                payload = self.token.split('.')[1]
                # add padding (JWT by convention has unpadded base64)
                payload = _append_b64_padding_if_missing(b64_str=payload)

                if (mod3 := len(payload) % 3) == 0:
                    pass
                elif mod3 == 1:
                    payload += '=='
                elif mod3 == 2:
                    payload += '='

                parsed = json.loads(base64.b64decode(payload.encode('utf-8')))

                exp = parsed['exp']
                iat = parsed['iat']

                self.expires_in = exp - iat
                self.issued_at = datetime.datetime.fromtimestamp(iat, tz=datetime.timezone.utc)\
                    .isoformat()
            else:
                # hard-code a value in the future since it is not given
                self.expires_in = datetime.timedelta(minutes=10).seconds


class OauthTokenCache:
    def __init__(self):
        self.tokens = collections.defaultdict(dict) # {netloc: {scope: token}}
        self.auth_methods = {} # {netloc: method}
        self._token_access_lock = threading.Lock()

    def token(self, image_reference: str, scope: str):
        netloc = om.OciImageReference(image_reference).netloc

        with self._token_access_lock:
            # purge expired tokens
            self.tokens[netloc] = {s:t for s,t in self.tokens.get(netloc, {}).items() if t.valid()}

            return self.tokens.get(netloc, {}).get(scope)

    def set_token(self, image_reference: str, token: OauthToken):
        if not token.valid():
            raise ValueError(f'token expired: {token=}')
        # TODO: we might compare remaining validity, and only replace existing tokens
        # if the new one has a later expiry date

        netloc = om.OciImageReference(image_reference).netloc

        with self._token_access_lock:
            self.tokens[netloc][token.scope] = token

    def set_auth_method(self, image_reference: str, auth_method: AuthMethod):
        netloc = om.OciImageReference(image_reference).netloc

        self.auth_methods[netloc] = auth_method

    def auth_method(self, image_reference: str) -> AuthMethod | None:
        netloc = om.OciImageReference(image_reference).netloc

        return self.auth_methods.get(netloc)


def base_api_url(
    image_reference: str | om.OciImageReference,
) -> str:
    image_reference = om.OciImageReference.to_image_ref(image_reference)

    base_url = f'https://{image_reference.netloc}'

    return urljoin(base_url, 'v2') + '/'


class OciRoutes:
    def __init__(
        self,
        base_api_url_lookup: collections.abc.Callable[[str], str]=base_api_url,
    ):
        self.base_api_url_lookup = base_api_url_lookup

    def artifact_base_url(
        self,
        image_reference: str | om.OciImageReference,
    ) -> str:
        image_reference = om.OciImageReference.to_image_ref(image_reference)

        return urljoin(
            self.base_api_url_lookup(image_reference=str(image_reference)),
            image_reference.name,
        )

    def _blobs_url(self, image_reference: str) -> str:
        return urljoin(
            self.artifact_base_url(image_reference),
            'blobs',
        )

    def ls_tags_url(self, image_reference: str) -> str:
        return urljoin(
            self.artifact_base_url(image_reference),
            'tags',
            'list',
        )

    def uploads_url(self, image_reference: str) -> str:
        return urljoin(
            self._blobs_url(image_reference),
            'uploads',
        ) + '/'

    def mount_url(
        self,
        image_reference: str,
        digest: str,
        from_repo: str,
    ) -> str:
        '''
        URL for cross-repository blob mount per OCI distribution spec:
        POST /v2/<name>/blobs/uploads/?mount=<digest>&from=<other-repo>
        '''
        query = urllib.parse.urlencode({'mount': digest, 'from': from_repo})
        return self.uploads_url(image_reference=image_reference) + '?' + query

    def single_post_blob_url(self, image_reference: str, digest: str) -> str:
        '''
        used for "single-post" monolithic upload (not supported e.g. by registry-1.docker.io)
        '''
        query = urllib.parse.urlencode({
            'digest': digest,
        })
        return self.uploads_url(image_reference=image_reference) + '?' + query

    def blob_url(self, image_reference: str | om.OciImageReference, digest: str):
        if isinstance(image_reference, om.OciImageReference):
            image_reference = str(image_reference)

        return urljoin(
            self._blobs_url(image_reference=image_reference),
            digest
        )

    def manifest_url(
        self,
        image_reference: str | om.OciImageReference,
        tag_preprocessing_callback: collections.abc.Callable[[str], str]=None,
    ) -> str:
        image_reference = om.OciImageReference.to_image_ref(image_reference)

        if not (tag := image_reference.tag):
            raise ValueError(f'{image_reference=} does not seem to contain a tag')

        if tag_preprocessing_callback:
            tag = tag_preprocessing_callback(tag)

        return urljoin(
            self.artifact_base_url(image_reference=image_reference),
            'manifests',
            tag,
        )

    def referrers_url(
        self,
        image_reference: str | om.OciImageReference,
        digest: str,
    ) -> str:
        return urljoin(
            self.artifact_base_url(image_reference=image_reference),
            'referrers',
            digest,
        )


def _retry_after_seconds(res: requests.models.Response, fallback: float) -> float:
    try:
        if (value := res.headers.get('Retry-After')):
            return int(value)
    except ValueError:
        pass
    return fallback


def _scope(image_reference: str | om.OciImageReference, action: str):
    image_reference = om.OciImageReference.to_image_ref(image_reference)

    image_name = image_reference.name
    # action = 'pull' # | pull,push | catalog
    scope = f'repository:{image_name}:{action}'

    return scope


# registries whose bearer-token realm legitimately lives on a different host than the registry
# itself (split-host token service). Keep this minimal and backed by real configurations.
_SPLIT_HOST_TOKEN_SERVICES = {
    'registry-1.docker.io': {'auth.docker.io'},
    'cr.fluentbit.io': {'auth.docker.io'},
}

# Alibaba Cloud ACR (ACK) serves its bearer-token realm from a per-region host:
#   registry-<region>.ack.aliyuncs.com -> dockerauth.<region>.aliyuncs.com
# the region label is restricted to [a-z0-9-] so it cannot smuggle in dots or userinfo.
_ALIYUN_ACK_REGISTRY = re.compile(r'^registry-([a-z0-9-]+)\.ack\.aliyuncs\.com$')


def _split_host_token_services(expected_netloc: str) -> set[str]:
    if (allowed := _SPLIT_HOST_TOKEN_SERVICES.get(expected_netloc)):
        return allowed

    if (m := _ALIYUN_ACK_REGISTRY.match(expected_netloc)):
        return {f'dockerauth.{m.group(1)}.aliyuncs.com'}

    return set()


# upper bound on pages followed during Link-header pagination; a registry that keeps returning a
# next-url (even same-host) must not be able to hold a client in an unbounded loop
_MAX_PAGINATION_PAGES = 10_000


def _normalise_netloc(netloc: str, scheme: str='https') -> str:
    netloc = netloc.lower()
    # drop a redundant default port so `host` and `host:443` compare equal (https)
    if scheme == 'https' and netloc.endswith(':443'):
        netloc = netloc[:-len(':443')]
    return netloc


def host_is_allowed(
    url: str,
    expected_netloc: str,
    disable_tls_validation: bool=False,
) -> bool:
    '''
    returns whether credentials scoped to `expected_netloc` may accompany a request to `url`.

    A response-nominated URL (bearer realm, blob-upload Location, pagination next-url) is allowed
    only if its host equals the registry host the credentials are scoped to, or is an explicit
    split-host token service for that registry. https is required unless insecure mode is opted
    into via `disable_tls_validation` (the client never constructs http:// URLs itself).
    '''
    parsed = urllib.parse.urlparse(url)

    if parsed.scheme != 'https' and not disable_tls_validation:
        return False

    # compare on netloc, NOT hostname: netloc includes any userinfo, so a credential-leak URL like
    # `https://registry.example@attacker.example/` fails closed (its netloc is
    # 'registry.example@attacker.example', not 'registry.example'). Refactoring this to
    # `.hostname` would silently reintroduce that userinfo bypass.
    url_netloc = _normalise_netloc(parsed.netloc, parsed.scheme)
    expected = _normalise_netloc(expected_netloc)

    if url_netloc == expected:
        return True

    return parsed.netloc.lower() in _split_host_token_services(expected)


def require_same_registry_host(
    url: str,
    expected_netloc: str,
    what: str,
    disable_tls_validation: bool=False,
) -> None:
    '''
    raises ValueError unless `url` is an allowed destination for credentials scoped to
    `expected_netloc` (see host_is_allowed). `what` names the sink for the error message.
    '''
    if not host_is_allowed(url, expected_netloc, disable_tls_validation):
        raise ValueError(
            f'refusing to send credentials for {what}: {url!r} is not on registry host '
            f'{expected_netloc!r}'
        )


def _next_paginated_url(
    url: str,
    headers: dict,
    expected_netloc: str,
    disable_tls_validation: bool=False,
) -> str | None:
    # follow pagination as per OCI Distribution Spec
    # Link header format: <url>; rel="next"
    if 'rel="next"' in (link_header := headers.get('Link', '')):
        next_url = link_header.split(';')[0].strip().strip('<>')
        # resolve relative URLs against the base API url
        if next_url.startswith('/'):
            parsed = urllib.parse.urlparse(url)
            url = f'{parsed.scheme}://{parsed.netloc}{next_url}'
        else:
            url = next_url
    else:
        url = None

    # do not follow a response-nominated next-url onto a foreign host with the registry's auth
    if url is not None and not host_is_allowed(url, expected_netloc, disable_tls_validation):
        logger.warning(
            f'stopping pagination: next-url {url!r} is not on registry host {expected_netloc!r}'
        )
        return None

    return url


def initialise_repository_if_required(func):
    '''
    Some OCI registries require separate repositories for each OCI artefact (e.g. AWS ECR), which
    have to be initialised prior to uploading any artefacts. This wrapper will handle HTTP 404 errors
    (which are raised if the repository does not exist) by trying to create the repository and
    afterwards re-uploading the artefacts.
    '''
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except requests.exceptions.HTTPError as e:
            if e.response.status_code != 404:
                raise

            if not (image_reference := kwargs.get('image_reference')):
                raise

            image_reference = om.OciImageReference(image_reference)
            oci_client = args[0]

            if image_reference.registry_type is om.OciRegistryType.AWS:
                credentials = oci_client.credentials_lookup(
                    image_reference=str(image_reference),
                    privileges=oa.Privileges.ADMIN,
                    absent_ok=False,
                )

                oci.aws.create_repository(
                    image_reference=image_reference,
                    credentials=credentials,
                    session=oci_client.session,
                )

                return func(*args, **kwargs)

            raise

    return wrapper


def no_credentials_lookup(*args, **kwargs) -> None:
    '''
    a lookup that never returns credentials, regardless of passed arguments.

    Concenience-Shorthand for cases where no credentials are available.
    '''
    return None


def client_with_dockerauth(
    http_connection_pool_size: int=10,
) -> 'Client':
    '''
    convenience function creating an oci.client.Client which will use default docker-cfg
    to lookup credentials. If no such cfg is available, the returned client will use
    anonymous authentication.

    Use `Client`-initialiser if more control over client-creation is needed.
    '''
    session = requests.Session()
    adapter = requests.adapters.HTTPAdapter(
        pool_connections=http_connection_pool_size,
        pool_maxsize=http_connection_pool_size,
    )
    session.mount('https://', adapter)

    return Client(
        credentials_lookup=oa.docker_credentials_lookup(
            absent_ok=True,
        ),
        session=session,
    )


class _PerHostThrottle:
    '''
    Adaptive per-host concurrency gate (AIMD) with rate-limit awareness.

    Starts at `initial_limit` concurrent in-flight requests.  On each 429 the
    limit is halved (minimum 1) AND all new slot acquisitions are blocked until
    the `Retry-After` window expires — preventing other threads from hammering
    the host while one thread backs off.  On each success the limit grows by
    one, up to `initial_limit`.
    '''

    def __init__(self, host: str, initial_limit: int):
        self._host = host
        self._initial_limit = initial_limit
        self._limit = initial_limit
        self._active = 0
        self._resume_at: float = 0.0  # time.monotonic() timestamp; 0 = no pause
        self._cond = threading.Condition()

    def __enter__(self):
        with self._cond:
            while True:
                now = time.monotonic()
                pause_remaining = self._resume_at - now
                if self._active < self._limit and pause_remaining <= 0:
                    break
                if pause_remaining > 0:
                    self._cond.wait(timeout=pause_remaining)
                else:
                    self._cond.wait()
            self._active += 1
        return self

    def __exit__(self, *_):
        with self._cond:
            self._active -= 1
            self._cond.notify_all()

    def on_429(self, retry_after: float = 1.0):
        with self._cond:
            prev = self._limit
            self._limit = max(1, self._limit // 2)
            self._resume_at = max(self._resume_at, time.monotonic() + retry_after)
            self._cond.notify_all()
            logger.warning(
                f'per-host concurrency limit for {self._host} '
                f'reduced {prev} -> {self._limit} after 429; '
                f'blocking new requests for {retry_after:.1f}s'
            )

    def on_success(self):
        with self._cond:
            if self._limit < self._initial_limit:
                self._limit += 1
                self._cond.notify()
                logger.debug(
                    f'per-host concurrency limit for {self._host} '
                    f'recovered to {self._limit}/{self._initial_limit}'
                )


class Client:
    def __init__(
        self,
        credentials_lookup: collections.abc.Callable=no_credentials_lookup,
        credentials_invalidate: collections.abc.Callable[[], None]=None,
        routes: OciRoutes=OciRoutes(),
        disable_tls_validation: bool=False,
        timeout_seconds: int=None,
        session: requests.Session=None,
        tag_preprocessing_callback: collections.abc.Callable[[str], str]=None,
        tag_postprocessing_callback: collections.abc.Callable[[str], str]=None,
        max_retries: int=12,
        default_backoff_base_seconds: float=1.0,
        max_backoff_seconds: float=60.0,
        max_concurrency_per_host: int=8,
        max_write_concurrency_per_host: int=4,
    ):
        '''
        :param Callable credentials_lookup:
            defaults to no credentials, leading to anonymous-auth attempt
        :param Callable credentials_invalidate:
            optional, invoked to drop any cached credentials before one retry upon a 401 from the
            bearer-realm (e.g. for refreshable credentials whose cached token expired prematurely)
        :param OciRoutes routes:
        :param bool disable_tls_validation:
        :param int timeout_seconds:
        :param Session session:
        :param Callable tag_preprocessing_callback:
            callback which is instrumented _prior_ to interacting with the OCI registry, i.e. useful
            in case the tag has to be sanitised so it is accepted by the OCI registry
        :param Callable tag_postprocessing_callback:
            callback which is instrumented _after_ interacting with the OCI registry, i.e. useful to
            revert required sanitisation of `tag_preprocessing_callback`
        :param int max_retries:
            how many times to retry a failed request (connection errors, 429, 5xx)
        :param float default_backoff_base_seconds:
            initial sleep before first retry; doubles on each subsequent attempt, capped at
            `max_backoff_seconds`
        :param float max_backoff_seconds:
            ceiling for the exponential backoff sleep between retries
        :param int max_concurrency_per_host:
            initial maximum number of simultaneous in-flight read requests to any single registry
            host.  The limit is adaptive (AIMD): halved on each 429 (minimum 1), incremented by one
            on each success, up to this value.
        :param int max_write_concurrency_per_host:
            same as `max_concurrency_per_host` but applies only to mutating requests (PUT, POST,
            PATCH, DELETE).  A separate throttle is kept per host so that write-429s do not reduce
            read concurrency.
        '''
        self.credentials_lookup = credentials_lookup
        self.credentials_invalidate = credentials_invalidate
        self.token_cache = OauthTokenCache()
        if not session:
            self.session = requests.Session()
        else:
            self.session = session
        self.routes = routes
        self.disable_tls_validation = disable_tls_validation
        self.tag_preprocessing_callback = tag_preprocessing_callback
        self.tag_postprocessing_callback = tag_postprocessing_callback
        self.max_retries = max_retries
        self.default_backoff_base_seconds = default_backoff_base_seconds
        self.max_backoff_seconds = max_backoff_seconds
        self._max_concurrency_per_host = max_concurrency_per_host
        self._max_write_concurrency_per_host = max_write_concurrency_per_host
        self._per_host_initial_limits: dict[str, int] = {}
        self._host_throttles: dict[str, '_PerHostThrottle'] = {}
        self._host_write_throttles: dict[str, '_PerHostThrottle'] = {}
        self._host_throttles_lock = threading.Lock()

        if timeout_seconds:
            timeout_seconds = int(timeout_seconds)
        self.timeout_seconds = timeout_seconds

    def _throttle_for(self, host: str) -> '_PerHostThrottle':
        try:
            return self._host_throttles[host]
        except KeyError:
            pass
        with self._host_throttles_lock:
            if host not in self._host_throttles:
                self._host_throttles[host] = _PerHostThrottle(
                    host=host,
                    initial_limit=self._per_host_initial_limits.get(
                        host,
                        self._max_concurrency_per_host,
                    ),
                )
            return self._host_throttles[host]

    def _write_throttle_for(self, host: str) -> '_PerHostThrottle':
        try:
            return self._host_write_throttles[host]
        except KeyError:
            pass
        with self._host_throttles_lock:
            if host not in self._host_write_throttles:
                self._host_write_throttles[host] = _PerHostThrottle(
                    host=host,
                    initial_limit=self._max_write_concurrency_per_host,
                )
            return self._host_write_throttles[host]

    def set_host_initial_limit(self, host: str, limit: int):
        '''Set the initial (max) per-host concurrency limit for `host`.

        Must be called before the first request to `host`.  If the throttle was
        already created (i.e. requests already in flight), the initial cap is
        updated but the current active count is not disturbed.
        '''
        with self._host_throttles_lock:
            self._per_host_initial_limits[host] = limit
            if host in self._host_throttles:
                self._host_throttles[host]._initial_limit = limit

    def _authenticate(
        self,
        image_reference: str | om.OciImageReference,
        scope: str,
        remaining_retries: int=None,
        sleep_before_retry_seconds: float=None,
        _credentials_refreshed: bool=False,
    ):
        if remaining_retries is None:
            remaining_retries = self.max_retries
        if sleep_before_retry_seconds is None:
            sleep_before_retry_seconds = self.default_backoff_base_seconds

        if isinstance(image_reference, om.OciImageReference):
            image_reference = str(image_reference)

        cached_auth_method = self.token_cache.auth_method(image_reference=image_reference)
        if cached_auth_method is AuthMethod.BASIC:
            return # basic-auth does not require any additional preliminary steps
        if (
            cached_auth_method in (AuthMethod.BEARER, AuthMethod.AWS_BASIC)
            and self.token_cache.token(
                image_reference=image_reference,
                scope=scope,
            )
        ):
            return # no re-auth required, yet

        if 'push' in scope:
            privileges = oa.Privileges.READWRITE
        elif 'pull' in scope:
            privileges = oa.Privileges.READONLY
        else:
            privileges = None

        oci_creds = self.credentials_lookup(
            image_reference=image_reference,
            privileges=privileges,
            absent_ok=True,
        )

        if (
            om.OciImageReference(image_reference).registry_type is om.OciRegistryType.AWS
            and oci_creds
        ):
            user, password = oci.aws.basic_auth_credentials(
                image_reference=image_reference,
                credentials=oci_creds,
                session=self.session,
            )

            if oci.aws.is_public_registry(image_reference):
                # we have to use the just created authentication token as basic auth credential for
                # the following bearer auth
                oci_creds = oa.OciBasicAuthCredentials(
                    username=user,
                    password=password,
                )
            else:
                token = OauthToken(
                    token=password,
                    scope=scope,
                    expires_in=datetime.timedelta(hours=12).seconds,
                )
                self.token_cache.set_token(
                    image_reference=image_reference,
                    token=token,
                )
                self.token_cache.set_auth_method(
                    image_reference=image_reference,
                    auth_method=AuthMethod.AWS_BASIC,
                )
                return

        if not oci_creds:
            logger.debug(f'no credentials for {image_reference=} - attempting anonymous-auth')

        url = base_api_url(
            image_reference=str(image_reference),
        )

        res = self.session.get(
            url=url,
            verify=not self.disable_tls_validation,
            timeout=(31, 121),
        )

        auth_challenge = www_authenticate.parse(res.headers.get('www-authenticate'))

        # XXX HACK HACK: fallback to basic-auth if endpoints does not state what it wants
        if 'basic' in auth_challenge or not auth_challenge:
            self.token_cache.set_auth_method(
                image_reference=image_reference,
                auth_method=AuthMethod.BASIC,
            )
            return # no additional preliminary steps required for basic-auth
        elif 'bearer' in auth_challenge:
            bearer = auth_challenge['bearer']
            service = bearer.get('service')
            self.token_cache.set_auth_method(
                image_reference=image_reference,
                auth_method=AuthMethod.BEARER,
            )
        else:
            logger.warning(f'did not understand {auth_challenge=} - pbly a bug')

        bearer_dict = {'scope': scope}
        if service:
            bearer_dict['service'] = service

        realm = bearer['realm'] + '?' + urllib.parse.urlencode(bearer_dict)

        require_same_registry_host(
            url=realm,
            expected_netloc=om.OciImageReference(image_reference).netloc,
            what='bearer realm',
            disable_tls_validation=self.disable_tls_validation,
        )

        if oci_creds:
            auth = requests.auth.HTTPBasicAuth(
              username=oci_creds.username,
              password=oci_creds.password,
            )
        else:
            auth = None

        res = self.session.get(
            url=realm,
            verify=not self.disable_tls_validation,
            auth=auth,
            timeout=(31, 121),
        )

        if not res.ok:
            logger.warning(
                f'rq against {realm=} failed: {res.status_code=} {res.reason=} {res.content=}'
            )

            if (res.status_code == 429 or res.status_code >= 500) and remaining_retries > 0:
                retry_after_seconds = _retry_after_seconds(
                    res=res,
                    fallback=sleep_before_retry_seconds,
                )

                logger.warning(
                    f'auth rq failed with {res.status_code}, retrying after {retry_after_seconds=}s'
                )
                time.sleep(retry_after_seconds)
                return self._authenticate(
                    image_reference=image_reference,
                    scope=scope,
                    remaining_retries=remaining_retries - 1,
                    sleep_before_retry_seconds=sleep_before_retry_seconds * 2,
                )

            if (
                res.status_code == 401
                and not _credentials_refreshed
                and self.credentials_invalidate
            ):
                logger.warning('bearer realm 401 - invalidating cached credentials and retrying')
                self.credentials_invalidate()
                return self._authenticate(
                    image_reference=image_reference,
                    scope=scope,
                    remaining_retries=remaining_retries,
                    sleep_before_retry_seconds=sleep_before_retry_seconds,
                    _credentials_refreshed=True,
                )

        res.raise_for_status()

        token_dict = res.json()
        token_dict['scope'] = scope

        if not 'token' in token_dict and 'access_token' in token_dict:
            # this is the case for Azure
            token_dict['token'] = token_dict['access_token']

        token = dacite.from_dict(
            data=token_dict,
            data_class=OauthToken,
        )

        self.token_cache.set_token(
            image_reference=image_reference,
            token=token,
        )

    def _request(
        self,
        url: str,
        image_reference: str | om.OciImageReference,
        scope: str,
        method: str='GET',
        headers: dict=None,
        raise_for_status=True,
        warn_if_not_ok=True,
        remaining_retries: int=None,
        sleep_before_retry_seconds: float=None,
        **kwargs,
    ):
        if remaining_retries is None:
            remaining_retries = self.max_retries
        if sleep_before_retry_seconds is None:
            sleep_before_retry_seconds = self.default_backoff_base_seconds

        if not 'timeout' in kwargs and self.timeout_seconds:
            kwargs['timeout'] = self.timeout_seconds

        image_reference = om.OciImageReference.to_image_ref(image_reference)

        try:
            self._authenticate(
                image_reference=image_reference,
                scope=scope,
            )
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            if remaining_retries == 0:
                raise

            logger.warning(
                f'caught {type(e).__name__}, going to retry... ({remaining_retries=}); {e}'
            )
            if sleep_before_retry_seconds > 0:
                time.sleep(sleep_before_retry_seconds)

            return self._request(
                url=url,
                image_reference=image_reference,
                scope=scope,
                method=method,
                headers=headers,
                raise_for_status=raise_for_status,
                warn_if_not_ok=warn_if_not_ok,
                remaining_retries=remaining_retries - 1,
                sleep_before_retry_seconds=min(
                    sleep_before_retry_seconds * 2,
                    self.max_backoff_seconds,
                ),
                **kwargs,
            )

        headers = headers or {}
        headers['User-Agent'] = 'gardener-oci (python3; github.com/gardener/cc-utils)'
        auth_method = self.token_cache.auth_method(image_reference=image_reference)
        auth = None

        if auth_method is AuthMethod.BASIC:
            actions = scope.split(':')[-1]
            if 'push' in actions:
                privileges = oa.Privileges.READWRITE
            else:
                privileges = oa.Privileges.READONLY

            if oci_creds := self.credentials_lookup(
                image_reference=image_reference.original_image_reference,
                privileges=privileges,
                absent_ok=True,
            ):
                auth = oci_creds.username, oci_creds.password
            else:
                logger.debug(f'did not find any matching credentials for {image_reference=}')
        elif auth_method is AuthMethod.AWS_BASIC:
            password = self.token_cache.token(
                image_reference=image_reference,
                scope=scope,
            ).token
            auth = 'AWS', password
        else:
            token = self.token_cache.token(
                image_reference=image_reference,
                scope=scope,
            ).token
            headers = {
              'Authorization': f'Bearer {token}',
              **headers,
            }

        if self.disable_tls_validation and 'verify' in kwargs:
            kwargs['verify'] = False

        oci_request_logger.debug(
            msg=f'oci request sent {method=} {url=}',
            extra={
                'method': method,
                'url': url,
                'auth': auth,
                'headers': headers,
                **kwargs,
            },
        )

        try:
            timeout = kwargs.pop('timeout')
        except KeyError:
            timeout = (31, 121)

        throttle = (
            self._write_throttle_for(urllib.parse.urlparse(url).netloc)
            if method.upper() in ('PUT', 'POST', 'PATCH', 'DELETE')
            else self._throttle_for(urllib.parse.urlparse(url).netloc)
        )
        conn_exc = None
        with throttle:
            try:
                res = self.session.request(
                    method=method,
                    url=url,
                    auth=auth,
                    headers=headers,
                    timeout=timeout,
                    **kwargs,
                )
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                conn_exc = e

        if conn_exc is not None:
            if remaining_retries == 0:
                raise conn_exc

            logger.warning(
                f'caught {type(conn_exc).__name__}, going to retry... '
                f'({remaining_retries=}); {conn_exc}'
            )
            if sleep_before_retry_seconds > 0:
                time.sleep(sleep_before_retry_seconds)

            return self._request(
                url=url,
                image_reference=image_reference,
                scope=scope,
                method=method,
                headers=headers,
                raise_for_status=raise_for_status,
                warn_if_not_ok=warn_if_not_ok,
                remaining_retries=remaining_retries - 1,
                sleep_before_retry_seconds=min(
                    sleep_before_retry_seconds * 2,
                    self.max_backoff_seconds,
                ),
                **kwargs,
            )

        if not res.ok and warn_if_not_ok:
            logger.warning(
                f'rq against {method=} {url=} failed {res.status_code=} {res.reason=} {res.content}'
            )

        if res.status_code == 429 and remaining_retries > 0:
            retry_after_seconds = _retry_after_seconds(res=res, fallback=sleep_before_retry_seconds)
            jitter = random.uniform(0, retry_after_seconds * 0.1)

            throttle.on_429(retry_after=retry_after_seconds)

            logger.warning(
                f'quota was exceeded, will retry after {retry_after_seconds + jitter:.1f}s '
                f'({remaining_retries=})'
            )

            time.sleep(retry_after_seconds + jitter)

            return self._request(
                url=url,
                image_reference=image_reference,
                scope=scope,
                method=method,
                headers=headers,
                raise_for_status=raise_for_status,
                warn_if_not_ok=warn_if_not_ok,
                remaining_retries=remaining_retries - 1,
                sleep_before_retry_seconds=min(
                    sleep_before_retry_seconds * 2,
                    self.max_backoff_seconds,
                ),
                **kwargs,
            )

        if res.status_code >= 500 and remaining_retries > 0:
            retry_after_seconds = _retry_after_seconds(res=res, fallback=sleep_before_retry_seconds)

            logger.warning(
                f'got {res.status_code=}, will retry after {retry_after_seconds=}s '
                f'({remaining_retries=})'
            )

            time.sleep(retry_after_seconds)

            return self._request(
                url=url,
                image_reference=image_reference,
                scope=scope,
                method=method,
                headers=headers,
                raise_for_status=raise_for_status,
                warn_if_not_ok=warn_if_not_ok,
                remaining_retries=remaining_retries - 1,
                sleep_before_retry_seconds=min(
                    sleep_before_retry_seconds * 2,
                    self.max_backoff_seconds,
                ),
                **kwargs,
            )

        if res.ok:
            throttle.on_success()

        if raise_for_status:
            if res.status_code != 404 and not res.ok:
                logger.debug(f'{url=} {res.content=} {res.headers=}')
            res.raise_for_status()

        return res

    def manifest_raw(
        self,
        image_reference: str | om.OciImageReference,
        absent_ok: bool=False,
        accept: str=None,
    ):
        image_reference = om.OciImageReference.to_image_ref(image_reference)
        verifier = (
            oci.digest.DigestVerifier(image_reference.tag, image_reference)
            if image_reference.has_digest_tag else None
        )

        scope = _scope(image_reference=image_reference, action='pull')

        # be backards-compatible, and also accept (legacy) docker-mimetype
        if not accept:
            accept = f'{om.OCI_MANIFEST_SCHEMA_V2_MIME}, {om.DOCKER_MANIFEST_SCHEMA_V2_MIME}'

        try:
            res = self._request(
                url=self.routes.manifest_url(
                    image_reference=image_reference,
                    tag_preprocessing_callback=self.tag_preprocessing_callback,
                ),
                image_reference=image_reference,
                scope=scope,
                warn_if_not_ok=not absent_ok,
                headers={
                    'Accept': accept,
                },
            )
        except requests.exceptions.HTTPError as he:
            if he.response.status_code == 404:
                if absent_ok:
                    return None
                raise om.OciImageNotFoundException(he) from he
            raise he

        if verifier:
            # Manifests are small and requests has already buffered this response.
            verifier.update(res.content)
            try:
                verifier.verify()
            except oci.digest.DigestMismatchError:
                res.close()
                raise

        return res

    def manifest(
        self,
        image_reference: str | om.OciImageReference,
        absent_ok: bool=False,
        accept: str=None,
    ) -> om.OciImageManifest | om.OciImageManifestList:
        '''
        returns the parsed OCI Manifest for the given image reference. If the optional `accept`
        argument is passed, the given value will be set as `Accept` HTTP Header when retrieving
        the manifest (defaults to
            application/vnd.oci.image.manifest.v1+json
            application/vnd.docker.distribution.manifest.v2+json
        , which requests a single Oci Image manifest, with a preference for the mimetype defined
        by OCI, and accepting docker's mimetype as a fallback)

        The following mimetype is also well-known:

            application/vnd.oci.image.manifest.v1+json

        If set, and the underlying OCI Artifact is a "multi-arch" artifact, than the returned
        value is (parsed into) a OciImageManifestList.

        see oci.model for both mimetype and model class definitions.

        Note that in case no `accept` header is set, the returned manifest type differs depending
        on the OCI Registry, if there actually is a multi-arch artifact.

        GCR is known to return a single OCI Image manifest (defaulting to GNU/Linux x86_64),
        whereas the registry backing quay.io will return a Manifest-List regardless of accept
        header.
        '''
        image_reference = om.OciImageReference.to_image_ref(image_reference)
        res = self.manifest_raw(
            image_reference=image_reference,
            absent_ok=absent_ok,
            accept=accept,
        )

        if not res and absent_ok:
            return None

        manifest_dict = res.json()

        # workaround: not all manifests contain `mediaType`
        # -> fallback to content-type header
        if not 'mediaType' in manifest_dict:
            if (media_type := res.headers.get('Content-Type')):
                manifest_dict['mediaType'] = media_type

        if manifest_dict.get('mediaType') in (
            om.DOCKER_MANIFEST_LIST_MIME,
            om.OCI_IMAGE_INDEX_MIME,
        ):
            manifest = dacite.from_dict(
                data_class=om.OciImageManifestList,
                data=manifest_dict,
            )
            return manifest

        if (schema_version := int(manifest_dict['schemaVersion'])) == 1:
            manifest = dacite.from_dict(
                data_class=om.OciImageManifestV1,
                data=manifest_dict,
            )
            scope = _scope(image_reference=image_reference, action='pull')

            def fs_layer_to_oci_blob_ref(fs_layer: om.OciBlobRefV1):
                digest = fs_layer.blobSum

                res = self._request(
                    url=self.routes.blob_url(image_reference=image_reference, digest=digest),
                    image_reference=image_reference,
                    scope=scope,
                    method='HEAD',
                    stream=False,
                )
                if (mediaType := res.headers['Content-Type']) == 'application/octet-stream':
                    # legacy container-images declare application/octet-stream as content-type,
                    # which is not supported by containerd
                    # https://github.com/containerd/containerd/pull/2456#issuecomment-406478687
                    mediaType = 'application/vnd.docker.image.rootfs.diff.tar.gzip'
                return om.OciBlobRef(
                    digest=digest,
                    mediaType=mediaType,
                    size=int(res.headers['Content-Length']),
                )

            manifest.layers = [
                fs_layer_to_oci_blob_ref(fs_layer) for fs_layer
                in manifest.fsLayers
            ]

            return manifest
        elif schema_version == 2:
            return dacite.from_dict(
                data_class=om.OciImageManifest,
                data=manifest_dict,
            )
        else:
            raise NotImplementedError(schema_version)

    def head_manifest(
        self,
        image_reference: str,
        absent_ok=False,
        accept: str=None,
    ) -> om.OciBlobRef | None:
        '''
        issues an HTTP-HEAD request for the specified oci-artifact's manifest and returns
        the thus-retrieved metadata if it exists.

        Note that the hash digest may be absent, or incorrect, as defined by the OCI
        distribution-spec.

        if `absent_ok` is truthy, `None` is returned in case the requested manifest does not
        exist; otherwise, requests.exceptions.HTTPError is raised in this case.
        Only HTTP 404 is treated as absence; all other HTTP errors are propagated.

        To retrieve the actual manifest, use `self.manifest` or `self.manifest_raw`
        '''
        scope = _scope(image_reference=image_reference, action='pull')

        if not accept:
            accept = om.MimeTypes.single_image

        res = self._request(
            url=self.routes.manifest_url(
                image_reference=image_reference,
                tag_preprocessing_callback=self.tag_preprocessing_callback,
            ),
            image_reference=image_reference,
            method='HEAD',
            headers={
                'accept': accept,
            },
            scope=scope,
            stream=False,
            raise_for_status=not absent_ok,
            warn_if_not_ok=not absent_ok,
        )
        if res.status_code == 404 and absent_ok:
            res.close()
            return None
        res.raise_for_status()

        headers = res.headers

        # XXX Docker-Content-Digest header may be absent or incorrect
        # -> it would be preferrable to retrieve the manifest and calculate the hash manually

        if size := headers.get('Content-Length'):
            size = int(size)

        return om.OciBlobRef(
            digest=headers.get('Docker-Content-Digest', None),
            mediaType=headers['Content-Type'],
            size=size,
        )

    def to_digest_hash(
        self,
        image_reference: str | om.OciImageReference,
        accept: str=None,
    ):
        image_reference = om.OciImageReference.to_image_ref(image_reference)
        manifest_content = self.manifest_raw(
            image_reference=image_reference,
            accept=accept,
        ).content
        if image_reference.has_digest_tag:
            # manifest_raw verified the bytes against the requested digest.
            return str(image_reference)
        manifest_hash_digest = hashlib.sha256(manifest_content).hexdigest()

        prefix = image_reference.ref_without_tag

        return f'{prefix}@sha256:{manifest_hash_digest}'

    def _tags_single_request(
        self,
        url: str,
        image_reference: str,
        scope: str,
    ) -> tuple[list[str], str | None]:
        res = self._request(
            url=url,
            image_reference=image_reference,
            scope=scope,
            method='GET'
        )

        res.raise_for_status()

        # Google-Artifact-Registry (maybe also others) will return http-200 + HTML in certain
        # error cases (e.g. if image_reference contains a pipe (|) character)
        try:
            tags = res.json()['tags']
        except json.decoder.JSONDecodeError as jde:
            if not (content_type := res.headers['Content-Type']) == 'application/json':
                jde.add_note(f'unexpected Content-Type: {content_type=}')

            jde.add_note(f'{image_reference=}')

            raise jde

        next_url = _next_paginated_url(
            url=url,
            headers=res.headers,
            expected_netloc=om.OciImageReference.to_image_ref(image_reference).netloc,
            disable_tls_validation=self.disable_tls_validation,
        )

        return tags, next_url

    def iter_tags(self, image_reference: str) -> collections.abc.Iterable[str]:
        scope = _scope(image_reference=image_reference, action='pull')

        url = self.routes.ls_tags_url(image_reference=image_reference)

        pages = 0
        while url:
            pages += 1
            if pages > _MAX_PAGINATION_PAGES:
                logger.warning(
                    f'stopping tag pagination for {image_reference!r} after '
                    f'{_MAX_PAGINATION_PAGES} pages (registry may be returning an endless '
                    f'next-url)'
                )
                break
            tags, url = self._tags_single_request(
                url=url,
                image_reference=image_reference,
                scope=scope,
            )

            for tag in tags:
                if self.tag_postprocessing_callback:
                    tag = self.tag_postprocessing_callback(tag)

                yield tag

    def tags(self, image_reference: str) -> list[str]:
        return list(self.iter_tags(image_reference=image_reference))

    def has_multiarch(self, image_reference: str) -> bool:
        res = self.head_manifest(
            image_reference=image_reference,
            absent_ok=True,
            accept=om.MimeTypes.multiarch,
        )
        if res:
            return True

        # sanity-check: at least single image must exist
        self.head_manifest(
            image_reference=image_reference,
            absent_ok=False,
            accept=om.MimeTypes.single_image,
        )
        return False

    def referrers(
        self,
        image_reference: str | om.OciImageReference,
        artifact_type: str | None = None,
        absent_ok: bool = False,
    ) -> tuple[om.OciReferrer, ...] | None:
        '''
        Return referrer descriptors for the given image (OCI 1.1 referrers API).

        `image_reference` must be digest-addressed (e.g. repo@sha256:...).
        If `artifact_type` is given, only referrers with a matching artifactType are returned.

        Returns None if the registry returns 404 (referrers API not supported) and
        `absent_ok` is True; an empty tuple if the index exists but has no matching entries;
        otherwise a tuple of OciReferrer descriptors.

        Raises HTTPError on 404 when `absent_ok` is False.
        '''
        image_reference = om.OciImageReference.to_image_ref(image_reference)
        digest = image_reference.tag  # sha256:<hex> from a digest ref
        scope = _scope(image_reference=image_reference, action='pull')

        params = {}
        if artifact_type:
            params['artifactType'] = artifact_type

        res = self._request(
            url=self.routes.referrers_url(
                image_reference=image_reference,
                digest=digest,
            ),
            image_reference=image_reference,
            scope=scope,
            method='GET',
            raise_for_status=False,
            warn_if_not_ok=not absent_ok,
            **({'params': params} if params else {}),
        )

        if res.status_code == 404:
            if absent_ok:
                return None
            res.raise_for_status()

        res.raise_for_status()
        return tuple(
            om.OciReferrer(
                digest=entry['digest'],
                artifact_type=entry.get('artifactType', ''),
                annotations=entry.get('annotations', {}),
            )
            for entry in (res.json().get('manifests') or ())
        )

    @initialise_repository_if_required
    def put_manifest(
        self,
        image_reference: str | om.OciImageReference,
        manifest: bytes,
    ):
        image_reference = om.OciImageReference.to_image_ref(image_reference)
        scope = _scope(image_reference=image_reference, action='push,pull')

        parsed = json.loads(manifest)
        content_type = parsed.get('mediaType', om.OCI_MANIFEST_SCHEMA_V2_MIME)

        logger.debug(f'manifest-mimetype: {content_type=}')

        res = self._request(
            url=self.routes.manifest_url(
                image_reference=image_reference,
                tag_preprocessing_callback=self.tag_preprocessing_callback,
            ),
            image_reference=image_reference,
            scope=scope,
            method='PUT',
            raise_for_status=False,
            headers={
                'Content-Type': content_type,
            },
            data=manifest,
        )

        if not res.ok:
            logger.warning(f'our manifest was rejected (see below for more details): {manifest=}')

        res.raise_for_status()

        return res

    def delete_manifest(
        self,
        image_reference: om.OciImageReference | str,
        purge: bool=False,
        accept: str=om.MimeTypes.prefer_multiarch,
        absent_ok: bool=False,
    ):
        '''
        deletes the specified manifest. Depending on whether the passed image_reference contains
        a digest or a symbolic tag, the resulting semantics (and error cases) differs.

        If the image-reference contains a symbolic tag, the tag will be removed (a.k.a. untagged).
        The manifest will still be accessible, either through other tags, or through digest-tag.

        If the image-reference contains a digest, the manifest will be removed and no longer be
        accessible. However, this operation will fail if there are tags referencing the manifest.

        If `purge` is set to `True`, _and_ the image-reference contains a symbolic tag, then the
        manifest will be retrieved (to calculate the digest), then it will be untagged, then the
        manifest will be deleted. Note that the last operation may still fail if there are other
        tags referencing the same manifest.
        '''
        image_reference = om.OciImageReference(image_reference)
        scope = _scope(image_reference=image_reference, action='push,pull,delete')

        if not purge or image_reference.has_digest_tag:
            if accept:
                headers = {'Accept': accept}
            else:
                headers = {}

            res = self._request(
                url=self.routes.manifest_url(
                    image_reference=image_reference,
                    tag_preprocessing_callback=self.tag_preprocessing_callback,
                ),
                image_reference=image_reference,
                scope=scope,
                headers=headers,
                method='DELETE',
                raise_for_status=False,
            )

            if absent_ok and res.status_code == 404:
                return res

            res.raise_for_status()

            return res
        elif image_reference.has_symbolical_tag:
            manifest_raw = self.manifest_raw(
                image_reference=image_reference,
                accept=accept,
            )
            manifest_digest = f'sha256:{hashlib.sha256(manifest_raw.content).hexdigest()}'

            res = self.delete_manifest(
                image_reference=image_reference,
                purge=False,
                accept=accept,
                absent_ok=absent_ok,
            )
            res.raise_for_status()
            return self.delete_manifest(
                image_reference=f'{image_reference.ref_without_tag}@{manifest_digest}',
                purge=False,
                absent_ok=absent_ok,
            )
        else:
            raise RuntimeError('this case should not occur (this is a bug)')

    def batch_delete_manifests(
        self,
        image_reference: om.OciImageReference | str,
        refs: collections.abc.Iterable[str],
    ):
        '''
        Bulk-delete manifests on a private AWS ECR registry.
        Raises ValueError for non-ECR or public-ECR targets.
        refs: iterable of image-reference strings (tagged or digest-pinned), all in the same repo.
        IMAGE_NOT_FOUND failures from ECR are ignored (absent_ok semantics).
        '''
        image_reference = om.OciImageReference(image_reference)
        if image_reference.registry_type is not om.OciRegistryType.AWS:
            raise ValueError(
                f'batch_delete_manifests requires a private AWS ECR target, got: {image_reference}'
            )
        if oci.aws.is_public_registry(image_reference):
            raise ValueError(
                f'batch_delete_manifests is not available for public ECR: {image_reference}'
            )

        image_ids = []
        for ref in refs:
            ref_obj = om.OciImageReference(ref)
            if ref_obj.has_digest_tag:
                image_ids.append({'imageDigest': ref_obj.tag})
            else:
                image_ids.append({'imageTag': ref_obj.tag})

        if not image_ids:
            return

        credentials = self.credentials_lookup(
            image_reference=str(image_reference),
            privileges=oa.Privileges.READWRITE,
            absent_ok=False,
        )

        failures = oci.aws.batch_delete_images(
            image_reference=image_reference,
            image_ids=image_ids,
            credentials=credentials,
            session=self.session,
        )

        # IMAGE_NOT_FOUND is expected when a prior untag already removed the manifest
        non_trivial = [f for f in failures if f.get('failureCode') != 'ImageNotFoundException']
        if non_trivial:
            raise RuntimeError(
                f'batch delete had {len(non_trivial)} unexpected failure(s): {non_trivial}'
            )

    def delete_blob(
        self,
        image_reference: om.OciImageReference | str,
        digest: str,
    ):
        image_reference = om.OciImageReference(image_reference)
        scope = _scope(image_reference=image_reference, action='push,pull')

        res = self._request(
            url=self.routes.blob_url(image_reference=image_reference, digest=digest),
            image_reference=image_reference,
            scope=scope,
            method='DELETE',
        )
        res.raise_for_status()
        return res

    def blob(
        self,
        image_reference: str | om.OciImageReference,
        digest: str,
        stream=True,
        absent_ok=False,
        warn_if_not_ok=True,
    ) -> requests.models.Response:
        '''Return a verified blob. Large downloads are spooled to disk before returning.

        `stream` controls the HTTP download; neither raw nor iter_content exposes unverified bytes.
        Close the response after use to release its temporary storage.
        '''
        image_reference = om.OciImageReference(image_reference)
        verifier = oci.digest.DigestVerifier(digest, image_reference)

        scope = _scope(image_reference=image_reference, action='pull')

        res = self._request(
            url=self.routes.blob_url(image_reference=image_reference, digest=digest),
            image_reference=image_reference,
            scope=scope,
            method='GET',
            stream=stream,
            raise_for_status=False,
            warn_if_not_ok=warn_if_not_ok,
        )

        if absent_ok and res.status_code == requests.codes.NOT_FOUND: # noqa
            res.close()
            return None
        res.raise_for_status()

        return oci.digest.verify_response(res, verifier)

    def head_blob(
        self,
        image_reference: str | om.OciImageReference,
        digest: str,
        absent_ok=True,
    ):
        image_reference = om.OciImageReference(image_reference)
        scope = _scope(image_reference=image_reference, action='pull')

        res = self._request(
            url=self.routes.blob_url(
                image_reference=image_reference,
                digest=digest,
            ),
            method='HEAD',
            scope=scope,
            image_reference=image_reference,
            raise_for_status=False,
            warn_if_not_ok=not absent_ok,
        )

        if absent_ok and res.status_code == 404:
            return res

        res.raise_for_status()

        return res

    @initialise_repository_if_required
    def mount_blob(
        self,
        image_reference: str | om.OciImageReference,
        digest: str,
        from_reference: str | om.OciImageReference,
    ) -> bool:
        '''
        Attempts a cross-repository blob mount per OCI distribution spec
        (POST /v2/<name>/blobs/uploads/?mount=<digest>&from=<repo>).

        Returns True if the registry mounted the blob (HTTP 201), False if it
        fell back to a normal upload session (HTTP 202 — caller must still upload
        the blob via put_blob).

        Using this before put_blob avoids a client-side download+re-upload when
        source and target live on the same registry.
        '''
        image_reference = om.OciImageReference(image_reference)
        from_reference = om.OciImageReference(from_reference)
        scope = _scope(image_reference=image_reference, action='push,pull')

        res = self._request(
            url=self.routes.mount_url(
                image_reference=str(image_reference),
                digest=digest,
                from_repo=from_reference.name,
            ),
            image_reference=image_reference,
            scope=scope,
            method='POST',
            headers={'content-length': '0'},
            raise_for_status=False,
        )

        if res.status_code == 201:
            logger.debug(f'cross-repo mount succeeded {digest=} {from_reference=}')
            return True

        if res.status_code != 202:
            # spec says 202 = mount unavailable, fall back to regular upload;
            # non-compliant registries (e.g. keppel, nexus) may return errors instead —
            # treat any non-201 as "mount not available" to stay robust
            logger.warning(
                f'unexpected response to mount attempt '
                f'({res.status_code=}); falling back to regular upload'
            )

        return False

    def put_blob(
        self,
        image_reference: str | om.OciImageReference,
        digest: str,
        octets_count: int,
        data: requests.models.Response | collections.abc.Generator | bytes | io.IOBase,
        max_chunk=1024 * 1024 * 1, # 1 MiB
        mimetype: str='application/octet-stream',
    ):
        '''
        uploads blob as part of an image-upload as specified in oci-distribution-spec:
        https://github.com/opencontainers/distribution-spec/blob/main/spec.md#push

        mimetype should not be set to a different value than the default. It is exposed for
        users seeking lowlevel control.
        '''
        image_reference = om.OciImageReference(image_reference)
        head_res = self.head_blob(
            image_reference=image_reference,
            digest=digest,
        )
        if head_res.ok:
            logger.debug(f'skipping blob upload {digest=} - already exists')
            return

        data_is_requests_resp = isinstance(data, requests.models.Response)
        data_is_generator = isinstance(data, collections.abc.Generator)
        data_is_filelike = hasattr(data, 'read')
        data_is_bytes = isinstance(data, bytes)

        if octets_count < max_chunk or data_is_filelike or data_is_bytes:
            if data_is_requests_resp:
                data = data.content
            elif data_is_generator:
                # at least GCR does not like chunked-uploads; if small enough, workaround this
                # and create one (not-that-big) bytes-obj
                _data = bytes()
                for chunk in data:
                    _data += chunk
                data = _data
            elif data_is_filelike:
                pass # if filelike, http.client will handle streaming for us

            return self._put_blob_single_post(
                image_reference=image_reference,
                digest=digest,
                octets_count=octets_count,
                data=data,
                mimetype=mimetype,
            )

        if not (data_is_generator or data_is_requests_resp):
            raise NotImplementedError(type(data))

        # workaround: write into temporary file, as at least GCR does not implement
        # chunked-upload, and requests will not properly work w/ all generators
        # (in particular, it will not work w/ our "fake" on)
        with tempfile.TemporaryFile() as tf:
            if data_is_generator:
                for chunk in data:
                    tf.write(chunk)
            else:
                while (chunk := data.raw.read(8192)):
                    tf.write(chunk)
            tf.seek(0)

            return self._put_blob_single_post(
                image_reference=image_reference,
                digest=digest,
                octets_count=octets_count,
                data=tf,
                mimetype=mimetype,
            )

    @initialise_repository_if_required
    def _put_blob_single_post(
        self,
        image_reference: str | om.OciImageReference,
        digest: str,
        octets_count: int,
        data: bytes,
        mimetype: str='application/octet-stream',
    ):
        logger.debug(f'single-post {image_reference=} {octets_count=}')
        image_reference = om.OciImageReference(image_reference)
        scope = _scope(image_reference=image_reference, action='push,pull')

        # XXX according to distribution-spec, single-POST should also work - however
        # this seems not to be true for registry-1.docker.io. To keep the code simple(r),
        # always do a two-step upload; we might add a cfg-option (or maybe even discovery) for
        # using single-post uploads for registries that support it (such as GCR or artifactory)
        res = self._request(
            url=self.routes.uploads_url(
                image_reference=image_reference,
            ),
            image_reference=image_reference,
            scope=scope,
            method='POST',
        )

        upload_url = res.headers.get('Location')

        # returned url _may_ be relative
        if upload_url.startswith('/'):
            parsed_url = urllib.parse.urlparse(res.url)
            upload_url = f'{parsed_url.scheme}://{parsed_url.netloc}{upload_url}'

        # the resolved upload target must stay on the registry the push is scoped to; a
        # response-nominated cross-host Location would otherwise receive the push token and blob
        require_same_registry_host(
            url=upload_url,
            expected_netloc=image_reference.netloc,
            what='blob-upload Location',
            disable_tls_validation=self.disable_tls_validation,
        )

        if '?' in upload_url:
            prefix = '&'
        else:
            prefix = '?'

        upload_url += prefix + urllib.parse.urlencode({'digest': digest})

        res = self._request(
            url=upload_url,
            image_reference=image_reference,
            scope=scope,
            method='PUT',
            headers={
                'content-type': mimetype,
                'content-length': str(octets_count),
            },
            data=data,
            raise_for_status=False,
        )

        if res.ok and not res.status_code == 201: # spec says it MUST be 201
            # also, 202 indicates the upload actually did not succeed e.g. for "docker-hub"
            logger.warning(f'{image_reference=} {res.status_code=} {digest=} - PUT may have failed')

        res.raise_for_status()
        return res
