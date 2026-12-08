"""Start the local persistent Temporal development service on loopback only."""
from __future__ import annotations
import os
from pathlib import Path
import shutil
from urllib.parse import urlsplit
from app.config import settings


def command(config=settings):
    address = urlsplit('//' + config.temporal_address)
    if address.hostname not in {'localhost', '127.0.0.1', '::1'} or not address.port:
        raise ValueError('The local Temporal launcher requires a loopback host:port')
    executable = shutil.which(config.temporal_binary)
    if executable is None:
        raise ValueError('Install Temporal CLI and configure TEMPORAL_BINARY')
    database = Path(config.temporal_db_path).resolve()
    database.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return [executable, 'server', 'start-dev', '--ip', address.hostname,
            '--port', str(address.port), '--ui-ip', address.hostname,
            '--ui-port', str(config.temporal_ui_port), '--db-filename', str(database),
            '--namespace', config.temporal_namespace, '--log-level', 'error']


if __name__ == '__main__':
    os.umask(0o077)
    argv = command()
    os.execv(argv[0], argv)
