# SPDX-FileCopyrightText: Contributors to the Gardener project
#
# SPDX-License-Identifier: Apache-2.0
import json
import os
import unittest.mock as mock

import pytest

import sbom.gomodversions as sgv


_ETCD_REVISION = '62d8759b7d5dbc9b3694f89d54170a55726bb485'
_PROM_REVISION = '51cc33a31bf3bd83dd22b1ae6efaf26e199194d9'


def _component(name, version, path, main_module=None):
    return {
        'name': name,
        'version': version,
        'purl': f'pkg:golang/{name}' + (f'@{version}' if version != 'UNKNOWN' else ''),
        'bom-ref': f'pkg:golang/{name}?package-id=1234',
        'properties': [
            {'name': 'syft:location:0:path', 'value': path},
            {'name': 'syft:metadata:mainModule', 'value': main_module or name},
        ],
    }


def _binary(main_module, main_version, path, revision, dependency):
    return {
        'binary': path,
        'main_module': {'path': main_module, 'version': main_version},
        'settings': {'vcs.modified': 'false', 'vcs.revision': revision},
        'deps': [dependency],
    }


def _origin(revision, reference, subdir):
    return {
        'Hash': revision,
        'Ref': reference,
        'Subdir': subdir,
    }


def _sboms(module, main_module, path, main_version):
    cdx = {
        'components': [
            _component(module, 'UNKNOWN', path, main_module),
            _component(main_module, main_version, path),
        ],
        'dependencies': [{
            'ref': f'pkg:golang/{module}?package-id=1234',
            'dependsOn': [f'pkg:golang/{main_module}@{main_version}?package-id=1234'],
        }],
    }
    spdx = {
        'packages': [{
            'name': module,
            'versionInfo': 'UNKNOWN',
            'sourceInfo': f'acquired package info from go module information: {path}',
            'externalRefs': [
                {'referenceType': 'cpe23Type', 'referenceLocator': 'cpe:unchanged'},
                {'referenceType': 'purl', 'referenceLocator': f'pkg:golang/{module}'},
            ],
        }],
    }
    return json.dumps(spdx).encode(), json.dumps(cdx).encode()


def _enrich(spdx, cdx, binary, origin):
    return sgv.enrich_sboms(
        spdx_bytes=spdx,
        cdx_bytes=cdx,
        binaries=[binary],
        origin_lookup=lambda module, version: origin.get((module, version)),
    )


def test_recovers_tagged_nested_module_from_main_version():
    module = 'github.com/prometheus-operator/prometheus-operator/pkg/apis/monitoring'
    main = 'github.com/prometheus-operator/prometheus-operator'
    spdx, cdx = _sboms(module, main, '/bin/operator', 'v0.93.1')
    binary = _binary(main, 'v0.93.1', '/bin/operator', _PROM_REVISION, {
        'path': module,
        'version': 'v0.93.0',
        'replace': {'path': './pkg/apis/monitoring', 'version': '(devel)'},
    })
    origin = {
        (module, 'v0.93.1'): _origin(
            _PROM_REVISION,
            'refs/tags/pkg/apis/monitoring/v0.93.1',
            'pkg/apis/monitoring',
        ),
    }

    spdx, cdx, recovered = _enrich(spdx, cdx, binary, origin)

    component = json.loads(cdx)['components'][0]
    assert [item['version'] for item in recovered] == ['v0.93.1']
    assert component['purl'] == f'pkg:golang/{module}@v0.93.1'
    assert component['bom-ref'] == f'pkg:golang/{module}@v0.93.1?package-id=1234'
    assert component['properties'][-1] == {
        'name': 'gardener.cloud/sbom/go-version-evidence',
        'value': f'refs/tags/pkg/apis/monitoring/v0.93.1@{_PROM_REVISION}',
    }
    assert json.loads(cdx)['dependencies'][0]['ref'] == component['bom-ref']
    package = json.loads(spdx)['packages'][0]
    assert package['versionInfo'] == 'v0.93.1'
    assert package['externalRefs'] == [
        {'referenceType': 'cpe23Type', 'referenceLocator': 'cpe:unchanged'},
        {'referenceType': 'purl', 'referenceLocator': f'pkg:golang/{module}@v0.93.1'},
    ]


