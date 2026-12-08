"""Host-side authorization, evidence checks and publication for sandbox tools."""
from __future__ import annotations

import base64
import binascii
from hashlib import sha256
import json
from datetime import date, datetime, timedelta
import math
import os
from pathlib import Path
import re
import stat
import uuid

from app.config import settings
from app.runtime.finance.store import load_dataset
from app.runtime.sandbox.runner import DockerSandboxRunner, execution_check
from sandbox_worker.metrics import _METRICS, _validate_dataset
from sandbox_worker.pdf import validate_input


def _check_run():
    check = execution_check.get()
    if check is not None:
        check()


def _validate_calculation(result, dataset_id, dataset, names):
    """Check identity, coverage and evidence. Do not repeat financial arithmetic."""
    if not isinstance(result, dict):
        raise ValueError('Invalid sandbox calculation result')
    expected = {'ticker': dataset['ticker'], 'cik': dataset['cik'], 'dataset_id': dataset_id,
                'as_of': dataset['as_of'], 'version_policy': dataset['version_policy']}
    if any(result.get(key) != value for key, value in expected.items()):
        raise ValueError('Sandbox calculation does not match the requested snapshot')
    if set(result) - {*expected, 'formulas', 'results', 'status', 'reason'}:
        raise ValueError('Unexpected calculation result fields')
    if result.get('formulas') != {name: _METRICS[name][2] for name in names}:
        raise ValueError('Sandbox returned an unsupported formula')
    rows = result.get('results')
    if not isinstance(rows, list) or len(rows) != len(dataset['periods']) * len(names):
        raise ValueError('Sandbox calculation coverage does not match its input')
    for row, (index, period, name) in zip(rows, ((i, period, name) for i, period in enumerate(dataset['periods']) for name in names)):
        if not isinstance(row, dict) or set(row) - {
            'metric', 'period_start', 'period_end', 'value', 'unit', 'status', 'formula', 'inputs', 'reason'
        }:
            raise ValueError('Malformed calculation row')
        if (row.get('metric') != name or row.get('period_start') != period['start']
                or row.get('period_end') != period['end'] or row.get('unit') != 'percent'
                or row.get('formula') != _METRICS[name][2]
                or row.get('status') not in {'ok', 'unavailable'}):
            raise ValueError('Sandbox calculation row has inconsistent metadata')
        value = row.get('value')
        if row['status'] == 'ok':
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError('Sandbox returned a non-finite percentage')
        elif value is not None or not isinstance(row.get('reason'), str) or not row['reason']:
            raise ValueError('Unavailable calculations must explain missing values')
        inputs = row.get('inputs')
        if (not isinstance(inputs, list) or len(inputs) > 2 * len(dataset['facts'])
                or any(fact not in dataset['facts'] for fact in inputs)
                or (row['status'] == 'ok' and len(inputs) != 2)):
            raise ValueError('Sandbox returned evidence outside the approved snapshot')
        if row['status'] == 'ok':
            growth = name.endswith('_growth_yoy')
            if growth and index+1 >= len(dataset['periods']):
                raise ValueError('Growth result lacks a baseline period')
            denominator_period = dataset['periods'][index+1] if growth else period
            for fact, metric, interval in zip(inputs, _METRICS[name][:2], (period, denominator_period)):
                if (fact['metric'] != metric or fact['period_start'] != interval['start']
                        or fact['period_end'] != interval['end'] or fact['period_type'] != 'duration'
                        or fact['status'] != 'ok' or fact['unit'] != dataset['currency']
                        or not interval['end'] <= fact['filed'] <= dataset['as_of']):
                    raise ValueError('Calculation operands do not match the formula and periods')
            left, right = inputs
            if growth:
                if (left['source_tag'] != right['source_tag']
                        or date.fromisoformat(period['start']) != date.fromisoformat(denominator_period['end']) + timedelta(days=1)):
                    raise ValueError('Growth evidence has an inconsistent basis')
            elif left['accession'] != right['accession'] or left['filed'] != right['filed']:
                raise ValueError('Ratio evidence uses different filing versions')
    expected_status = 'ok' if any(row['status'] == 'ok' for row in rows) else 'unavailable'
    if result.get('status') != expected_status:
        raise ValueError('Sandbox calculation status does not match its rows')


def calculate_snapshot(dataset_id, metrics=None, *, config=settings, runner=None):
    """Internal host adapter; caller must authorize the snapshot before entering."""
    _check_run()
    names = list(config.financial_calculation_default_metrics) if metrics is None else metrics
    if (not isinstance(names, list) or not names
            or any(not isinstance(name, str) or name not in _METRICS for name in names)
            or len(set(names)) != len(names)):
        raise ValueError('metrics must be a non-empty array of unique supported metric names')
    dataset = load_dataset(dataset_id, config=config, max_bytes=config.sandbox_input_max_mb*1024*1024)
    _validate_dataset(dataset)
    result = (runner or DockerSandboxRunner(config)).run('calculate_metrics', {
        'dataset_id': dataset_id, 'dataset': dataset, 'metrics': names,
    })
    _check_run()
    _validate_calculation(result, dataset_id, dataset, names)
    return result


