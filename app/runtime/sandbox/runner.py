"""Per-call, fail-closed Docker execution. No shell, host mounts or secret env."""
from __future__ import annotations

from contextvars import ContextVar
import json
import logging
import os
import re
import selectors
import shutil
import subprocess
import tempfile
import threading
import time
import uuid

logger = logging.getLogger(__name__)
execution_check = ContextVar('sandbox_execution_check', default=None)
_admission = threading.Condition()
_active: dict[tuple[str, str], int] = {}


class SandboxError(RuntimeError):
    """A tool did not produce an accepted result inside its execution boundary."""


def _strict_json(raw):
    def invalid(value):
        raise ValueError('Non-finite JSON number')
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate JSON key')
            result[key] = value
        return result
    return json.loads(raw, parse_constant=invalid, object_pairs_hook=unique)


def _bounded_json(value, limit, checkpoint):
    """Reject oversized trees before encoding, then enforce the exact UTF-8 cap."""
    remaining = limit
    def preflight(item, depth=0):
        nonlocal remaining
        checkpoint()
        if depth > 64:
            raise SandboxError('Sandbox input is nested too deeply')
        cost = len(item) if isinstance(item, (str, dict, list)) else 1
        remaining -= max(1, cost)
        if remaining < 0:
            raise SandboxError('Sandbox input exceeded its byte limit')
        if isinstance(item, dict):
            for key, child in item.items():
                if not isinstance(key, str):
                    raise SandboxError('Sandbox JSON keys must be strings')
                preflight(key, depth+1)
                preflight(child, depth+1)
        elif isinstance(item, list):
            for child in item:
                preflight(child, depth+1)
        elif item is not None and not isinstance(item, (str, int, float, bool)):
            raise SandboxError('Sandbox input must contain JSON values')
    preflight(value)
    result = bytearray()
    try:
        for chunk in json.JSONEncoder(ensure_ascii=False, allow_nan=False,
                                      separators=(',', ':')).iterencode(value):
            checkpoint()
            encoded = chunk.encode('utf-8')
            if len(result)+len(encoded) > limit:
                raise SandboxError('Sandbox input exceeded its byte limit')
            result.extend(encoded)
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise SandboxError('Sandbox input must contain finite JSON values') from exc
    return bytes(result)


