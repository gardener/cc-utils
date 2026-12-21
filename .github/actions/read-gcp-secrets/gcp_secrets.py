# SPDX-FileCopyrightText: Contributors to the Gardener project
#
# SPDX-License-Identifier: Apache-2.0

'''
helper for the `read-gcp-secrets` action (see action.yaml for the `secrets` syntax)
'''

import collections.abc
import dataclasses
import json
import os
import re
import secrets as pysecrets
import sys


class SpecError(Exception):
    '''
    raised for invalid specs or payloads. Messages must never contain secret values.
    '''


@dataclasses.dataclass(frozen=True)
class SecretRequest:
    secret_ref: str
    field_path: tuple[str, ...]
    name: str


def _secret_name(secret_ref: str) -> str:
    parts = secret_ref.split('/')
    if parts[0] == 'projects':
        # projects/<p>/secrets/<s>[/versions/<v>]
        return parts[3]
    # <p>/<s>[/<v>]
    return parts[1]


def _validate_secret_ref(secret_ref: str):
    parts = secret_ref.split('/')
    if parts[0] == 'projects':
        if len(parts) not in (4, 6) or parts[2] != 'secrets' or (
            len(parts) == 6 and parts[4] != 'versions'
        ):
            raise SpecError(f'invalid secret-ref: {secret_ref!r}')
    elif len(parts) not in (2, 3):
        raise SpecError(
            f'invalid secret-ref: {secret_ref!r} (expected <project>/<secret>[/<version>])'
        )
    if not all(parts):
        raise SpecError(f'invalid secret-ref (empty segment): {secret_ref!r}')


def parse_spec(spec: str) -> list[SecretRequest]:
    requests = []
    names = set()

    for raw_entry in re.split(r'[;\n]', spec):
        entry = raw_entry.strip()
        if not entry or entry.startswith('#'):
            continue

        if '|' in entry:
            selector, name = (part.strip() for part in entry.split('|', 1))
            if not name:
                raise SpecError(f'empty name in entry: {entry!r}')
        else:
            selector, name = entry, None

        tokens = selector.split()
        if len(tokens) == 1:
            secret_ref, field = tokens[0], None
        elif len(tokens) == 2:
            secret_ref, field = tokens
        else:
            raise SpecError(
                f'invalid entry: {entry!r} (expected `<secret-ref> [<field>] [| <name>]`)'
            )

        _validate_secret_ref(secret_ref)

        field_path = tuple(field.split('.')) if field else ()
        if not all(field_path):
            raise SpecError(f'invalid field-path in entry: {entry!r}')

        if not name:
            name = field_path[-1] if field_path else _secret_name(secret_ref)

        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]*', name):
            raise SpecError(
                f'invalid name {name!r} in entry: {entry!r} '
                '(allowed: letters, digits, `_` and `-`, must not start with a digit)'
            )
        if name in names:
            raise SpecError(f'duplicate name: {name!r}')
        names.add(name)

        requests.append(SecretRequest(secret_ref=secret_ref, field_path=field_path, name=name))

    if not requests:
        raise SpecError('no secrets requested')

    return requests


def fetch_ids(requests: list[SecretRequest]) -> dict[str, str]:
    '''
    maps each distinct secret-ref to an output-name for get-secretmanager-secrets
    '''
    ids = {}
    for request in requests:
        if request.secret_ref not in ids:
            ids[request.secret_ref] = f's{len(ids)}'
    return ids


def fetch_spec(requests: list[SecretRequest]) -> str:
    return '\n'.join(
        f'{fetch_id}:{secret_ref}'
        for secret_ref, fetch_id in fetch_ids(requests).items()
    )


def _parse_payload(payload: str, secret_ref: str):
    # parser exceptions may quote the payload (e.g. ValueError for `!!int <token>` in YAML),
    # so they are never chained or printed
    try:
        return json.loads(payload)
    except Exception:
        pass

    try:
        import yaml
    except ImportError:
        raise SpecError(
            f'payload of {secret_ref} is not valid JSON (and PyYAML is not available)'
        ) from None

    try:
        return yaml.safe_load(payload)
    except Exception:
        raise SpecError(f'payload of {secret_ref} is neither valid JSON nor YAML') from None


def _stringify(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list, bool, int, float, type(None))):
        return json.dumps(value, default=str)
    # e.g. dates from YAML
    return str(value)


def extract(
    requests: list[SecretRequest],
    payloads: dict[str, str],
) -> dict[str, str]:
    '''
    payloads: fetch-id -> raw payload. returns name -> value
    '''
    ids = fetch_ids(requests)
    parsed_cache = {}
    result = {}

    for request in requests:
        fetch_id = ids[request.secret_ref]
        if fetch_id not in payloads:
            raise SpecError(f'secret {request.secret_ref} was not fetched')
        payload = payloads[fetch_id]

        if not request.field_path:
            result[request.name] = payload
            continue

        if fetch_id not in parsed_cache:
            parsed_cache[fetch_id] = _parse_payload(payload, request.secret_ref)
        value = parsed_cache[fetch_id]

        for idx, key in enumerate(request.field_path):
            if isinstance(value, collections.abc.Mapping) and key in value:
                value = value[key]
            elif isinstance(value, list) and key.isdigit() and int(key) < len(value):
                value = value[int(key)]
            else:
                path = '.'.join(request.field_path[:idx + 1])
                raise SpecError(f'field {path!r} not found in {request.secret_ref}')

        result[request.name] = _stringify(value)

    return result


def _escape_command_data(data: str) -> str:
    # the runner unescapes these in workflow-command data
    return data.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')


def mask(value: str, min_mask_length: int = 4):
    # add-mask does not handle multi-line values, very short masks make logs unreadable
    for line in re.split(r'\r\n|\r|\n', value):
        if line and len(line) >= min_mask_length:
            print(f'::add-mask::{_escape_command_data(line)}')


def _write_kv(path: str, key: str, value: str):
    delimiter = f'EOF_{pysecrets.token_hex(16)}'
    with open(path, 'a') as f:
        f.write(f'{key}<<{delimiter}\n{value}\n{delimiter}\n')


def main_preprocess():
    requests = parse_spec(os.environ['SECRETS_SPEC'])
    _write_kv(os.environ['GITHUB_OUTPUT'], 'fetch-spec', fetch_spec(requests))


def main_extract():
    requests = parse_spec(os.environ['SECRETS_SPEC'])
    payloads = json.loads(os.environ['FETCHED'])
    export_env = os.environ.get('EXPORT_ENV', 'true').lower() != 'false'
    min_mask_length = int(os.environ.get('MIN_MASK_LENGTH') or 4)

    values = extract(requests=requests, payloads=payloads)

    for value in values.values():
        mask(value, min_mask_length=min_mask_length)

    _write_kv(os.environ['GITHUB_OUTPUT'], 'secrets', json.dumps(values, ensure_ascii=False))

    if export_env:
        for name, value in values.items():
            _write_kv(os.environ['GITHUB_ENV'], name, value)

    print(f'read {len(values)} value(s): {", ".join(values)}')


def main(mode: str):
    try:
        {
            'preprocess': main_preprocess,
            'extract': main_extract,
        }[mode]()
    except SpecError as se:
        print(f'::error::{se}')
        sys.exit(1)
    except Exception as e:
        # neither message nor traceback, both may contain secret values
        print(f'::error::unexpected {type(e).__name__} (details suppressed)')
        sys.exit(1)


if __name__ == '__main__':
    main(sys.argv[1])
