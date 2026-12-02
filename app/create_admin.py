"""Create the first admin user. Production starts with no users (SEED_DEMO_DATA=false), so nobody could log in.

    python -m app.create_admin                                   # asks for the password twice (hidden)
    python -m app.create_admin --username qcadmin --full-name "QC Admin"
    QC_ADMIN_PASSWORD=... python -m app.create_admin             # for scripts / CI, no prompt
    python -m app.create_admin --reset-password                  # the admin forgot the password

    Docker:  docker compose exec api python -m app.create_admin

The password is never a command-line argument (it would stay in the shell history and the process list).
The admin then creates QC, approver and vendor users in the app (Admin > Users / POST /api/users).
"""
import argparse
import getpass
import os
import re
import sys

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.migrate import startup_lock, upgrade_database
from app.core.security import hash_password
from app.models import Role, User

MIN_ADMIN_PASSWORD = 12            # stricter than other users (8): this account can create and disable everyone
_USERNAME = re.compile(r"^[A-Za-z0-9._@-]{3,64}$")   # same rule as POST /api/users


class AdminError(ValueError):
    pass


def check_password(username: str, password: str) -> None:
    if len(password) < MIN_ADMIN_PASSWORD:
        raise AdminError(f"Password must have at least {MIN_ADMIN_PASSWORD} characters.")
    if len(password) > 128:
        raise AdminError("Password must have at most 128 characters.")
    if password.strip().casefold() == username.casefold():
        raise AdminError("Password must not be the username.")


def create_admin(db: Session, username: str, password: str, full_name: str = "Administrator",
                 reset_password: bool = False) -> str:
    """Create the admin (returns "created") or, with reset_password, set a new password on an existing admin
    (returns "password reset"). Never turns another role into an admin and never changes a user silently."""
    if not _USERNAME.match(username):
        raise AdminError("Username: 3-64 characters, letters, digits and . _ @ - only.")
    check_password(username, password)
    user = db.scalar(select(User).where(User.username == username))
    if user is not None:
        if not reset_password:
            raise AdminError(f"User '{username}' already exists - use --reset-password to set a new password.")
        if user.role != Role.ADMIN:
            raise AdminError(f"User '{username}' is a {user.role}, not an admin - choose another username.")
        user.password_hash = hash_password(password)
        user.active = True
        db.commit()
        return "password reset"
    if reset_password:
        raise AdminError(f"User '{username}' does not exist - run without --reset-password to create it.")
    db.add(User(username=username, full_name=full_name, role=Role.ADMIN, active=True,
                password_hash=hash_password(password)))
    db.commit()
    return "created"


def _can_prompt() -> bool:
    """True only with a real terminal to type into. On Windows the NUL device also counts as a "tty" and
    getpass reads the console directly, so a run without a console waited for ever - ask the console itself."""
    if not sys.stdin.isatty():
        return False
    if os.name != "nt":
        return True
    import ctypes
    kernel32 = ctypes.windll.kernel32
    return bool(kernel32.GetConsoleMode(kernel32.GetStdHandle(-10), ctypes.byref(ctypes.c_ulong())))   # -10 = stdin


def _read_password() -> str:
    env = os.environ.get("QC_ADMIN_PASSWORD")
    if env:
        return env
    if not _can_prompt():
        raise AdminError("No terminal to ask for the password: set QC_ADMIN_PASSWORD or run with a terminal "
                         "(docker compose exec, not docker compose run -T).")
    first = getpass.getpass("New admin password: ")
    if getpass.getpass("Repeat the password: ") != first:
        raise AdminError("The two passwords are different.")
    return first


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m app.create_admin", description="Create the first QC app admin user.")
    p.add_argument("--username", default="admin")
    p.add_argument("--full-name", default="Administrator")
    p.add_argument("--reset-password", action="store_true", help="set a new password on an existing admin")
    args = p.parse_args(argv)
    try:
        password = _read_password()
        with startup_lock():          # the API may be starting at the same moment
            if settings.db_auto_migrate:
                upgrade_database()    # works on a brand-new, empty database too
        with SessionLocal() as db:
            result = create_admin(db, args.username, password, args.full_name, args.reset_password)
    except AdminError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2
    print(f"Admin '{args.username}' {result}.")
    if not settings.auth_enabled:
        print("Note: AUTH_ENABLED=false - the login screen is off. Set AUTH_ENABLED=true for real use.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
