"""First-run setup of the General account and loading of the sample data (backend/seed). Passwords are made up inside each test."""
from __future__ import annotations

import json
import secrets
import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from app import first_run, operator_control, research_routes
from app.main import app
from app.persistence import database
from app.persistence.database import SessionLocal, UserRecord, _scenario_hash, engine
from app.security import bootstrap_general

SEED_TABLES = json.loads(first_run.SEED_PATH.read_text(encoding="utf-8"))["tables"]
EXPECTED = {name: len(table["rows"]) for name, table in SEED_TABLES.items()}


@pytest.fixture(autouse=True)
def forget_restored_state():
    yield
    with operator_control._lock:
        operator_control._acks.clear()
        operator_control._story.clear()
        operator_control._flown.clear()
    research_routes.ROLE_OVERRIDES.clear()


def local(host: str = "127.0.0.1") -> TestClient:
    return TestClient(app, client=(host, 50000))


def new_password() -> str:
    return secrets.token_urlsafe(18)


def setup(client: TestClient, password: str, confirm: str | None = None, **kwargs):
    return client.post("/api/auth/first-run-setup", json={"password": password, "confirm_password": password if confirm is None else confirm}, **kwargs)


def users() -> list[tuple]:
    with SessionLocal() as db:
        return [(u.id, u.username, u.role, u.account_status, u.password_hash) for u in db.scalars(select(UserRecord))]


def counts() -> dict[str, int]:
    with engine.connect() as connection:
        return {name: connection.execute(text(f'SELECT COUNT(*) FROM "{name}"')).scalar() for name in first_run.SEED_TABLES}


def test_setup_creates_the_one_general_account_which_can_then_sign_in():
    client, password = local(), new_password()
    assert client.get("/api/auth/setup-status").json() == {"needs_setup": True}

    response = setup(client, password)

    assert response.status_code == 201, response.text
    assert response.json()["user"]["role"] == "GENERAL"
    assert password not in response.text
    assert [(u[1], u[2], u[3]) for u in users()] == [("trinetra-general", "GENERAL", "APPROVED")]
    assert users()[0][4].startswith("$argon2id$v=19$m=65536,t=3,p=2$")
    assert client.get("/api/auth/session").status_code == 200          # already signed in
    again = local().post("/api/auth/login", json={"username": "TRINETRA-GENERAL", "password": password})
    assert again.status_code == 200
    assert client.get("/api/auth/setup-status").json() == {"needs_setup": False}


def test_setup_works_over_ipv6_loopback():
    assert setup(local("::1"), new_password()).status_code == 201


def test_a_second_setup_call_is_refused_and_changes_nothing():
    assert setup(local(), new_password()).status_code == 201
    before = (users(), counts())

    response = setup(local(), new_password())

    assert response.status_code == 409
    assert (users(), counts()) == before


def test_a_database_with_a_user_is_closed_and_left_unseeded():
    bootstrap_general(full_name="Existing General", username="existing", password=new_password(), request_id="test")
    before = users()

    assert local().get("/api/auth/setup-status").json() == {"needs_setup": False}
    assert setup(local(), new_password()).status_code == 409
    assert users() == before
    assert set(counts().values()) == {0}


def test_setup_loads_the_seed_and_gives_it_to_the_new_account():
    response = setup(local(), new_password())

    assert response.json()["seed"] == {"status": "loaded", "rows": EXPECTED, "message": None}
    assert counts() == EXPECTED
    assert EXPECTED["scenarios"] > 0 and EXPECTED["attack_experiments"] > 0
    user_id = users()[0][0]
    with engine.connect() as connection:
        for table, column in (("scenarios", "owner_user_id"), ("scenario_versions", "created_by"), ("attack_experiments", "owner_user_id"),
                              ("experiment_results", "owner_user_id"), ("mission_executions", "started_by")):
            assert set(connection.execute(text(f"SELECT DISTINCT {column} FROM {table}")).scalars()) <= {user_id}
        versions = connection.execute(text(
            "SELECT v.config_json, v.config_hash, i.intent_json FROM scenario_versions v "
            "LEFT JOIN scenario_version_intent i ON i.version_id = v.id")).all()
    for config, stored_hash, intent in versions:
        assert _scenario_hash(json.loads(config), json.loads(intent) if intent else None) == stored_hash


