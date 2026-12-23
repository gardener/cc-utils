import hashlib
import types
import unittest.mock

import github3.exceptions
import pytest
import requests.exceptions

import github.release


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(github.release.time, 'sleep', lambda _: None)


@pytest.fixture
def asset_file(tmp_path):
    content = b'gardenadm' * 1000
    path = tmp_path / 'gardenadm-windows-arm64'
    path.write_bytes(content)
    return types.SimpleNamespace(
        path=str(path),
        content=content,
        size=len(content),
        digest=f'sha256:{hashlib.sha256(content).hexdigest()}',
    )


def _remote_asset(name, size, digest=None, state='uploaded', content=None):
    raw = {'name': name, 'size': size, 'state': state}
    if digest:
        raw['digest'] = digest
    asset = unittest.mock.Mock()
    asset.name = name
    asset.size = size
    asset.as_dict.return_value = raw

    def download(path):
        if content is None:
            return None
        with open(path, 'wb') as f:
            f.write(content)
        return path
    asset.download.side_effect = download
    return asset


def _timeout():
    return github3.exceptions.ConnectionError(
        requests.exceptions.ReadTimeout('Read timed out. (read timeout=10)'),
    )


class FakeRelease:
    '''
    `uploads`: one side-effect per upload-attempt (exception to raise, or callable storing
    the asset)
    '''
    def __init__(self, uploads, assets=()):
        self.session = types.SimpleNamespace(default_read_timeout=10)
        self._assets = list(assets)
        self._uploads = list(uploads)
        self.upload_calls = []
        self.read_timeouts_during_upload = []

    def assets(self):
        return iter(list(self._assets))

    def upload_asset(self, content_type, name, asset):
        data = asset.read()
        self.upload_calls.append((content_type, name, len(data)))
        self.read_timeouts_during_upload.append(self.session.default_read_timeout)
        effect = self._uploads.pop(0)
        if isinstance(effect, Exception):
            raise effect
        return effect(self, name, data)


def _store(digest=None, state='uploaded'):
    def store(release, name, data):
        asset = _remote_asset(
            name=name,
            size=len(data),
            digest=digest,
            state=state,
            content=data,
        )
        release._assets.append(asset)
        return asset
    return store


def _store_then_timeout(digest=None, state='uploaded'):
    # upload succeeds server-side, but the response times out client-side
    def store_then_timeout(release, name, data):
        _store(digest=digest, state=state)(release, name, data)
        raise _timeout()
    return store_then_timeout


def _upload(release, asset_file, **kwargs):
    return github.release.upload_asset(
        release=release,
        path=asset_file.path,
        name='gardenadm-windows-arm64',
        content_type='application/data',
        **kwargs,
    )


def test_upload_succeeds_first_try(asset_file):
    release = FakeRelease(uploads=[_store(digest=asset_file.digest)])

    asset = _upload(release, asset_file)

    assert asset.name == 'gardenadm-windows-arm64'
    assert release.upload_calls == [
        ('application/data', 'gardenadm-windows-arm64', asset_file.size),
    ]


def test_read_timeout_is_raised_during_upload_and_restored(asset_file):
    release = FakeRelease(uploads=[_store(digest=asset_file.digest)])

    _upload(release, asset_file, read_timeout=600)

    assert release.read_timeouts_during_upload == [600]
    assert release.session.default_read_timeout == 10


def test_read_timeout_is_never_lowered(asset_file):
    release = FakeRelease(uploads=[_store(digest=asset_file.digest)])
    release.session.default_read_timeout = 900

    _upload(release, asset_file, read_timeout=600)

    assert release.read_timeouts_during_upload == [900]
    assert release.session.default_read_timeout == 900


def test_timeout_but_asset_landed_is_not_reuploaded(asset_file):
    release = FakeRelease(uploads=[_store_then_timeout(digest=asset_file.digest)])

    asset = _upload(release, asset_file)

    assert asset.name == 'gardenadm-windows-arm64'
    assert len(release.upload_calls) == 1
    asset.delete.assert_not_called()


def test_timeout_but_asset_landed_without_digest_is_verified_by_download(asset_file):
    release = FakeRelease(uploads=[_store_then_timeout(digest=None)])

    asset = _upload(release, asset_file)

    assert len(release.upload_calls) == 1
    asset.download.assert_called_once()
    asset.delete.assert_not_called()


