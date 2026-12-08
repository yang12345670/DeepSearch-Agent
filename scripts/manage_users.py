"""Create a native DeepSearch account or reset its password locally."""

from __future__ import annotations

import argparse
import getpass
from pathlib import Path
import sys
import warnings

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse's default error can print unrecognized plaintext arguments.
        self.print_usage(sys.stderr)
        self.exit(2, "Invalid arguments. Use --help for usage.\n")


def _read_password(from_stdin: bool, maximum: int) -> str:
    if from_stdin:
        password = sys.stdin.readline(maximum + 2).removesuffix("\n")
        if not password:
            raise ValueError("Read an empty password from standard input")
        return password
    if not sys.stdin.isatty():
        raise ValueError("Use --password-stdin when no terminal is available")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        password = getpass.getpass("Password: ")
        if password != getpass.getpass("Confirm password: "):
            raise ValueError("Passwords do not match")
        return password


def main() -> int:
    parser = _ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="Create an account")
    create.add_argument("--user-id", help="Reuse the verified ID of an existing data owner")
    create.add_argument("--email", default="", help="Optional display email")
    reset = commands.add_parser("reset-password", help="Reset a password and invalidate existing sessions")
    for command in (create, reset):
        command.add_argument("username")
        command.add_argument("--password-stdin", action="store_true", help="Read a password from standard input")
    args = parser.parse_args()

    from app.runtime.storage.auth_users import AuthUnavailable, UserStore

    try:
        from app.config import settings
    except ValueError:
        print("Invalid DeepSearch configuration", file=sys.stderr)
        return 1

    try:
        password = _read_password(args.password_stdin, settings.auth_password_max_length)
        store = UserStore(settings)
        if args.command == "create":
            user = store.create(args.username, password, email=args.email, user_id=args.user_id)
        else:
            user = store.set_password(args.username, password)
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        print("Password input cancelled or unavailable", file=sys.stderr)
        return 1
    except UnicodeError:
        print("Password input contains invalid Unicode", file=sys.stderr)
        return 1
    except (AuthUnavailable, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    print(f"Account {user.username} is ready (owner {user.user_id})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