class DockerSandboxRunner:
    def __init__(self, config):
        self.config = config

    def _checkpoint(self, deadline, check):
        if check is not None:
            check()
        if time.monotonic() >= deadline:
            raise SandboxError('Sandbox timed out; the container was terminated')

    def _process(self, command, *, payload=b'', deadline, check=None, limit=65536):
        """Stream all three pipes without unbounded communicate() buffering."""
        env = {key: os.environ[key] for key in ('PATH', 'HOME') if key in os.environ}
        try:
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, env=env, close_fds=True)
        except OSError as exc:
            raise SandboxError('Docker is unavailable; sandbox execution is required') from exc
        stdout, stderr = bytearray(), bytearray()
        offset = 0
        try:
            with selectors.DefaultSelector() as selector:
                for handle, label in ((process.stdout, 'stdout'), (process.stderr, 'stderr')):
                    os.set_blocking(handle.fileno(), False)
                    selector.register(handle, selectors.EVENT_READ, label)
                if payload:
                    os.set_blocking(process.stdin.fileno(), False)
                    selector.register(process.stdin, selectors.EVENT_WRITE, 'stdin')
                else:
                    process.stdin.close()
                while selector.get_map():
                    self._checkpoint(deadline, check)
                    for key, _ in selector.select(timeout=min(0.05, max(0, deadline-time.monotonic()))):
                        if key.data == 'stdin':
                            try:
                                offset += os.write(key.fd, payload[offset:offset+65536])
                            except BrokenPipeError:
                                offset = len(payload)
                            except BlockingIOError:
                                continue
                            if offset == len(payload):
                                selector.unregister(key.fileobj)
                                key.fileobj.close()
                            continue
                        try:
                            chunk = os.read(key.fd, 65536)
                        except BlockingIOError:
                            continue
                        if not chunk:
                            selector.unregister(key.fileobj)
                            key.fileobj.close()
                            continue
                        destination = stdout if key.data == 'stdout' else stderr
                        cap = limit if key.data == 'stdout' else 65536
                        if len(destination)+len(chunk) > cap:
                            raise SandboxError('Sandbox output exceeded its byte limit')
                        destination.extend(chunk)
                while process.poll() is None:
                    self._checkpoint(deadline, check)
                    time.sleep(0.01)
            return process.returncode, bytes(stdout), bytes(stderr)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            for handle in (process.stdin, process.stdout, process.stderr):
                if not handle.closed:
                    handle.close()

    def run(self, tool: str, payload: dict, *, check=None) -> dict:
        from app.runtime.observability import observe_current
        with observe_current('sandbox.' + tool, kind='tool', metadata={
                'isolation': 'docker', 'network': 'none', 'tool': tool}) as span:
            result = self._run(tool, payload, check=check)
            span.set_output({'status': 'completed', 'fields': list(result) if isinstance(result, dict) else []})
            return result

    def _run(self, tool: str, payload: dict, *, check=None) -> dict:
        config = self.config
        if tool not in {'calculate_metrics', 'generate_pdf'}:
            raise SandboxError('Tool is not supported by the sandbox')
        if not isinstance(payload, dict):
            raise SandboxError('Sandbox input must be an object')
        check = check if check is not None else execution_check.get()
        timeout = (config.sandbox_calc_timeout_seconds if tool == 'calculate_metrics'
                   else config.sandbox_pdf_timeout_seconds)
        deadline = time.monotonic() + timeout
        job_id = uuid.uuid4().hex
        request = {'version': 1, 'job_id': job_id, 'tool': tool, 'payload': payload}
        input_limit = int(config.sandbox_input_max_mb * 1024 * 1024)
        output_limit = int(config.sandbox_output_max_mb * 1024 * 1024)
        wire_limit = output_limit * 4 // 3 + 4096 if tool == 'generate_pdf' else output_limit
        encoded = _bounded_json(request, input_limit, lambda: self._checkpoint(deadline, check))
        binary = shutil.which(config.sandbox_docker_binary)
        if not binary:
            raise SandboxError('Docker is unavailable; sandbox execution is required')
        if not config.sandbox_docker_host.startswith('unix:///'):
            raise SandboxError('Sandbox requires an explicitly configured local Docker Unix socket')
        docker = [binary, '--host', config.sandbox_docker_host]
        key = (binary, config.sandbox_docker_host)
        name = 'deepsearch-sandbox-' + job_id
        acquired, cleanup_needed, cleaned = False, False, True
        cli_config = None
        started = time.monotonic()
        logger.info('sandbox.started job=%s tool=%s', job_id, tool)
        try:
            with _admission:
                while _active.get(key, 0) >= config.sandbox_max_concurrent:
                    self._checkpoint(deadline, check)
                    _admission.wait(timeout=0.05)
                self._checkpoint(deadline, check)
                _active[key] = _active.get(key, 0) + 1
                acquired = True
            # Docker otherwise imports proxy settings (possibly with credentials)
            # from the user's ~/.docker/config.json into the container.
            cli_config = tempfile.TemporaryDirectory(prefix='deepsearch-docker-client-')
            docker += ['--config', cli_config.name]
            code, raw, _ = self._process(docker + ['image', 'inspect', '--format', '{{.Id}}',
                                                  config.sandbox_image], deadline=deadline, check=check)
            image = raw.decode('ascii', errors='replace').strip()
            if code != 0 or re.fullmatch(r'sha256:[0-9a-f]{64}', image) is None:
                raise SandboxError('Sandbox image is unavailable; build the configured tools image first')
            create = docker + [
                'create', '--name', name, '--label', 'io.deepsearch.sandbox=1',
                '--network', 'none', '--read-only', '--user', '10001:10001',
                '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges=true',
                '--cpus', str(config.sandbox_cpu_limit),
                '--memory', f'{config.sandbox_memory_mb}m',
                '--memory-swap', f'{config.sandbox_memory_mb}m',
                '--pids-limit', str(config.sandbox_pids_limit),
                '--tmpfs', f'/tmp:rw,noexec,nosuid,nodev,size={config.sandbox_tmp_mb}m,mode=1777',
                '--ulimit', 'nofile=256:256', '--ulimit', 'core=0:0',
                '--log-driver', 'none', '--restart', 'no', '--init',
                '--pull', 'never', '--interactive', image,
                '--input-max-bytes', str(input_limit), '--output-max-bytes', str(wire_limit),
                '--pdf-max-bytes', str(output_limit),
            ]
            cleanup_needed = True
            code, raw, _ = self._process(create, deadline=deadline, check=check)
            if code != 0 or re.fullmatch(rb'[0-9a-f]{64}\s*', raw) is None:
                raise SandboxError('Docker could not create the sandbox')
            code, raw, _ = self._process(docker + ['start', '--attach', '--interactive', name],
                                        payload=encoded, deadline=deadline, check=check, limit=wire_limit)
            self._checkpoint(deadline, check)
            try:
                response = _strict_json(raw)
                if (not isinstance(response, dict) or type(response.get('version')) is not int
                        or response['version'] != 1 or response.get('job_id') != job_id
                        or response.get('tool') != tool):
                    raise ValueError('Mismatched response envelope')
                if code or response.get('error'):
                    raise SandboxError('Sandbox tool failed; no result was published')
                result = response['result']
                if not isinstance(result, dict) or set(response) != {'version', 'job_id', 'tool', 'result'}:
                    raise ValueError('Invalid response shape')
            except (ValueError, KeyError, TypeError, RecursionError) as exc:
                raise SandboxError('Sandbox returned an invalid response') from exc
            return result
        finally:
            if cleanup_needed:
                try:
                    code, _, stderr = self._process(docker + ['rm', '--force', name],
                                                   deadline=time.monotonic()+5)
                    cleaned = code == 0 or b'No such container' in stderr
                except Exception:
                    cleaned = False
                if not cleaned:
                    logger.error('sandbox.cleanup_failed job=%s container=%s', job_id, name)
            if acquired and cleaned:
                with _admission:
                    _active[key] -= 1
                    _admission.notify_all()
            if cli_config is not None:
                cli_config.cleanup()
            logger.info('sandbox.finished job=%s tool=%s cleaned=%s duration_ms=%s',
                        job_id, tool, cleaned, round((time.monotonic()-started)*1000))
            if not cleaned:
                raise SandboxError('Sandbox cleanup failed; its execution slot remains reserved')
