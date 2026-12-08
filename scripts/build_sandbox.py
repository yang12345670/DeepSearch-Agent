"""Build the fixed tool image using the Docker endpoint configured in .env."""
from __future__ import annotations

import shutil
import subprocess

from app.config import PROJECT_ROOT, settings


def main() -> int:
    docker = shutil.which(settings.sandbox_docker_binary)
    if not docker:
        raise SystemExit('Docker is not installed; configure SANDBOX_DOCKER_BINARY first')
    if settings.sandbox_image.startswith('sha256:') or '@' in settings.sandbox_image:
        raise SystemExit('Set SANDBOX_IMAGE to a local tag when building; a digest cannot be a build tag')
    return subprocess.call([
        docker, '--host', settings.sandbox_docker_host, 'build',
        '-f', 'containers/tools/Dockerfile', '-t', settings.sandbox_image, '.',
    ], cwd=PROJECT_ROOT)


if __name__ == '__main__':
    raise SystemExit(main())
