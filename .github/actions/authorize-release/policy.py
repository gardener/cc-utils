import json
import os
import typing
import urllib.parse

import requests


def validate_policy(
    event_name: str,
    ref: str,
    ref_type: str,
    default_branch: str,
    environment: dict[str, typing.Any],
    branch_policies: dict[str, typing.Any],
) -> None:
    if (
        event_name != 'workflow_dispatch'
        or not default_branch
        or ref_type != 'branch'
        or ref != f'refs/heads/{default_branch}'
    ):
        raise ValueError('releases require a manual dispatch on the default branch')

    reviews = [
        rule for rule in environment.get('protection_rules', [])
        if rule.get('type') == 'required_reviewers'
    ]
    if not any(
        rule.get('reviewers') and rule.get('prevent_self_review') is True for rule in reviews
    ):
        raise ValueError('release environment must require reviewers and prevent self-review')

    policy = environment.get('deployment_branch_policy') or {}
    if policy.get('custom_branch_policies') is not True:
        raise ValueError('release environment must explicitly restrict deployment branches')
    allowed = branch_policies.get('branch_policies', [])
    if (
        branch_policies.get('total_count') != 1
        or len(allowed) != 1
        or allowed[0].get('name') != default_branch
        or allowed[0].get('type') != 'branch'
    ):
        raise ValueError('release environment must allow only the default branch, not tags')


def main() -> None:
    with open(os.environ['GITHUB_EVENT_PATH']) as f:
        event = json.load(f)
    repository = os.environ['GITHUB_REPOSITORY']
    api_url = os.environ['GITHUB_API_URL'].rstrip('/')
    parsed_api_url = urllib.parse.urlparse(api_url)
    if parsed_api_url.scheme != 'https' or not parsed_api_url.netloc:
        raise ValueError('GitHub API URL must use HTTPS')
    token = os.environ['GH_TOKEN']

    def get(
        path: str,
    ) -> dict[str, typing.Any]:
        with requests.get(
            f'{api_url}/repos/{repository}/{path}',
            headers={
                'Authorization': f'Bearer {token}',
                'Accept': 'application/vnd.github+json',
            },
            timeout=30,
        ) as response:
            response.raise_for_status()
            return response.json()

    # Read the current repository policy, not a caller-supplied branch allowlist.
    default_branch = get('')['default_branch']
    environment = get('environments/release')
    branch_policies = get('environments/release/deployment-branch-policies?per_page=100')
    validate_policy(
        event_name=os.environ['GITHUB_EVENT_NAME'],
        ref=os.environ['GITHUB_REF'],
        ref_type=os.environ['GITHUB_REF_TYPE'],
        default_branch=default_branch,
        environment=environment,
        branch_policies=branch_policies,
    )
    if event.get('repository', {}).get('full_name') != repository:
        raise ValueError('release event repository does not match the current repository')
    print('release policy validated')


if __name__ == '__main__':
    main()