def test_the_seed_file_holds_no_password_hash_or_real_user_reference():
    raw = first_run.SEED_PATH.read_text(encoding="utf-8")
    assert "$argon2" not in raw
    assert "@GENERAL_ID@" in raw
    assert not {"users", "sessions", "audit_logs"} & set(SEED_TABLES)


def test_the_seed_is_not_loaded_twice():
    assert setup(local(), new_password()).status_code == 201
    with SessionLocal() as db:
        assert first_run.load_seed(db.connection(), users()[0][0]) == {}
        db.commit()
    assert counts() == EXPECTED


def test_a_failing_seed_still_creates_the_account_and_leaves_no_partial_data(tmp_path, monkeypatch):
    broken = {"tables": {
        "scenarios": SEED_TABLES["scenarios"],                                     # loads, then must be undone
        "scenario_versions": {"columns": ["no_such_column"], "rows": [[1]]},
    }}
    path = tmp_path / "seed.json"
    path.write_text(json.dumps(broken), encoding="utf-8")
    monkeypatch.setattr(first_run, "SEED_PATH", path)

    response = setup(local(), new_password())

    assert response.status_code == 201
    assert response.json()["seed"]["status"] == "failed"
    assert len(users()) == 1
    assert set(counts().values()) == {0}


@pytest.mark.parametrize("host,headers", [
    ("192.168.1.20", {}),
    ("172.17.0.1", {}),
    ("testclient", {}),
    ("127.0.0.1", {"X-Forwarded-For": "127.0.0.1"}),
    ("127.0.0.1", {"Forwarded": "for=203.0.113.7"}),
])
def test_only_the_same_computer_may_run_setup(host, headers):
    response = setup(local(host), new_password(), headers=headers)

    assert response.status_code == 403
    assert "computer" in response.json()["detail"]
    assert users() == []


def test_an_untrusted_origin_is_refused():
    assert setup(local(), new_password(), headers={"Origin": "https://attacker.example"}).status_code == 403
    assert users() == []


@pytest.mark.parametrize("password,confirm,said", [
    (new_password(), new_password(), "different"),
    ("x" * 11, "x" * 11, "12 and 128"),
    ("x" * 129, "x" * 129, "12 and 128"),
])
def test_mismatching_or_weak_passwords_are_refused(password, confirm, said):
    response = setup(local(), password, confirm)

    assert response.status_code == 422
    assert said in response.json()["detail"]
    assert password not in response.text
    assert users() == []


def test_repeated_refusals_are_throttled():
    client = local()
    for _ in range(5):
        assert setup(client, "x" * 11).status_code == 422
    assert setup(client, new_password()).status_code == 429
    assert users() == []


def test_concurrent_setup_calls_create_only_one_account(monkeypatch):
    callers = 4
    # Every caller passes the early check, so the check inside the write transaction is what decides.
    monkeypatch.setattr(first_run, "needs_setup", lambda: True)
    start, results = threading.Barrier(callers), []

    def call():
        client, password = local(), new_password()
        start.wait()
        results.append(setup(client, password).status_code)

    threads = [threading.Thread(target=call) for _ in range(callers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert sorted(results) == [201] + [409] * (callers - 1)
    assert len(users()) == 1
    assert counts() == EXPECTED


def test_nobody_can_register_before_the_general_exists():
    response = local().post("/api/auth/register", json={"full_name": "Early Bird", "username": "early", "password": new_password()})

    assert response.status_code == 409
    assert users() == []
    assert local().get("/api/auth/setup-status").json() == {"needs_setup": True}
