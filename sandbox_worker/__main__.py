"""One bounded JSON request in; one job-bound result out. Never execute caller code."""
from __future__ import annotations

import argparse
import base64
import json
import re
import sys


class ProtocolError(ValueError):
    pass


def _positive_limit(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError('limits must be integers') from exc
    if not 1 <= number <= 64 * 1024 * 1024:
        raise argparse.ArgumentTypeError('limits must be between 1 byte and 64 MiB')
    return number


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError('Duplicate JSON keys are not allowed')
        result[key] = value
    return result


def _invalid_constant(_value):
    raise ProtocolError('Non-finite JSON numbers are not allowed')


def _request(raw: bytes) -> dict:
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object,
                           parse_constant=_invalid_constant)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ProtocolError('Request must be valid UTF-8 JSON') from exc
    if not isinstance(value, dict) or set(value) != {'version', 'job_id', 'tool', 'payload'}:
        raise ProtocolError('Invalid request envelope')
    if type(value['version']) is not int or value['version'] != 1:
        raise ProtocolError('Unsupported protocol version')
    if not isinstance(value['job_id'], str) or re.fullmatch(r'[0-9a-f]{32}', value['job_id']) is None:
        raise ProtocolError('Invalid job identifier')
    if value['tool'] not in ('calculate_metrics', 'generate_pdf'):
        raise ProtocolError('Unsupported sandbox tool')
    if not isinstance(value['payload'], dict):
        raise ProtocolError('Tool payload must be an object')
    return value


def _execute(tool: str, payload: dict, pdf_max: int) -> dict:
    if tool == 'calculate_metrics':
        if set(payload) != {'dataset_id', 'dataset', 'metrics'}:
            raise ProtocolError('Invalid calculation payload fields')
        from sandbox_worker.metrics import calculate
        return calculate(payload['dataset_id'], payload['dataset'], payload['metrics'])
    if set(payload) != {'title', 'sections', 'font_name'}:
        raise ProtocolError('Invalid PDF payload fields')
    from sandbox_worker.pdf import render
    data = render(payload['title'], payload['sections'], payload['font_name'], pdf_max)
    return {'pdf_base64': base64.b64encode(data).decode('ascii'),
            'size_bytes': len(data), 'sections_count': len(payload['sections'])}


def _encode(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8') + b'\n'


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input-max-bytes', type=_positive_limit, default=5 * 1024 * 1024)
    parser.add_argument('--output-max-bytes', type=_positive_limit, default=16 * 1024 * 1024)
    parser.add_argument('--pdf-max-bytes', type=_positive_limit, default=10 * 1024 * 1024)
    args = parser.parse_args()
    envelope = {'version': 1, 'job_id': None, 'tool': None}
    try:
        raw = sys.stdin.buffer.read(args.input_max_bytes + 1)
        if len(raw) > args.input_max_bytes:
            raise ProtocolError('Input exceeds the configured size limit')
        request = _request(raw)
        envelope.update(job_id=request['job_id'], tool=request['tool'])
        result = _execute(request['tool'], request['payload'], args.pdf_max_bytes)
        encoded = _encode({**envelope, 'result': result})
        if len(encoded) > args.output_max_bytes:
            raise ProtocolError('Output exceeds the configured size limit')
    except ProtocolError as exc:
        encoded = _encode({**envelope, 'error': str(exc)})
    except ValueError:
        # Tool/renderer errors can include supplied report text. Do not echo it.
        encoded = _encode({**envelope, 'error': 'Tool data is invalid or exceeds configured limits'})
    except Exception:
        encoded = _encode({**envelope, 'error': 'Sandbox tool execution failed'})
    else:
        sys.stdout.buffer.write(encoded)
        return 0
    if len(encoded) <= args.output_max_bytes:
        sys.stdout.buffer.write(encoded)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
