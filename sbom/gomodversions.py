# SPDX-FileCopyrightText: Contributors to the Gardener project
#
# SPDX-License-Identifier: Apache-2.0
import fnmatch
import json
import os
import posixpath
import re
import shlex
import urllib.parse

import requests


_UNKNOWN_VERSIONS = frozenset({'', '(devel)', 'NOASSERTION', 'UNKNOWN', 'unknown'})
_MAJOR_SUFFIX = re.compile(r'/v(?:[2-9]|[1-9]\d+)$')
_SOURCE_INFO_PREFIX = 'acquired package info from go module information: '
_VERSION_EVIDENCE_PROPERTY = 'gardener.cloud/sbom/go-version-evidence'


def _module_base(module):
    return _MAJOR_SUFFIX.sub('', module)


def _proxy_base_url():
    proxy = (os.environ.get('GOPROXY') or 'https://proxy.golang.org').split(',')[0]
    proxy = proxy.split('|')[0].rstrip('/')
    if proxy in ('', 'direct', 'off'):
        return None
    parsed = urllib.parse.urlparse(proxy)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise ValueError(f'unsupported Go module proxy: {proxy}')
    return proxy


def _module_is_private(module):
    patterns = ','.join((
        os.environ.get('GONOPROXY', ''),
        os.environ.get('GOPRIVATE', ''),
    ))
    return any(
        fnmatch.fnmatchcase(module, pattern)
        or fnmatch.fnmatchcase(module, f'{pattern}/*')
        for pattern in patterns.split(',')
        if pattern
    )


def _escaped_module_path(module):
    return '/'.join(
        urllib.parse.quote(
            ''.join(
                f'!{char.lower()}' if char.isupper() else char
                for char in part.replace('!', '!!')
            ),
            safe='!',
        )
        for part in module.split('/')
    )


def _module_directive(mod_contents):
    for line in mod_contents.splitlines():
        fields = shlex.split(line.split('//', 1)[0])
        if len(fields) == 2 and fields[0] == 'module':
            return fields[1]
    return None


def _module_version_origin(
    module,
    version,
    http_get=requests.get,
    proxy_base_url=None,
):
    '''
    Return a module's exact tag origin, or None if that version has no tag.
    Unexpected HTTP responses and transport errors are deliberately propagated.
    '''
    if _module_is_private(module):
        return None
    proxy_base_url = proxy_base_url or _proxy_base_url()
    if proxy_base_url is None:
        return None
    encoded_version = urllib.parse.quote(
        ''.join(
            f'!{char.lower()}' if char.isupper() else char
            for char in version.replace('!', '!!')
        ),
        safe='!',
    )
    url = f'{proxy_base_url}/{_escaped_module_path(module)}/@v/{encoded_version}'
    response = http_get(f'{url}.info', timeout=(10, 30))
    if response.status_code in (404, 410):
        return None
    response.raise_for_status()
    information = response.json()
    if information.get('Version') != version:
        return None
    origin = information.get('Origin') or {}
    subdir = origin.get('Subdir', '').strip('/')
    origin['Subdir'] = subdir
    if origin.get('Ref') != f'refs/tags/{posixpath.join(subdir, version)}':
        return None
    if origin.get('VCS') != 'git':
        return None
    repository = urllib.parse.urlparse(origin.get('URL', ''))
    if repository.scheme != 'https' or not repository.hostname or repository.username:
        return None
    if not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', origin.get('Hash', '')):
        return None
    module_base = _module_base(module)
    if subdir and not module_base.endswith(f'/{subdir}'):
        return None
    response = http_get(f'{url}.mod', timeout=(10, 30))
    response.raise_for_status()
    if _module_directive(response.text) != module:
        return None
    return origin