def test_recovers_original_version_when_main_is_devel():
    module = 'go.etcd.io/etcd/api/v3'
    main = 'go.etcd.io/etcd/server/v3'
    main_version = 'v0.0.0-20260213182514-62d8759b7d5d'
    spdx, cdx = _sboms(module, main, '/usr/local/bin/etcd', main_version)
    binary = _binary(main, '(devel)', '/usr/local/bin/etcd', _ETCD_REVISION, {
        'path': module,
        'version': 'v3.5.27',
        'replace': {'path': '../api', 'version': '(devel)'},
    })

    spdx, cdx, recovered = _enrich(spdx, cdx, binary, {
        (module, 'v3.5.27'): _origin(
            _ETCD_REVISION,
            'refs/tags/api/v3.5.27',
            'api',
        ),
    })

    assert [item['version'] for item in recovered] == ['v3.5.27']
    assert json.loads(cdx)['components'][0]['version'] == 'v3.5.27'
    assert json.loads(spdx)['packages'][0]['versionInfo'] == 'v3.5.27'


def test_main_version_is_not_copied_without_nested_module_tag():
    module = 'github.com/example/project/pkg/api'
    main = 'github.com/example/project'
    spdx, cdx = _sboms(module, main, '/operator', 'v1.2.4')
    binary = _binary(main, 'v1.2.4', '/operator', _PROM_REVISION, {
        'path': module,
        'version': 'v1.2.3',
        'replace': {'path': './pkg/api', 'version': '(devel)'},
    })
    origin = {}
    lookups = []

    def lookup(module, version):
        lookups.append((module, version))
        return origin.get((module, version))

    spdx_after, cdx_after, recovered = sgv.enrich_sboms(
        spdx_bytes=spdx,
        cdx_bytes=cdx,
        binaries=[binary],
        origin_lookup=lookup,
    )

    assert recovered == []
    assert spdx_after == spdx
    assert cdx_after == cdx
    assert lookups == [(module, 'v1.2.4'), (module, 'v1.2.3')]


@pytest.mark.parametrize('changes', [
    {'settings': {'vcs.modified': 'true', 'vcs.revision': _PROM_REVISION}},
    {'settings': {'vcs.modified': 'false'}},
    {'replace': {'path': 'github.com/example/fork', 'version': 'v1.0.0'}},
    {'replace': {'path': '/somewhere/pkg/api', 'version': '(devel)'}},
])
def test_unverified_replacement_stays_unknown(changes):
    module = 'github.com/example/project/pkg/api'
    main = 'github.com/example/project'
    spdx, cdx = _sboms(module, main, '/operator', 'v1.2.3')
    binary = _binary(main, 'v1.2.3', '/operator', _PROM_REVISION, {
        'path': module,
        'version': 'v1.2.3',
        'replace': {'path': './pkg/api', 'version': '(devel)'},
    })
    binary.update({key: value for key, value in changes.items() if key != 'replace'})
    if 'replace' in changes:
        binary['deps'][0]['replace'] = changes['replace']
    origin = {
        (module, 'v1.2.3'): _origin(
            _PROM_REVISION,
            'refs/tags/pkg/api/v1.2.3',
            'pkg/api',
        ),
    }

    assert _enrich(spdx, cdx, binary, origin)[2] == []


def test_different_binary_versions_are_not_combined():
    module = 'github.com/example/project/pkg/api'
    main = 'github.com/example/project'
    component = _component(module, 'UNKNOWN', '/one', main)
    component['properties'].append({'name': 'syft:location:1:path', 'value': '/two'})
    document = {'components': [component]}

    def binary(path, revision):
        return _binary(main, '(devel)', path, revision, {
            'path': module,
            'version': f'v1.2.{1 if path == "/one" else 2}',
            'replace': {'path': './pkg/api', 'version': '(devel)'},
        })

    origin = {
        (module, 'v1.2.1'): _origin(_PROM_REVISION, 'ignored', 'pkg/api'),
        (module, 'v1.2.2'): _origin(_ETCD_REVISION, 'ignored', 'pkg/api'),
    }
    recoveries = sgv._enrich_cyclonedx(
        document,
        [binary('/one', _PROM_REVISION), binary('/two', _ETCD_REVISION)],
        lambda name, version: origin[name, version],
    )

    assert recoveries == []
    assert document['components'][0]['version'] == 'UNKNOWN'


def test_module_version_origin_validates_tag_and_module_directive():
    revision = 'a' * 40
    information = {
        'Version': 'v1.2.3',
        'Origin': {
            'Hash': revision,
            'Ref': 'refs/tags/v1.2.3',
            'VCS': 'git',
            'URL': 'https://example.com/acme/mod',
        },
    }
    responses = {
        'https://proxy.example/!example.com/!acme/!mod/@v/v1.2.3.info': mock.Mock(
            status_code=200,
            json=lambda: information,
        ),
        'https://proxy.example/!example.com/!acme/!mod/@v/v1.2.3.mod': mock.Mock(
            status_code=200,
            text='module Example.com/Acme/Mod\n\ngo 1.24\n',
        ),
    }

    origin = sgv._module_version_origin(
        module='Example.com/Acme/Mod',
        version='v1.2.3',
        http_get=lambda url, timeout: responses[url],
        proxy_base_url='https://proxy.example',
    )

    assert origin['Hash'] == revision


