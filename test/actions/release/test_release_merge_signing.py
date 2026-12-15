# SPDX-FileCopyrightText: Contributors to the Gardener project
#
# SPDX-License-Identifier: Apache-2.0

import importlib.util
import os
import pathlib
import re
import subprocess
import types

import pytest
import yaml


ROOT = pathlib.Path(__file__).resolve().parents[3]
STEPS = yaml.safe_load((ROOT / '.github/actions/release/action.yaml').read_text())['runs']['steps']


def step(name):
    return next(s for s in STEPS if s.get('name') == name)


def git(repo, *args):
    return subprocess.check_output(('git', '-C', str(repo), *args), text=True).strip()


@pytest.fixture
def repository(tmp_path, monkeypatch):
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', os.devnull)
    repo = tmp_path / 'repo'
    remote = tmp_path / 'remote.git'
    git(tmp_path, 'init', '--bare', '-q', str(remote))
    git(tmp_path, 'clone', '-q', str(remote), str(repo))
    git(repo, 'config', 'user.name', 'tester')
    git(repo, 'config', 'user.email', 'tester@example.org')
    git(repo, 'config', 'commit.gpgsign', 'false')
    (repo / 'VERSION').write_text('1.2.3-dev\n')
    (repo / 'obsolete').write_text('delete during release\n')
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', 'base')
    base = git(repo, 'rev-parse', 'HEAD')
    git(repo, 'push', '-q', 'origin', 'HEAD:refs/heads/main')
    (repo / 'VERSION').write_text('1.2.3\n')
    (repo / 'obsolete').unlink()
    (repo / 'generated[1].bin').write_bytes(b'\x00\xffrelease')
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', 'release 1.2.3')
    release = git(repo, 'rev-parse', 'HEAD')
    git(repo, 'push', '-q', 'origin', 'HEAD:refs/tags/1.2.3')
    return types.SimpleNamespace(
        repo=repo, remote=remote, base=base, release=release, tmp=tmp_path,
        context={
            'steps.preprocess.outputs.orig-ref': release,
            'steps.preprocess.outputs.version': '1.2.3',
            'inputs.release-commit-target': 'branch',
            'github.ref': 'refs/heads/main',
            'github.ref_name': 'main',
        },
    )


def advance(repository, *, conflict=False):
    git(repository.repo, 'checkout', '-q', '-B', 'main', repository.base)
    (repository.repo / 'concurrent').write_text('preserve this change\n')
    if conflict:
        (repository.repo / 'VERSION').write_text('2.0.0-dev\n')
    git(repository.repo, 'add', '-A')
    git(repository.repo, 'commit', '-qm', 'concurrent update')
    tip = git(repository.repo, 'rev-parse', 'HEAD')
    git(repository.repo, 'push', '-q', 'origin', 'HEAD:refs/heads/main')
    git(repository.repo, 'checkout', '-q', '--detach', repository.release)
    return tip


def render(value, context):
    return re.sub(r'\$\{\{(.*?)\}\}', lambda m: context.get(m[1].strip(), ''), value)


def run(repository, name, *, check=True):
    output = repository.tmp / 'github-output'
    output.write_text('')
    result = subprocess.run(
        ('bash', '-e', '-o', 'pipefail', '-c', render(step(name)['run'], repository.context)),
        cwd=repository.repo, env=dict(os.environ, GITHUB_OUTPUT=str(output)),
        capture_output=True, text=True, check=check,
    )
    values = {}
    lines = iter(output.read_text().splitlines())
    for line in lines:
        if '<<' in line:
            key, delimiter = line.split('<<', 1)
            content = []
            for part in lines:
                if part == delimiter:
                    break
                content.append(part)
            values[key] = '\n'.join(content)
        else:
            key, value = line.split('=', 1)
            values[key] = value
    return result, values


def test_fallback_uses_signed_worktree_commit_with_expected_branch_tip():
    prepare = step('push release-commit')
    signing = step('sign release-merge changes')
    assert prepare['id'] == 'push-release-commit'
    assert signing['uses'] == 'gardener/cc-utils/.github/actions/signed-commit@master'
    assert signing['if'] == "${{ steps.push-release-commit.outputs.merge-required == 'true' }}"
    assert signing['with'] == {
        'token': '${{ inputs.git-push-token || inputs.github-token }}',
        'branch': '${{ github.ref_name }}',
        'expected-head-oid': '${{ steps.push-release-commit.outputs.branch-tip }}',
        'paths': '${{ steps.push-release-commit.outputs.paths }}',
        'message': 'merge back from release ${{ steps.preprocess.outputs.version }}',
    }
    assert STEPS.index(prepare) < STEPS.index(signing) < STEPS.index(
        step('cleanup release-merge worktree'),
    ) < STEPS.index(step('create github-release'))
    assert step('cleanup release-merge worktree')['if'] == (
        "${{ always() && steps.push-release-commit.outputs.merge-required == 'true' }}"
    )