def _locations(component) -> set[str]:
    properties = component.get('properties', ())
    if isinstance(properties, dict):
        properties = [{'name': name, 'value': value} for name, value in properties.items()]
    locations = set()
    for prop in properties:
        if re.fullmatch(r'syft:location:\d+:path', prop.get('name', '')):
            location = prop.get('value')
            if isinstance(location, str):
                locations.add(location)
    for occurrence in component.get('evidence', {}).get('occurrences', ()):
        location = occurrence.get('location')
        if isinstance(location, str):
            locations.add(location)
    return locations


def _properties(component):
    properties = component.get('properties', ())
    if isinstance(properties, dict):
        return properties
    return {
        prop.get('name'): prop.get('value')
        for prop in properties
        if prop.get('name')
    }


def _source_path_matches(main_module, dependency, replacement, origin):
    replacement_path = replacement.get('path', '')
    if not (
        replacement_path in ('.', '..')
        or replacement_path.startswith(('./', '../'))
    ):
        return False
    subdir = origin['Subdir'].strip('/')
    dependency_base = _module_base(dependency)
    source_root = dependency_base.removesuffix(f'/{subdir}') if subdir else dependency_base
    main_base = _module_base(main_module)
    if main_base == source_root:
        main_subdir = ''
    elif main_base.startswith(f'{source_root}/'):
        main_subdir = main_base[len(source_root) + 1:]
    else:
        return False
    return posixpath.normpath(posixpath.join(main_subdir, replacement_path)) == subdir


def _verified_replacement_version(binary, dependency, main_versions, lookup_origin):
    settings = binary.get('settings', {})
    revision = settings.get('vcs.revision', '')
    if (
        settings.get('vcs.modified') != 'false'
        or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', revision)
        or not dependency.get('replace')
    ):
        return None
    module = dependency['path']
    main_module = binary['main_module']['path']
    original_version = dependency.get('version', '')
    candidates = [*main_versions, original_version]
    for version in dict.fromkeys(candidates):
        if version in _UNKNOWN_VERSIONS or version.endswith('+dirty'):
            continue
        origin = lookup_origin(module, version)
        if (
            origin is not None
            and origin['Hash'] == revision
            and _source_path_matches(main_module, module, dependency['replace'], origin)
        ):
            return {
                'version': version,
                'revision': revision,
                'reference': origin['Ref'],
                'original-version': original_version,
            }
    return None


def _purl_with_version(purl, version):
    scheme, separator, rest = purl.partition(':')
    if separator != ':' or not rest.startswith('golang/'):
        raise ValueError(f'expected a Go purl, got {purl!r}')
    package, qualifier_separator, qualifiers = rest.partition('?')
    package = package.rsplit('@', 1)[0]
    return (
        f'{scheme}:{package}@{urllib.parse.quote(version, safe='')}'
        f'{qualifier_separator}{qualifiers}'
    )


