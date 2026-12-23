import json
import os
import pathlib
import re
import subprocess
import sys

import pytest
import yaml


_ACTION_PATH = pathlib.Path(__file__).resolve().parents[3] / (
    '.github/actions/pin-actions-and-workflows/action.yaml'
)
_ACTION = yaml.safe_load(_ACTION_PATH.read_text())
_STEPS = {step['name']: step for step in _ACTION['runs']['steps'] if 'run' in step}
_EXPRESSION = re.compile(r'\$\{\{\s*(.*?)\s*\}\}')


def _render(value, context):
    def substitute(match):
        for key in match[1].split('||'):
            if value := context.get(key.strip()):
                return value
        return ''
    return _EXPRESSION.sub(substitute, value)


def _run_steps(tmp_path, overrides=None, context_overrides=None):
    inputs = {name: cfg.get('default', '') for name, cfg in _ACTION['inputs'].items()}
    inputs['token'] = 'fake-token'
    inputs.update(overrides or {})
    action_dir = tmp_path / "action's directory"
    action_dir.mkdir()
    capture_file = tmp_path / 'arguments.json'
    stub = action_dir / 'pin.py'
    stub.write_text(
        f'#!{sys.executable}\n'
        'import json, os, sys\n'
        'with open(os.environ["CAPTURE_FILE"], "w") as f:\n'
        '    json.dump({"args": sys.argv[1:], "token": os.environ["GITHUB_TOKEN"]}, f)\n'
    )
    stub.chmod(0o755)
    workspace = tmp_path / "workspace's directory"
    workspace.mkdir()
    config_file = tmp_path / 'gitconfig'
    context = {
        **{f'inputs.{key}': value for key, value in inputs.items()},
        'github.repository_owner': 'gardener',
        'github.event.repository.name': 'cc-utils',
        'github.action_path': str(action_dir),
        'github.workspace': str(workspace),
        'steps.bundle.outputs.bundle-dir': str(tmp_path / 'generated bundle'),
        **(context_overrides or {}),
    }
    env = {
        **os.environ,
        'GITHUB_ACTION_PATH': str(action_dir),
        'GITHUB_WORKSPACE': str(workspace),
        'GIT_CONFIG_GLOBAL': str(config_file),
        'GIT_CONFIG_NOSYSTEM': '1',
        'CAPTURE_FILE': str(capture_file),
    }
    results = {}
    for name, step in _STEPS.items():
        step_env = {key: _render(value, context) for key, value in step.get('env', {}).items()}
        results[name] = subprocess.run(
            ['bash', '-c', _render(step['run'], context)],
            cwd=workspace, env=env | step_env, check=True, capture_output=True, text=True,
        )
    return json.loads(capture_file.read_text()), config_file, results, context, inputs


def test_defaults_and_generated_bundle_preserved(tmp_path):
    captured, config_file, results, context, inputs = _run_steps(tmp_path)
    assert captured == {
        'args': [
            '--repo-root', context['github.workspace'], '--own-ref', 'master',
            '--own-org', 'gardener', '--own-repo', 'cc-utils',
            '--bundle-dir', context['steps.bundle.outputs.bundle-dir'],
        ],
        'token': inputs['token'],
    }
    assert results['mask-sensitive-inputs'].stdout == '::add-mask::fake-token\n'
    for key, value in [('user.name', inputs['git-user-name']),
                       ('user.email', inputs['git-user-email'])]:
        assert subprocess.check_output(
            ['git', 'config', '--file', str(config_file), '--get', key], text=True,
        ).removesuffix('\n') == value


@pytest.mark.parametrize('input_name', [
    'own-ref', 'own-org', 'own-repo', 'bundle-dir', 'token', 'git-user-name', 'git-user-email',
])
@pytest.mark.parametrize('payload', ['quote-breakout', 'substitution', 'backticks', 'multiline'])
def test_inputs_are_data_not_shell_code(tmp_path, input_name, payload):
    marker = tmp_path / 'injected'
    value = {
        'quote-breakout': f"master'; touch '{marker}'; : '",
        'substitution': f'$(touch "{marker}")',
        'backticks': f'`touch "{marker}"`',
        'multiline': f'first\n"; touch "{marker}"; #\r\nlast',
    }[payload]
    captured, config_file, _, _, _ = _run_steps(tmp_path, {input_name: value})
    assert not marker.exists()
    if input_name == 'token':
        assert captured['token'] == value
    elif input_name.startswith('git-user-'):
        key = 'user.name' if input_name == 'git-user-name' else 'user.email'
        assert subprocess.check_output(
            ['git', 'config', '--file', str(config_file), '--get', key], text=True,
        ).removesuffix('\n') == value.replace('\r\n', '\n')
    else:
        index = captured['args'].index(f'--{input_name}')
        assert captured['args'][index + 1] == value


def test_token_mask_escapes_workflow_command_characters(tmp_path):
    _, _, results, _, _ = _run_steps(tmp_path, {'token': 'percent%\r\n::warning::fake'})
    assert results['mask-sensitive-inputs'].stdout == (
        '::add-mask::percent%25%0D%0A::warning::fake\n'
    )


def test_explicit_values_override_fallbacks(tmp_path):
    captured, _, _, _, _ = _run_steps(tmp_path, {
        'own-ref': 'refs/capture-commit', 'own-org': 'another-org', 'own-repo': 'another-repo',
        'bundle-dir': 'provided bundle',
    })
    assert captured['args'][2:] == [
        '--own-ref', 'refs/capture-commit', '--own-org', 'another-org',
        '--own-repo', 'another-repo', '--bundle-dir', 'provided bundle',
    ]


@pytest.mark.parametrize('context_key', [
    'github.repository_owner', 'github.event.repository.name', 'steps.bundle.outputs.bundle-dir',
])
def test_context_fallbacks_are_not_shell_code(tmp_path, context_key):
    marker = tmp_path / 'injected'
    value = f"fallback'; touch '{marker}'; : '"
    captured, _, _, _, _ = _run_steps(tmp_path, context_overrides={context_key: value})
    assert not marker.exists()
    assert value in captured['args']


def test_no_github_expressions_in_shell_scripts():
    for step in _STEPS.values():
        assert '${{' not in step['run']