def test_missing_module_version_is_not_an_error():
    response = mock.Mock(status_code=404)
    assert sgv._module_version_origin(
        module='example.com/module',
        version='v0.0.0',
        http_get=lambda url, timeout: response,
        proxy_base_url='https://proxy.example',
    ) is None


def test_scan_image_enriches_sboms_before_cbom_push_and_reuses_go_scan(
    monkeypatch,
    tmp_path,
):
    import sbom.inject as sinj

    monkeypatch.delenv('SYFT_GOLANG_MAIN_MODULE_VERSION_FROM_CONTENTS', raising=False)
    module = 'go.etcd.io/etcd/api/v3'
    main = 'go.etcd.io/etcd/server/v3'
    spdx, cdx = _sboms(module, main, '/usr/local/bin/etcd', '(devel)')
    binary = _binary(main, '(devel)', '/usr/local/bin/etcd', _ETCD_REVISION, {
        'path': module,
        'version': 'v3.5.27',
        'replace': {'path': '../api', 'version': '(devel)'},
    })
    origin = _origin(_ETCD_REVISION, 'refs/tags/api/v3.5.27', 'api')

    def run_syft(command, **kwargs):
        assert kwargs['env']['SYFT_GOLANG_MAIN_MODULE_VERSION_FROM_CONTENTS'] == 'true'
        for flag, output in zip(command[3::2], command[4::2]):
            assert flag == '-o'
            format_name = output.split('@')[0].split('=')[0]
            path = output.split('=', 1)[1]
            with open(path, 'wb') as f:
                f.write(spdx if format_name == 'spdx-json' else cdx)
        return mock.Mock()

    def run_cbomkit(**kwargs):
        with open(kwargs['cdx_bom_path'], 'rb') as f:
            cbom_input = json.load(f)
        assert cbom_input['components'][0]['version'] == 'v3.5.27'
        with open(kwargs['out_path'], 'wb') as f:
            f.write(b'{}')

    sbom_pushes = mock.Mock(return_value=('spdx-digest', 'cdx-digest'))
    go_scan = mock.Mock(return_value=([binary], []))
    enrich_sboms = sinj.sgmv.enrich_sboms

    def enrich_with_origin(**kwargs):
        return enrich_sboms(
            **kwargs,
            origin_lookup=lambda name, version: origin,
        )
    monkeypatch.setattr(sinj.subprocess, 'run', run_syft)
    monkeypatch.setattr(sinj, '_run_cbomkit_theia', run_cbomkit)
    monkeypatch.setattr(sinj, '_oci_file_reader', lambda *args: (None, None))
    monkeypatch.setattr(sinj, '_cbomkit_theia_version', lambda: 'test')
    monkeypatch.setattr(sinj.scbe, 'enrich', lambda data, **kwargs: data)
    monkeypatch.setattr(sinj.soci, 'push_sbom_referrers', sbom_pushes)
    monkeypatch.setattr(sinj.scbom, 'push_cbom_referrer', lambda **kwargs: 'cbom-digest')
    monkeypatch.setattr(sinj.sgbi, 'lookup_referrer', lambda *args: None)
    monkeypatch.setattr(sinj, 'scan_go_settings', go_scan)
    monkeypatch.setattr(sinj.sgmv, 'enrich_sboms', enrich_with_origin)
    monkeypatch.setattr(sinj.sgob, 'infer_from_cdx', lambda data: {
        'module_count': 1,
        'algorithms': {},
        'protocols': {},
    })
    monkeypatch.setattr(sinj.sgob, 'build_inferred_cbom', lambda **kwargs: b'{}')
    monkeypatch.setattr(sinj.snodec, 'infer_from_node', lambda **kwargs: None)
    monkeypatch.setattr(sinj.sboring, 'scan_binaries', lambda files: None)
    monkeypatch.setattr(sinj.sgbi, 'push_referrer', lambda **kwargs: 'go-digest')

    result = sinj.scan_image(
        image_ref='registry.example.com/etcd@sha256:' + 'a' * 64,
        oci_client=mock.Mock(),
        tmpdir=os.fspath(tmp_path),
        tool_ver='test',
    )

    assert result[:2] != (spdx, cdx)
    assert json.loads(result[0])['packages'][0]['versionInfo'] == 'v3.5.27'
    assert json.loads(result[1])['components'][0]['version'] == 'v3.5.27'
    assert json.loads(sbom_pushes.call_args.kwargs['cdx_bytes'])['components'][0][
        'version'
    ] == 'v3.5.27'
    go_scan.assert_called_once()
