import argparse
import os
import subprocess

import requests


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ('git', '--no-replace-objects', *args),
        check=True,
        capture_output=True,
        text=True,
    )


def create_release_tag(
    tag_ref: str,
    commit: str,
    repository: str,
    token: str,
    api_url: str,
) -> None:
    if not tag_ref.startswith('refs/tags/'):
        raise ValueError(f'not a tag ref: {tag_ref!r}')
    git('check-ref-format', tag_ref)
    oid = git('rev-parse', '--verify', '--end-of-options', f'{commit}^{{commit}}').stdout.strip()

    # Creating a ref is atomic and fails if it already exists, even at the same SHA.
    # Unlike an up-to-date git push, that failure must stop this run before publication.
    with requests.post(
        f'{api_url.rstrip("/")}/repos/{repository}/git/refs',
        headers={
            'Authorization': f'Bearer {token}',
            'Accept': 'application/vnd.github+json',
        },
        json={'ref': tag_ref, 'sha': oid},
        timeout=30,
    ) as response:
        response.raise_for_status()
        result = response.json()
        if (
            response.status_code != 201
            or result.get('ref') != tag_ref
            or (result.get('object') or {}).get('sha') != oid
        ):
            raise ValueError(f'unexpected response while creating release tag {tag_ref}')


def main() -> None:
    parser = argparse.ArgumentParser(
        description='Create a release tag before publishing its descriptor',
    )
    parser.add_argument('--tag-ref', required=True)
    parser.add_argument('--commit', required=True)
    parsed = parser.parse_args()
    create_release_tag(
        tag_ref=parsed.tag_ref,
        commit=parsed.commit,
        repository=os.environ['GITHUB_REPOSITORY'],
        token=os.environ['GITHUB_TOKEN'],
        api_url=os.environ['GITHUB_API_URL'],
    )


if __name__ == '__main__':
    main()
