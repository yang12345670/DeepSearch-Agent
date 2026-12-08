"""Run the pinned, loopback-only Opik trace/UI stack without switching Docker context."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import urllib.request

VERSION = "2.4.1"
COMMIT = "fcf1dd88f342ff71f74d2d815c85b1f4745aa9c2"
REPO = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", default="up", choices=("up", "status", "stop", "logs", "config", "health"))
    parser.add_argument("--vendor", type=Path, default=Path(os.environ.get("OPIK_VENDOR_DIR", REPO.parents[1] / "opik" / "vendor")))
    parser.add_argument("--docker-context", default=os.environ.get("OPIK_DOCKER_CONTEXT", "colima-opik"))
    parser.add_argument("--compose-binary", type=Path)
    args = parser.parse_args()
    if args.action == "health":
        for path in ("/health", "/api/health-check",
                     "/api/v1/private/traces?project_name=Default%20Project&page=1&size=1&truncate=true"):
            with urllib.request.urlopen("http://127.0.0.1:5173" + path, timeout=5) as response:
                if response.status != 200:
                    raise ValueError(f"Opik readiness check returned HTTP {response.status}")
                if path.startswith("/api/v1/private/traces"):
                    data = json.load(response)
                    if not isinstance(data, dict) or not isinstance(data.get("content"), list):
                        raise ValueError("Opik trace read did not return a trace page")
        print("Opik UI, dependencies and trace reads are ready: http://127.0.0.1:5173")
        return 0

    vendor = args.vendor.expanduser().resolve()
    if not (vendor / ".git").exists():
        parser.error(f"Missing official Opik checkout at {vendor}; follow containers/opik/README.md")
    actual = subprocess.check_output(["git", "-C", str(vendor), "rev-parse", "HEAD"], text=True).strip()
    if actual != COMMIT:
        parser.error(f"Opik checkout must be pinned to {VERSION} ({COMMIT})")
    docker = shutil.which("docker")
    if docker is None:
        parser.error("Docker CLI is required")
    compose = args.compose_binary or vendor.parent / "bin" / "docker-compose"
    if compose.is_file():
        prefix = [str(compose)]
    elif shutil.which("docker-compose"):
        prefix = [shutil.which("docker-compose")]
    else:
        prefix = [docker, "--context", args.docker_context, "compose"]

    env = dict(os.environ)
    env.update(DOCKER_CONTEXT=args.docker_context, OPIK_VERSION=VERSION,
               OPIK_USAGE_REPORT_ENABLED="false", CREATE_DEMO_DATA="false", NGINX_PORT="5173",
               MINIO_ROOT_USER="opik-local", MINIO_ROOT_PASSWORD="opik-local-development")
    # This invocation has an explicit context; never let a caller's host override it.
    env.pop("DOCKER_HOST", None)
    arguments = {
        "up": ["up", "--detach", "--wait", "--wait-timeout", "600", "frontend"],
        "status": ["ps", "--all"],
        "stop": ["stop"],
        "logs": ["logs", "--tail", "100"],
        "config": ["config"],
    }[args.action]
    command = prefix + ["--project-name", "deepsearch-opik", "--env-file", os.devnull,
                        "--file", str(vendor / "deployment/docker-compose/docker-compose.yaml"),
                        "--file", str(REPO / "containers/opik/compose.local.yaml")] + arguments
    return subprocess.call(command, env=env)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"Opik launcher: {exc}", file=sys.stderr)
        sys.exit(1)