def _enrich_cyclonedx(document, binaries, lookup_origin):
    binaries_by_path = {binary['binary']: binary for binary in binaries}
    components = document.get('components', ())
    main_versions_by_path = {}
    for component in components:
        if component.get('version') in _UNKNOWN_VERSIONS:
            continue
        for path in _locations(component):
            binary = binaries_by_path.get(path)
            if binary and component.get('name') == binary['main_module']['path']:
                main_versions_by_path.setdefault(path, []).append(component['version'])

    recoveries = []
    for component in components:
        if (
            component.get('version') not in _UNKNOWN_VERSIONS
            or not (component.get('purl') or '').startswith('pkg:golang/')
        ):
            continue
        main_module = _properties(component).get('syft:metadata:mainModule')
        evidence = []
        for path in sorted(_locations(component)):
            binary = binaries_by_path.get(path)
            if not binary or binary['main_module']['path'] != main_module:
                continue
            dependency = next(
                (
                    dependency for dependency in binary.get('deps', ())
                    if dependency['path'] == component.get('name')
                ),
                None,
            )
            if dependency is None:
                continue
            recovered = _verified_replacement_version(
                binary=binary,
                dependency=dependency,
                main_versions=[binary['main_module'].get('version', '')]
                + main_versions_by_path.get(path, []),
                lookup_origin=lookup_origin,
            )
            if recovered:
                evidence.append({**recovered, 'path': path})
        if not evidence or len({item['version'] for item in evidence}) != 1:
            continue
        paths = {path for path in _locations(component) if path in binaries_by_path}
        if {item['path'] for item in evidence} != paths:
            continue
        recovered = evidence[0]
        old_purl = component['purl']
        old_bom_ref = component.get('bom-ref')
        new_purl = _purl_with_version(old_purl, recovered['version'])
        component['version'] = recovered['version']
        component['purl'] = new_purl
        if old_bom_ref == old_purl:
            component['bom-ref'] = new_purl
        elif old_bom_ref and old_bom_ref.startswith(f'{old_purl}?'):
            component['bom-ref'] = f'{new_purl}?{old_bom_ref.split("?", 1)[1]}'
        properties = component.setdefault('properties', [])
        if isinstance(properties, dict):
            properties[_VERSION_EVIDENCE_PROPERTY] = (
                f'{recovered["reference"]}@{recovered["revision"]}'
            )
        else:
            properties.append({
                'name': _VERSION_EVIDENCE_PROPERTY,
                'value': f'{recovered["reference"]}@{recovered["revision"]}',
            })
        recoveries.append({
            'name': component['name'],
            'version': recovered['version'],
            'paths': sorted({item['path'] for item in evidence}),
            'reference': recovered['reference'],
            'revision': recovered['revision'],
            'old-bom-ref': old_bom_ref,
            'new-bom-ref': component.get('bom-ref'),
        })
    ref_updates = {
        recovery['old-bom-ref']: recovery['new-bom-ref']
        for recovery in recoveries
        if recovery['old-bom-ref'] != recovery['new-bom-ref']
    }
    for dependency in document.get('dependencies', ()):
        dependency['ref'] = ref_updates.get(dependency.get('ref'), dependency.get('ref'))
        if depends_on := dependency.get('dependsOn'):
            dependency['dependsOn'] = [
                ref_updates.get(ref, ref)
                for ref in depends_on
            ]
    return recoveries


def _spdx_source_paths(package):
    source_info = package.get('sourceInfo', '')
    if not source_info.startswith(_SOURCE_INFO_PREFIX):
        return set()
    return set(source_info[len(_SOURCE_INFO_PREFIX):].split(', '))


def _enrich_spdx(document, recoveries):
    for package in document.get('packages', ()):
        if package.get('versionInfo') not in _UNKNOWN_VERSIONS:
            continue
        for recovery in recoveries:
            if (
                package.get('name') == recovery['name']
                and _spdx_source_paths(package) & set(recovery['paths'])
            ):
                package['versionInfo'] = recovery['version']
                for reference in package.get('externalRefs', ()):
                    if reference.get('referenceType') == 'purl':
                        reference['referenceLocator'] = _purl_with_version(
                            reference['referenceLocator'],
                            recovery['version'],
                        )


def has_unknown_go_versions(cdx_bytes):
    document = json.loads(cdx_bytes)
    return any(
        component.get('version') in _UNKNOWN_VERSIONS
        and (component.get('purl') or '').startswith('pkg:golang/')
        for component in document.get('components', ())
    )


def enrich_sboms(
    spdx_bytes,
    cdx_bytes,
    binaries,
    origin_lookup=_module_version_origin,
):
    '''Recover exact versions of clean, locally replaced Go modules in both formats.'''
    document = json.loads(cdx_bytes)
    lookup_cache = {}

    def lookup_origin(module, version):
        if (module, version) not in lookup_cache:
            lookup_cache[module, version] = origin_lookup(module, version)
        return lookup_cache[module, version]

    recoveries = _enrich_cyclonedx(document, binaries, lookup_origin)
    if recoveries:
        spdx_document = json.loads(spdx_bytes)
        _enrich_spdx(spdx_document, recoveries)
        spdx_bytes = json.dumps(spdx_document).encode()
        cdx_bytes = json.dumps(document).encode()
    return spdx_bytes, cdx_bytes, recoveries