def test_present_asset_without_digest_and_different_content_is_replaced(asset_file):
    # same size, different content (e.g. component-descriptor referencing another commit)
    existing = _remote_asset(
        name='gardenadm-windows-arm64',
        size=asset_file.size,
        content=bytes(reversed(asset_file.content)),
    )
    release = FakeRelease(uploads=[_store(digest=asset_file.digest)], assets=[existing])

    _upload(release, asset_file)

    existing.download.assert_called_once()
    existing.delete.assert_called_once()
    assert len(release.upload_calls) == 1


def test_present_asset_without_digest_failing_download_is_replaced(asset_file):
    existing = _remote_asset(
        name='gardenadm-windows-arm64',
        size=asset_file.size,
        content=None,
    )
    release = FakeRelease(uploads=[_store(digest=asset_file.digest)], assets=[existing])

    _upload(release, asset_file)

    existing.delete.assert_called_once()
    assert len(release.upload_calls) == 1


def test_present_asset_with_digest_is_not_downloaded(asset_file):
    existing = _remote_asset(
        name='gardenadm-windows-arm64',
        size=asset_file.size,
        digest=asset_file.digest,
        content=asset_file.content,
    )
    release = FakeRelease(uploads=[], assets=[existing])

    _upload(release, asset_file)

    existing.download.assert_not_called()


def test_timeout_without_asset_is_retried(asset_file):
    release = FakeRelease(uploads=[_timeout(), _store(digest=asset_file.digest)])

    asset = _upload(release, asset_file)

    assert asset.name == 'gardenadm-windows-arm64'
    assert len(release.upload_calls) == 2


def test_partial_asset_is_deleted_before_retry(asset_file):
    release = FakeRelease(
        uploads=[
            _store_then_timeout(state='starter'),
            _store(digest=asset_file.digest),
        ],
    )

    _upload(release, asset_file)

    assert len(release.upload_calls) == 2
    partial = release._assets[0]
    partial.delete.assert_called_once()


def test_already_present_asset_is_skipped(asset_file):
    existing = _remote_asset(
        name='gardenadm-windows-arm64',
        size=asset_file.size,
        digest=asset_file.digest,
    )
    release = FakeRelease(uploads=[], assets=[existing])

    asset = _upload(release, asset_file)

    assert asset is existing
    assert release.upload_calls == []
    existing.delete.assert_not_called()


def test_present_asset_with_different_digest_is_replaced(asset_file):
    existing = _remote_asset(
        name='gardenadm-windows-arm64',
        size=asset_file.size,
        digest='sha256:' + '0' * 64,
    )
    release = FakeRelease(uploads=[_store(digest=asset_file.digest)], assets=[existing])

    _upload(release, asset_file)

    existing.delete.assert_called_once()
    assert len(release.upload_calls) == 1


def test_other_assets_are_ignored(asset_file):
    other = _remote_asset(name='component-descriptor.yaml', size=1, digest='sha256:abc')
    release = FakeRelease(uploads=[_store(digest=asset_file.digest)], assets=[other])

    _upload(release, asset_file)

    other.delete.assert_not_called()
    assert len(release.upload_calls) == 1


def test_gives_up_after_retries(asset_file):
    release = FakeRelease(uploads=[_timeout() for _ in range(3)])

    with pytest.raises(github3.exceptions.ConnectionError):
        _upload(release, asset_file, retries=2)

    assert len(release.upload_calls) == 3
    assert release.session.default_read_timeout == 10


def test_asset_landing_on_last_attempt_is_accepted(asset_file):
    release = FakeRelease(
        uploads=[_timeout(), _store_then_timeout(digest=asset_file.digest)],
    )

    asset = _upload(release, asset_file, retries=1)

    assert asset.name == 'gardenadm-windows-arm64'
    assert len(release.upload_calls) == 2


def test_non_transient_errors_are_not_retried(asset_file):
    response = unittest.mock.Mock(status_code=422)
    response.json.return_value = {'message': 'Validation Failed'}
    release = FakeRelease(uploads=[github3.exceptions.UnprocessableEntity(response)])

    with pytest.raises(github3.exceptions.UnprocessableEntity):
        _upload(release, asset_file)

    assert len(release.upload_calls) == 1
    assert release.session.default_read_timeout == 10
