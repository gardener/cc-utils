# SPDX-FileCopyrightText: 2026 SAP SE or an SAP affiliate company and Gardener contributors
#
# SPDX-License-Identifier: Apache-2.0
import base64
import hashlib
import json

import pytest

import sbom.cbomenrich as scbe


def _module(h1=None, hashes=None):
    c = {'type': 'library', 'name': 'golang.org/x/net', 'version': 'v0.1.0', 'properties': []}
    if h1 is not None:
        c['properties'].append({'name': 'syft:metadata:h1Digest', 'value': h1})
    if hashes is not None:
        c['hashes'] = hashes
    return c


def _doc(*components):
    return json.dumps({'bomFormat': 'CycloneDX', 'components': list(components)}).encode()


def test_h1_digest_becomes_sha256_hash():
    raw = hashlib.sha256(b'x').digest()
    out = json.loads(scbe.add_go_module_hashes(
        _doc(_module(h1='h1:' + base64.b64encode(raw).decode()))
    ))
    assert out['components'][0]['hashes'] == [{'alg': 'SHA-256', 'content': raw.hex()}]


def test_existing_hashes_and_non_h1_untouched():
    existing = [{'alg': 'SHA-1', 'content': 'ab'}]
    doc = _doc(_module(h1='h1:AAAA', hashes=existing), _module(h1='h2:xyz'), _module())
    assert scbe.add_go_module_hashes(doc) == doc


def test_malformed_h1_raises():
    with pytest.raises(ValueError):
        scbe.add_go_module_hashes(_doc(_module(h1='h1:' + base64.b64encode(b'short').decode())))