def _export_directory(config):
    directory = Path(config.pdf_exports_dir).expanduser().absolute()
    # Reject symlinks in any component, including another owner's exports.
    if any(part.is_symlink() for part in (directory, *directory.parents)):
        raise ValueError('PDF export paths cannot contain symbolic links')
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def generate_pdf(title, sections, filename=None, *, config=settings, runner=None, publication_id=None):
    _check_run()
    validate_input(title, sections, config.pdf_font_name)
    if filename is not None and (not isinstance(filename, str) or len(filename) > 128):
        raise ValueError('filename must be text with at most 128 characters')
    directory = _export_directory(config)
    from app.contracts.run_clock import publication_identity
    identity = publication_id or publication_identity.get()
    basename = None
    if identity is not None:
        encoded = json.dumps([identity, title, sections, filename, config.pdf_font_name],
                             ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
        basename = 'durable_' + sha256(encoded).hexdigest() + '.pdf'
        # Publication is itself the ACK: deterministic identity survives a kill
        # after atomic rename and before the task effect receipt is saved.
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_NOFOLLOW', 0))
        try:
            try:
                fd = os.open(basename, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0), dir_fd=dir_fd)
            except FileNotFoundError:
                pass
            else:
                with os.fdopen(fd, 'rb') as handle:
                    info = os.fstat(handle.fileno())
                    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= config.sandbox_output_max_mb*1024*1024:
                        raise ValueError('Existing durable PDF is invalid')
                    data = handle.read()
                if not data.startswith(b'%PDF-') or not data[-1024:].rstrip().endswith(b'%%EOF'):
                    raise ValueError('Existing durable PDF failed byte integrity checks')
                _check_run()
                return {'file_path': str(directory / basename), 'size_bytes': len(data), 'sections_count': len(sections)}
        finally:
            os.close(dir_fd)
    result = (runner or DockerSandboxRunner(config)).run('generate_pdf', {
        'title': title, 'sections': sections, 'font_name': config.pdf_font_name,
    })
    _check_run()
    if not isinstance(result, dict) or set(result) != {'pdf_base64', 'size_bytes', 'sections_count'}:
        raise ValueError('Invalid sandbox PDF result')
    size = result['size_bytes']
    if (type(size) is not int or not 0 < size <= config.sandbox_output_max_mb*1024*1024
            or type(result['sections_count']) is not int or result['sections_count'] != len(sections)
            or not isinstance(result['pdf_base64'], str)
            or len(result['pdf_base64']) > 4*((size+2)//3)):
        raise ValueError('Sandbox PDF metadata exceeds limits or does not match the request')
    try:
        data = base64.b64decode(result['pdf_base64'], validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError('Sandbox PDF is not valid base64') from exc
    if len(data) != size or not data.startswith(b'%PDF-') or not data[-1024:].rstrip().endswith(b'%%EOF'):
        raise ValueError('Sandbox PDF failed byte integrity checks')
    # The worker never chooses a host path. Open the directory itself without
    # following a symlink, then publish a private file by atomic rename in it.
    _export_directory(config)
    stem = re.sub(r'[^A-Za-z0-9._-]+', '_', filename or title).strip('._-')[:50] or 'report'
    basename = basename or (datetime.now().strftime('%Y%m%d_%H%M%S') + '_' + stem + '_' + uuid.uuid4().hex + '.pdf')
    temporary = '.sandbox-' + uuid.uuid4().hex
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_NOFOLLOW', 0)
    dir_fd = os.open(directory, flags)
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0),
                     0o600, dir_fd=dir_fd)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _check_run()
        os.rename(temporary, basename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        os.fsync(dir_fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        os.close(dir_fd)
    return {'file_path': str(directory / basename), 'size_bytes': size, 'sections_count': len(sections)}


class SandboxedTools:
    """One instance per run; model-supplied IDs alone do not grant cache access."""
    def __init__(self, config=settings, *, runner=None):
        self.config = config
        self.runner = runner or DockerSandboxRunner(config)
        self._datasets: set[str] = set()

    def get_financials(self, ticker, metrics=None, period='annual', limit=None, as_of=None):
        from app.runtime.tools.financials import get_financials
        from app.runtime.observability import observe_current
        _check_run()
        with observe_current('finance.sec_snapshot', kind='tool', input={
                'ticker': ticker, 'metrics': metrics, 'period': period, 'limit': limit, 'as_of': as_of}) as span:
            result = get_financials(ticker=ticker, metrics=metrics, period=period, limit=limit,
                                    as_of=as_of, config=self.config)
            span.set_output(result)
        _check_run()
        self._datasets.add(result['dataset_id'])
        return result

    def calculate_metrics(self, dataset_id, metrics=None):
        if not isinstance(dataset_id, str) or dataset_id not in self._datasets:
            raise ValueError('Snapshot is not authorized for the current run; call get_financials first')
        return calculate_snapshot(dataset_id, metrics, config=self.config, runner=self.runner)

    def analyze_financials(self, ticker, years, fact_metrics, metrics, as_of=None):
        from app.runtime.tools.financial_analysis import run_analysis
        return run_analysis(ticker, years, fact_metrics, metrics, as_of,
                            fetch=self.get_financials, calculator=self.calculate_metrics)

    def generate_pdf(self, title, sections, filename=None):
        return generate_pdf(title, sections, filename, config=self.config, runner=self.runner)
