"""LEFT_WORK #26: production runs with SEED_DEMO_DATA=false, so there are no users and nobody can log in.
`python -m app.create_admin` creates the first admin (password asked, never a command-line argument)."""
import uuid

import pytest
from conftest import login
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import create_admin as ca
from app.core.database import Base
from app.core.security import verify_password
from app.models import Role, User

GOOD = "a-long-admin-pass-1"


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'admin.db').as_posix()}")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as s:
        yield s
    engine.dispose()


def test_creates_an_active_admin(db):
    assert ca.create_admin(db, "admin", GOOD) == "created"
    u = db.query(User).one()
    assert u.role == Role.ADMIN and u.active and verify_password(GOOD, u.password_hash) and GOOD not in u.password_hash


def test_existing_user_needs_reset_flag_and_only_admins_can_be_reset(db):
    ca.create_admin(db, "admin", GOOD)
    with pytest.raises(ca.AdminError, match="already exists"):
        ca.create_admin(db, "admin", GOOD)
    admin = db.query(User).filter_by(username="admin").one()
    admin.active = False
    db.commit()
    assert ca.create_admin(db, "admin", "another-long-pass-2", reset_password=True) == "password reset"
    db.refresh(admin)
    assert admin.active and verify_password("another-long-pass-2", admin.password_hash)
    db.add(User(username="vendor9", password_hash="x", role=Role.VENDOR, vendor_code="V9"))
    db.commit()
    with pytest.raises(ca.AdminError, match="not an admin"):
        ca.create_admin(db, "vendor9", GOOD, reset_password=True)          # never turns a vendor into an admin
    with pytest.raises(ca.AdminError, match="does not exist"):
        ca.create_admin(db, "nobody", GOOD, reset_password=True)


@pytest.mark.parametrize("username, password, message", [
    ("admin", "short-pass", "at least 12"),
    ("adminadmin12", "adminadmin12", "not be the username"),
    ("ad", GOOD, "Username"),
    ("ad min", GOOD, "Username"),
])
def test_rejects_weak_input(db, username, password, message):
    with pytest.raises(ca.AdminError, match=message):
        ca.create_admin(db, username, password)


def test_command_creates_an_admin_who_can_log_in(client, monkeypatch, capsys):
    name = f"admin-{uuid.uuid4().hex[:6]}"
    monkeypatch.setenv("QC_ADMIN_PASSWORD", GOOD)
    assert ca.main(["--username", name]) == 0
    out = capsys.readouterr()
    assert f"Admin '{name}' created." in out.out and GOOD not in out.out + out.err
    headers = login(client, name, GOOD)                                     # tests run with login on
    assert client.get("/api/users", headers=headers).status_code == 200    # it really is an admin
    assert ca.main(["--username", name]) == 2                               # second run: refused, nothing changed


def test_no_terminal_and_no_env_password_is_a_clear_error(monkeypatch, capsys):
    monkeypatch.delenv("QC_ADMIN_PASSWORD", raising=False)
    monkeypatch.setattr(ca, "_can_prompt", lambda: False)
    assert ca.main(["--username", "whoever"]) == 2
    assert "QC_ADMIN_PASSWORD" in capsys.readouterr().err
