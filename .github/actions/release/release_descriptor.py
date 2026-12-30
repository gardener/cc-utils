'''
Reuse an OCM Component-Descriptor that an earlier attempt of the same release already published.

Only used on retries, i.e. after release_retry.py validated that the existing release tag points
at this release. If a descriptor for the component version exists and its main-source commit is
that release commit, it was published by an earlier attempt and is reused instead of failing on
"already exists". It replaces the local descriptor, so later steps (github-release and its assets)
use exactly what was published. Local blobs it references are fetched if missing locally (e.g.
after a rebuild produced different blobs). Any other existing descriptor is rejected.
'''

import argparse
import dataclasses
import hashlib
import os

import yaml

import oci.auth
import oci.client
import ocm
import ocm.retrieve
import ocm.util


def _blob_path(
    blobs_dir: str,
    digest: str,
) -> str | None:
    for candidate in (digest, digest.removeprefix('sha256:')):
        if os.path.exists(path := os.path.join(blobs_dir, candidate)):
            return path
    return None


def fetch_missing_blobs(
    component: ocm.Component,
    target_ref: str,
    blobs_dir: str,
    oci_client: oci.client.Client,
) -> None:
    for artefact in component.iter_artefacts():
        access = artefact.access
        if not isinstance(access, ocm.LocalBlobAccess):
            continue
        digest = access.localReference
        if _blob_path(blobs_dir=blobs_dir, digest=digest):
            continue

        algorithm, _, expected = digest.partition(':')
        if algorithm != 'sha256' or not expected:
            raise ValueError(f'unsupported local-blob digest {digest!r} of {artefact.name}')

        print(f'fetching published local-blob {digest} of {artefact.name}')
        response = oci_client.blob(image_reference=target_ref, digest=digest)
        path = os.path.join(blobs_dir, digest)
        sha256 = hashlib.sha256()
        with open(f'{path}.part', 'wb') as f:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                sha256.update(chunk)
                f.write(chunk)
        if sha256.hexdigest() != expected:
            os.unlink(f'{path}.part')
            raise ValueError(f'fetched local-blob {digest} has digest sha256:{sha256.hexdigest()}')
        os.rename(f'{path}.part', path)


def reuse_published_descriptor(
    component_descriptor: ocm.ComponentDescriptor,
    release_commit: str,
    blobs_dir: str,
    oci_client: oci.client.Client,
) -> ocm.ComponentDescriptor | None:
    '''
    returns the published descriptor if it belongs to `release_commit`, or None if there is none.
    '''
    component = component_descriptor.component
    if not (ocm_repo := component.current_ocm_repo):
        raise ValueError('component-descriptor has no ocm-repository (repositoryContexts)')

    published = ocm.retrieve.component_descriptor_from_oci(
        component_id=component.identity(),
        ocm_repos=(ocm_repo,),
        oci_client=oci_client,
        absent_ok=True,
    )
    if not published:
        return None

    main_source = ocm.util.main_source(published, no_source_ok=False)
    published_commit = getattr(main_source.access, 'commit', None)
    if published_commit != release_commit:
        raise ValueError(
            f'{component.name}:{component.version} was already published for commit '
            f'{published_commit!r}, not for the release commit {release_commit!r}'
        )

    if blobs_dir:
        os.makedirs(blobs_dir, exist_ok=True)
        fetch_missing_blobs(
            component=published.component,
            target_ref=ocm_repo.component_version_oci_ref(component),
            blobs_dir=blobs_dir,
            oci_client=oci_client,
        )
    return published


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--component-descriptor', required=True)
    parser.add_argument('--blobs-dir', default='')
    parser.add_argument('--release-commit', required=True)
    parsed = parser.parse_args()

    with open(parsed.component_descriptor) as f:
        component_descriptor = ocm.ComponentDescriptor.from_dict(yaml.safe_load(f))

    published = reuse_published_descriptor(
        component_descriptor=component_descriptor,
        release_commit=parsed.release_commit,
        blobs_dir=parsed.blobs_dir,
        oci_client=oci.client.Client(
            credentials_lookup=oci.auth.docker_credentials_lookup(),
        ),
    )

    if published:
        component = published.component
        print(f'reusing {component.name}:{component.version} published by an earlier attempt')
        with open(parsed.component_descriptor, 'w') as f:
            yaml.dump(
                data=dataclasses.asdict(published),
                stream=f,
                Dumper=ocm.EnumValueYamlDumper,
            )

    with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
        output.write(f'reused={"true" if published else "false"}\n')


if __name__ == '__main__':
    main()
