# SPDX-FileCopyrightText: Contributors to the Gardener project
#
# SPDX-License-Identifier: Apache-2.0

import json
import os
import sys

import pytest

sys.path.insert(
    0,
    os.path.abspath(
        os.path.join(
            os.path.dirname(__file__), '..', '..', '..', '.github', 'actions', 'read-gcp-secrets',
        )
    ),
)

import gcp_secrets


def test_parse_spec_vault_style():
    requests = gcp_secrets.parse_spec('''
        my-project/sci username | sci-username ;
        my-project/sci password | sci-password
        # a comment
        my-project/kubeconfig/3
    ''')

    assert requests == [
        gcp_secrets.SecretRequest('my-project/sci', ('username',), 'sci-username'),
        gcp_secrets.SecretRequest('my-project/sci', ('password',), 'sci-password'),
        gcp_secrets.SecretRequest('my-project/kubeconfig/3', (), 'kubeconfig'),
    ]


def test_parse_spec_default_names():
    requests = gcp_secrets.parse_spec(
        'projects/p/secrets/s/versions/latest a.b.token; p/other'
    )
    assert [r.name for r in requests] == ['token', 'other']
    assert requests[0].field_path == ('a', 'b', 'token')


@pytest.mark.parametrize('spec', [
    '',
    'just-a-secret-name',
    'p/s/v/extra',
    'projects/p/foo/s',
    'p/s field extra-token',
    'p/s field |',
    'p/s a..b',
    'p/s a | 1abc',
    'p/s a | x; p/s b | x',
])
def test_parse_spec_invalid(spec):
    with pytest.raises(gcp_secrets.SpecError):
        gcp_secrets.parse_spec(spec)


def test_fetch_spec_deduplicates():
    requests = gcp_secrets.parse_spec('p/a x | ax; p/a y | ay; p/b')
    assert gcp_secrets.fetch_spec(requests) == 's0:p/a\ns1:p/b'


def test_extract():
    requests = gcp_secrets.parse_spec('''
        p/creds username
        p/creds nested.port | port
        p/creds list.1 | second
        p/creds nested | nested
        p/raw
    ''')
    payloads = {
        's0': json.dumps({
            'username': 'alice',
            'nested': {'port': 443},
            'list': ['a', 'b'],
        }),
        's1': 'line1\nline2',
    }

    assert gcp_secrets.extract(requests, payloads) == {
        'username': 'alice',
        'port': '443',
        'second': 'b',
        'nested': '{"port": 443}',
        'raw': 'line1\nline2',
    }


def test_extract_yaml():
    pytest.importorskip('yaml')
    requests = gcp_secrets.parse_spec('p/creds password')
    assert gcp_secrets.extract(requests, {'s0': 'password: s3cr3t\n'}) == {'password': 's3cr3t'}


def test_extract_missing_field():
    requests = gcp_secrets.parse_spec('p/creds a.missing')
    with pytest.raises(gcp_secrets.SpecError, match="'a.missing' not found"):
        gcp_secrets.extract(requests, {'s0': '{"a": {"b": 1}}'})


def test_extract_unparsable_payload_does_not_leak():
    requests = gcp_secrets.parse_spec('p/creds field')
    with pytest.raises(gcp_secrets.SpecError) as exc_info:
        gcp_secrets.extract(requests, {'s0': '{not: [valid'})
    assert 'not: [valid' not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


def test_main_extract(tmp_path, monkeypatch, capsys):
    out = tmp_path / 'out'
    env = tmp_path / 'env'
    monkeypatch.setenv('GITHUB_OUTPUT', str(out))
    monkeypatch.setenv('GITHUB_ENV', str(env))
    monkeypatch.setenv('SECRETS_SPEC', 'p/creds password | PW; p/key')
    monkeypatch.setenv('FETCHED', json.dumps({'s0': '{"password": "s3cr3t"}', 's1': 'key1\nkey2'}))
    monkeypatch.delenv('EXPORT_ENV', raising=False)  # defaults to true

    gcp_secrets.main_extract()

    stdout = capsys.readouterr().out
    assert '::add-mask::s3cr3t' in stdout
    assert '::add-mask::key1' in stdout
    assert '::add-mask::key2' in stdout

    env_content = env.read_text()
    assert 'PW<<' in env_content
    assert 'key<<' in env_content
    assert '\nkey1\nkey2\n' in env_content

    out_content = out.read_text()
    assert json.dumps({'PW': 's3cr3t', 'key': 'key1\nkey2'}) in out_content


