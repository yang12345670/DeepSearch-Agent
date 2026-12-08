"""Supervise the loopback server, authenticated HTTPS tunnel and optional Redis."""
from __future__ import annotations

import argparse
import http.client
import importlib.util
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from app.config import Settings

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
STARTUP_TIMEOUT_SECONDS = 60
SHUTDOWN_TIMEOUT_SECONDS = 5
POLL_SECONDS = 0.1
TUNNEL_ENVIRONMENT_NAMES = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "TMPDIR", "TMP", "TEMP", "LANG", "LANGUAGE",
    "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "SYSTEMROOT", "SystemRoot", "WINDIR",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
})


class LaunchError(Exception):
    """A local setup or process error safe to print."""


def _preflight(tunnel_env: dict[str, str]) -> tuple[Settings, str, Path | None]:
    try:
        from pydantic import ValidationError
    except ImportError:
        raise LaunchError("Install the project dependencies with python -m pip install -r requirements.txt") from None
    try:
        from app.config import settings
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_context=False, include_url=False)
        diagnostics = [f"{' '.join(map(str, error['loc'])).upper()} {error['msg']}".strip() for error in errors]
        raise LaunchError("Invalid configuration. Edit .env or the process environment. " + " ".join(diagnostics)) from None
    except ImportError:
        raise LaunchError("Install the project dependencies with python -m pip install -r requirements.txt") from None

    if settings.public_access_mode not in {"cloudflare", "ngrok"}:
        raise LaunchError(
            "Set PUBLIC_ACCESS_MODE=cloudflare or ngrok in .env or the process environment. Configure PUBLIC_ORIGIN. "
            "Cloudflare requires CLOUDFLARE_ACCESS_ISSUER, CLOUDFLARE_ACCESS_AUDIENCE and CLOUDFLARE_TUNNEL_TOKEN_FILE. "
            "ngrok requires NGROK_AUTHTOKEN, NGROK_ORIGIN_SECRET and NGROK_ALLOWED_EMAILS. "
            "Use a loopback SERVER_HOST, SERVER_RELOAD=false and an empty API_BASE_URL."
        )
    if importlib.util.find_spec("uvicorn") is None:
        raise LaunchError("Install Uvicorn with python -m pip install -r requirements.txt")
    if settings.public_access_mode == "ngrok":
        if not settings.ngrok_authtoken.strip():
            raise LaunchError("Set NGROK_AUTHTOKEN in the private .env before launching ngrok")
        ngrok = shutil.which("ngrok")
        if ngrok is None:
            raise LaunchError("Install ngrok v3 and add it to PATH")
        if settings.auth_mode == "password":
            if importlib.util.find_spec("argon2") is None or importlib.util.find_spec("redis") is None:
                raise LaunchError("Install native login dependencies with python -m pip install -r requirements.txt")
            if settings.auth_redis_managed and shutil.which("redis-server") is None:
                raise LaunchError("Install redis-server and add it to PATH, or set AUTH_REDIS_MANAGED=false for an existing Redis service")
        return settings, os.path.abspath(ngrok), None
    if not settings.cloudflare_tunnel_token_file.strip():
        raise LaunchError("Set CLOUDFLARE_TUNNEL_TOKEN_FILE to the private file containing the named tunnel token")
    try:
        token_file = PROJECT_ROOT / Path(settings.cloudflare_tunnel_token_file).expanduser()
        token_info = token_file.lstat()
    except (OSError, RuntimeError, ValueError):
        raise LaunchError("CLOUDFLARE_TUNNEL_TOKEN_FILE must point to an existing, readable token file") from None
    if not stat.S_ISREG(token_info.st_mode) or token_info.st_size == 0:
        raise LaunchError("CLOUDFLARE_TUNNEL_TOKEN_FILE must be a nonempty regular file and cannot be a symlink")
    private_readable = token_info.st_mode & stat.S_IRUSR and not token_info.st_mode & (stat.S_IRWXG | stat.S_IRWXO)
    if token_info.st_uid != os.geteuid() or not private_readable:
        raise LaunchError("CLOUDFLARE_TUNNEL_TOKEN_FILE must be owned by the current user with private permissions such as 600")

    cloudflared = shutil.which("cloudflared")
    if cloudflared is None:
        raise LaunchError("Install cloudflared 2025.4.0 or later and add it to PATH")
    cloudflared = os.path.abspath(cloudflared)
    try:
        help_result = subprocess.run(
            [cloudflared, "tunnel", "--no-autoupdate", "run", "--help"],
            capture_output=True, timeout=5, env=tunnel_env,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise LaunchError("Unable to run cloudflared. Check the installation and PATH") from None
    if help_result.returncode != 0 or b"--token-file" not in help_result.stdout:
        raise LaunchError("Install a cloudflared version that supports tunnel run --token-file (2025.4.0 or later)")
    return settings, cloudflared, token_file


def _ngrok_configuration(config: Settings) -> dict:
    """Replace caller-controlled bridge headers at the trusted HTTPS edge."""
    host = "127.0.0.1" if config.server_host == "localhost" else config.server_host
    upstream_host = f"[{host}]" if ":" in host else host
    identity = "actions.ngrok.oauth.identity"
    result = {
        "version": "3",
        "agent": {
            "authtoken": config.ngrok_authtoken,
            "web_addr": False,
            "inspect_db_size": -1,
            "console_ui": False,
            "log": False,
            "update_check": False,
            "remote_management": False,
        },
        "endpoints": [{
            "name": "deepsearch",
            "url": config.public_origin,
            "upstream": {"url": f"http://{upstream_host}:{config.server_port}"},
            "traffic_policy": {"on_http_request": [
                {"actions": [
                    {"type": "remove-headers", "config": {"headers": [
                        "x-deepsearch-proxy-secret", "x-deepsearch-oauth-subject", "x-deepsearch-oauth-email",
                    ]}},
                    {"type": "oauth", "config": {"provider": "google", "allow_cors_preflight": False}},
                ]},
                {"expressions": [f"!({identity}.email in {json.dumps(config.ngrok_allowed_emails)})"],
                 "actions": [{"type": "deny", "config": {"status_code": 403}}]},
                {"actions": [{"type": "add-headers", "config": {"headers": {
                    "x-deepsearch-proxy-secret": config.ngrok_origin_secret,
                    "x-deepsearch-oauth-subject": "${actions.ngrok.oauth.identity.provider_user_id}",
                    "x-deepsearch-oauth-email": "${actions.ngrok.oauth.identity.email}",
                }}}]},
            ]},
        }],
    }
    if config.auth_mode == "password":
        result["endpoints"][0]["traffic_policy"]["on_http_request"] = [{"actions": [
            {"type": "remove-headers", "config": {"headers": [
                "x-deepsearch-proxy-secret", "x-deepsearch-oauth-subject", "x-deepsearch-oauth-email",
                "x-deepsearch-client-ip",
            ]}},
            {"type": "add-headers", "config": {"headers": {
                "x-deepsearch-proxy-secret": config.ngrok_origin_secret,
                "x-deepsearch-client-ip": "${conn.client_ip}",
            }}},
        ]}]
    return result


def _check_ngrok_configuration(executable: str, path: Path, tunnel_env: dict[str, str]) -> None:
    try:
        result = subprocess.run(
            [executable, "config", "check", "--config", str(path)],
            capture_output=True, timeout=10, env=tunnel_env,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise LaunchError("Unable to validate ngrok configuration. Check the ngrok v3 installation") from None
    if result.returncode != 0:
        # The validator can repeat config values, including credentials, in errors.
        raise LaunchError("ngrok rejected the private configuration. Check the ngrok v3 installation and public settings")


def _check_port_available(host: str, port: int) -> None:
    try:
        with socket.create_connection((host, port), timeout=0.4):
            raise LaunchError("SERVER_PORT is already in use on SERVER_HOST. Stop the existing service or select a free port")
    except ConnectionRefusedError:
        return
    except OSError:
        raise LaunchError("Unable to probe SERVER_HOST and SERVER_PORT. Check the loopback address and port") from None


def _auth_boundary_ready(host: str, port: int, authority: str) -> bool:
    connection = http.client.HTTPConnection(host, port, timeout=0.5)
    try:
        connection.request("GET", "/", headers={"Host": authority})
        response = connection.getresponse()
        return response.status == 401 and response.getheader("Cache-Control") == "no-store"
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def _start_auth_redis(config: Settings, children: list[subprocess.Popen],
                      environment: dict[str, str]) -> subprocess.Popen | None:
    """Use a dedicated ephemeral Redis process; never attach to an unknown port."""
    if config.auth_mode != "password" or not config.auth_redis_managed:
        return None
    from redis import Redis
    from redis.exceptions import RedisError

    parsed = urlsplit(config.auth_redis_url)
    port = parsed.port or 6379
    try:
        _check_port_available("127.0.0.1", port)
    except LaunchError:
        raise LaunchError("AUTH_REDIS_URL port is already in use or unavailable; use a dedicated free port") from None
    executable = shutil.which("redis-server")
    if executable is None:
        raise LaunchError("Install redis-server and add it to PATH")
    process = subprocess.Popen(
        [executable, "--bind", "127.0.0.1", "--port", str(port), "--protected-mode", "yes",
         "--save", "", "--appendonly", "no", "--daemonize", "no", "--loglevel", "warning"],
        cwd=PROJECT_ROOT, env=environment, start_new_session=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    children.append(process)
    client = Redis.from_url(config.auth_redis_url, socket_connect_timeout=0.2, socket_timeout=0.2)
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise LaunchError("The private Redis process exited before becoming ready")
            try:
                if client.ping():
                    return process
            except (RedisError, OSError):
                pass
            time.sleep(POLL_SECONDS)
        raise LaunchError("The private Redis process did not become ready")
    finally:
        client.close()


def _stop_children(children: list[subprocess.Popen]) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for process in children:
            try:
                os.killpg(process.pid, sig)
            except ProcessLookupError:
                continue
        deadline = time.monotonic() + SHUTDOWN_TIMEOUT_SECONDS
        for process in children:
            try:
                process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                continue
    # The final wait reaps any child still exiting after SIGKILL.
    for process in children:
        process.wait()


def _exit_status(name: str, returncode: int) -> int:
    print(f"{name} exited with status {returncode}.", file=sys.stderr)
    if returncode < 0:
        return 128 - returncode
    return returncode or 1


def _serve(config: Settings, executable: str, credential_file: Path, tunnel_env: dict[str, str]) -> int:
    host = "127.0.0.1" if config.server_host == "localhost" else config.server_host
    authority = urlsplit(config.public_origin).netloc
    is_ngrok = config.public_access_mode == "ngrok"
    tunnel_name = "ngrok" if is_ngrok else "cloudflared"
    _check_port_available(host, config.server_port)
    received_signal = 0
    children: list[subprocess.Popen] = []

    def stop(signum, _frame):
        nonlocal received_signal
        received_signal = received_signal or signum

    previous_handlers = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        auth_redis = _start_auth_redis(config, children, tunnel_env)
        if received_signal:
            return 128 + received_signal
        server_env = {key: value for key, value in os.environ.items()
                      if not key.startswith("UVICORN_") and key not in {"TUNNEL_TOKEN", "TUNNEL_TOKEN_FILE"}}
        backend = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", host,
             "--port", str(config.server_port), "--workers", "1", "--proxy-headers",
             "--forwarded-allow-ips", "127.0.0.1,::1", "--log-level", config.log_level.lower()],
            cwd=PROJECT_ROOT, env=server_env, start_new_session=True,
        )
        children.append(backend)
        deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
        while not received_signal:
            if auth_redis is not None and auth_redis.poll() is not None:
                return _exit_status("Redis", auth_redis.returncode)
            if (returncode := backend.poll()) is not None:
                return _exit_status("Uvicorn", returncode)
            if _auth_boundary_ready(host, config.server_port, authority):
                break
            if time.monotonic() >= deadline:
                raise LaunchError("Uvicorn did not reject the unauthenticated readiness request with HTTP 401 within 60 seconds")
            time.sleep(POLL_SECONDS)

        if received_signal:
            return 128 + received_signal
        if (returncode := backend.poll()) is not None:
            return _exit_status("Uvicorn", returncode)
        tunnel_command = ([executable, "start", "deepsearch", "--config", str(credential_file)] if is_ngrok else
                          [executable, "tunnel", "--no-autoupdate", "run", "--token-file", str(credential_file)])
        # ngrok may include policy values in startup errors; do not put credentials in console logs.
        output_options = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL} if is_ngrok else {}
        tunnel = subprocess.Popen(tunnel_command, cwd=PROJECT_ROOT, env=tunnel_env,
                                  start_new_session=True, **output_options)
        children.insert(0, tunnel)
        print(f"DeepSearch origin ready. {tunnel_name} is connecting the protected endpoint.", flush=True)
        while not received_signal:
            services = [("Uvicorn", backend), (tunnel_name, tunnel)]
            if auth_redis is not None:
                services.append(("Redis", auth_redis))
            for name, process in services:
                if (returncode := process.poll()) is not None:
                    return _exit_status(name, returncode)
            time.sleep(POLL_SECONDS)
        return 128 + received_signal
    except OSError:
        raise LaunchError(f"Unable to start or supervise the public services. Check Uvicorn and {tunnel_name}") from None
    finally:
        try:
            _stop_children(children)
        finally:
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="validate configuration without starting either service")
    args = parser.parse_args()
    # Keep application credentials out of the tunnel agent. Preserve OS runtime,
    # certificate and proxy settings; tunnel credentials are supplied only by file.
    tunnel_env = {key: value for key, value in os.environ.items()
                  if key in TUNNEL_ENVIRONMENT_NAMES}
    try:
        config, executable, token_file = _preflight(tunnel_env)
        if config.public_access_mode == "ngrok":
            # JSON is valid YAML; no YAML dependency or secret interpolation is needed.
            # TemporaryDirectory is 0700 and the credential file is created as 0600.
            with tempfile.TemporaryDirectory(prefix="deepsearch-ngrok-") as directory:
                path = Path(directory) / "ngrok.yml"
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    json.dump(_ngrok_configuration(config), stream)
                _check_ngrok_configuration(executable, path, tunnel_env)
                if args.check:
                    print("Public launcher checks passed.")
                    return 0
                return _serve(config, executable, path, tunnel_env)
        if args.check:
            print("Public launcher checks passed.")
            return 0
        return _serve(config, executable, token_file, tunnel_env)
    except LaunchError as exc:
        print(f"Cannot serve public HTTPS. {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