def test_fast_forward_push_needs_no_merge_signing(repository):
    _, outputs = run(repository, 'push release-commit')
    assert 'merge-required' not in outputs
    assert git(repository.remote, 'rev-parse', 'refs/heads/main') == repository.release


def test_fallback_prepares_exact_merge_without_creating_local_commit(repository, monkeypatch):
    tip = advance(repository)
    # Literal pathspecs must exclude both arbitrary runner artifacts and wildcard lookalikes.
    (repository.repo / 'runner-artifact').write_text('do not publish\n')
    (repository.repo / 'generated1.bin').write_bytes(b'unrelated')
    _, outputs = run(repository, 'push release-commit')
    assert outputs['merge-required'] == 'true'
    assert outputs['branch-tip'] == tip
    assert set(outputs['paths'].splitlines()) == {
        ':(literal)VERSION', ':(literal)obsolete', ':(literal)generated[1].bin',
    }
    assert git(repository.repo, 'rev-parse', 'HEAD') == tip
    assert git(repository.remote, 'rev-parse', 'refs/heads/main') == tip
    assert git(repository.repo, 'rev-parse', 'MERGE_HEAD') == repository.release
    assert (repository.repo / 'concurrent').read_text() == 'preserve this change\n'
    assert (repository.repo / 'VERSION').read_text() == '1.2.3\n'
    assert not (repository.repo / 'obsolete').exists()
    tree = git(repository.repo, 'write-tree')

    spec = importlib.util.spec_from_file_location(
        'release_merge_signed_commit', ROOT / '.github/actions/signed-commit/signed_commit.py',
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.chdir(repository.repo)
    changes, signed_tree = module._prepare_changes(tip, paths=outputs['paths'].splitlines())
    assert signed_tree == tree
    assert {change.path for change in changes} == {'VERSION', 'obsolete', 'generated[1].bin'}
    assert next(change for change in changes if change.path == 'obsolete').delete
    assert next(change for change in changes if change.path == 'generated[1].bin').content == (
        b'\x00\xffrelease'
    )
    run(repository, 'cleanup release-merge worktree')
    assert git(repository.repo, 'status', '--porcelain') == (
        '?? generated1.bin\n?? runner-artifact'
    )


def test_merge_conflict_aborts_without_unsigned_commit_or_publication(repository):
    tip = advance(repository, conflict=True)
    result, outputs = run(repository, 'push release-commit')
    assert 'Warning: failed to merge' in result.stdout
    assert 'merge-required' not in outputs
    assert git(repository.repo, 'rev-parse', 'HEAD') == tip
    assert git(repository.remote, 'rev-parse', 'refs/heads/main') == tip
    assert git(repository.remote, 'rev-parse', 'refs/tags/1.2.3') == repository.release
    assert git(repository.repo, 'status', '--porcelain') == ''


def test_already_merged_release_skips_signing(repository):
    git(repository.repo, 'checkout', '-q', '-B', 'main', repository.release)
    (repository.repo / 'concurrent').write_text('newer update\n')
    git(repository.repo, 'add', '-A')
    git(repository.repo, 'commit', '-qm', 'update after release')
    tip = git(repository.repo, 'rev-parse', 'HEAD')
    git(repository.repo, 'push', '-q', 'origin', 'HEAD:refs/heads/main')
    git(repository.repo, 'checkout', '-q', '--detach', repository.release)
    _, outputs = run(repository, 'push release-commit')
    assert 'merge-required' not in outputs
    assert git(repository.repo, 'rev-parse', 'HEAD') == tip
    assert git(repository.repo, 'status', '--porcelain') == ''


def test_tag_only_release_does_not_update_source_branch(repository):
    repository.context['inputs.release-commit-target'] = 'tag'
    _, outputs = run(repository, 'push release-commit')
    assert 'merge-required' not in outputs
    assert git(repository.remote, 'rev-parse', 'refs/heads/main') == repository.base