def test_main_extract_no_export(tmp_path, monkeypatch):
    env = tmp_path / 'env'
    monkeypatch.setenv('GITHUB_OUTPUT', str(tmp_path / 'out'))
    monkeypatch.setenv('GITHUB_ENV', str(env))
    monkeypatch.setenv('SECRETS_SPEC', 'p/key')
    monkeypatch.setenv('FETCHED', json.dumps({'s0': 'value'}))
    monkeypatch.setenv('EXPORT_ENV', 'false')

    gcp_secrets.main_extract()

    assert not env.exists()


def test_mask(capsys):
    gcp_secrets.mask('{\r\nlong-line\rab\n100%25\n')
    assert capsys.readouterr().out.splitlines() == [
        '::add-mask::long-line',
        '::add-mask::100%2525',
    ]


def test_mask_min_length(capsys):
    gcp_secrets.mask('ab', min_mask_length=1)
    assert capsys.readouterr().out == '::add-mask::ab\n'


def test_main_extract_non_ascii(tmp_path, monkeypatch):
    out = tmp_path / 'out'
    monkeypatch.setenv('GITHUB_OUTPUT', str(out))
    monkeypatch.setenv('SECRETS_SPEC', 'p/key')
    monkeypatch.setenv('FETCHED', json.dumps({'s0': 'pässwört'}))
    monkeypatch.setenv('EXPORT_ENV', 'false')

    gcp_secrets.main_extract()

    assert '"pässwört"' in out.read_text()


def test_extract_yaml_date():
    pytest.importorskip('yaml')
    requests = gcp_secrets.parse_spec('p/creds expires')
    assert gcp_secrets.extract(requests, {'s0': 'expires: 2026-01-01\n'}) == {
        'expires': '2026-01-01',
    }


@pytest.mark.parametrize('payload', [
    'password: !!int SensitiveToken123\n',  # PyYAML raises ValueError quoting the value
    '{not: [valid SensitiveToken123',
])
def test_extract_parse_error_does_not_leak(payload):
    pytest.importorskip('yaml')
    requests = gcp_secrets.parse_spec('p/creds password')
    with pytest.raises(gcp_secrets.SpecError) as exc_info:
        gcp_secrets.extract(requests, {'s0': payload})
    assert 'SensitiveToken123' not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__


def test_main_does_not_leak_unexpected_errors(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('GITHUB_OUTPUT', str(tmp_path / 'out'))
    monkeypatch.setenv('SECRETS_SPEC', 'p/creds password')
    monkeypatch.setenv('FETCHED', json.dumps({'s0': '{"password": "SensitiveToken123"}'}))

    def boom(**kwargs):
        raise ValueError('SensitiveToken123')
    monkeypatch.setattr(gcp_secrets, 'extract', boom)

    with pytest.raises(SystemExit):
        gcp_secrets.main('extract')

    captured = capsys.readouterr()
    assert 'SensitiveToken123' not in captured.out + captured.err
    assert '::error::unexpected ValueError' in captured.out


def test_main_reports_spec_errors(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('GITHUB_OUTPUT', str(tmp_path / 'out'))
    monkeypatch.setenv('SECRETS_SPEC', 'p/creds missing')
    monkeypatch.setenv('FETCHED', json.dumps({'s0': '{"password": "x"}'}))

    with pytest.raises(SystemExit):
        gcp_secrets.main('extract')

    assert "::error::field 'missing' not found in p/creds" in capsys.readouterr().out
