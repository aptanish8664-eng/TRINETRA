"""First-run setup of the General account, for a fresh clone with an empty database.

While the users table is empty, someone at this computer chooses the password of the one General
account. The account and the sample data in backend/seed are written in a single transaction.
Once any user exists, setup is closed for good.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import secrets
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, SecretStr
from sqlalchemy import func, select

from . import operator_state
from .auth_routes import require_trusted_origin, start_session
from .persistence.database import (
    AuditLogRecord,
    SessionLocal,
    UserRecord,
    begin_write_transaction,
    utcnow_naive,
)
from .security import (
    clear_login_failures,
    hash_password,
    login_is_throttled,
    note_login_failure,
    principal_from_record,
)


# Uvicorn's logger, so the line reaches the console without any extra logging configuration.
LOGGER = logging.getLogger("uvicorn.error")

# Sign-in folds usernames to lower case, so TRINETRA-GENERAL typed in any case reaches this account.
GENERAL_USERNAME = "trinetra-general"
GENERAL_DISPLAY_NAME = "TRINETRA-GENERAL"
GENERAL_FULL_NAME = "TRINETRA General"

SEED_PATH = Path(__file__).resolve().parent.parent / "seed" / "trinetra_seed.json"
# Parents before children, so foreign keys hold while loading.
SEED_TABLES = (
    "scenarios",
    "scenario_versions",
    "scenario_version_intent",
    "scenario_approval_requests",
    "mission_deployments",
    "mission_executions",
    "mission_execution_events",
    "attack_experiments",
    "experiment_results",
    "operator_state",
    "research_decisions",
    "flight_track_samples",
)
# The seed is loaded only when the mission and Attack Lab tables are all empty.
SEED_GUARD_TABLES = (
    "scenarios",
    "scenario_versions",
    "mission_deployments",
    "mission_executions",
    "attack_experiments",
    "experiment_results",
)

SETUP_CLOSED = "Setup has already been done. Sign in instead."
NOT_LOCAL = (
    "First-time setup is only allowed from the computer that runs the backend. "
    "Open the app on that computer."
)
_FORWARDING_HEADERS = ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-real-ip")

router = APIRouter()


class FirstRunSetupRequest(BaseModel):
    # No length limits here: a schema error would echo the submitted value back in the response.
    password: SecretStr
    confirm_password: SecretStr


def is_same_computer(request: Request) -> bool:
    """True only for a direct connection from 127.0.0.1 or ::1 that no proxy says it forwarded."""
    if request.client is None or any(name in request.headers for name in _FORWARDING_HEADERS):
        return False
    try:
        address = ipaddress.ip_address(request.client.host)
    except ValueError:
        return False
    address = getattr(address, "ipv4_mapped", None) or address
    return str(address) in ("127.0.0.1", "::1")


def needs_setup() -> bool:
    with SessionLocal() as session:
        return not session.scalar(select(func.count()).select_from(UserRecord))


def load_seed(connection, user_id: str) -> dict[str, int]:
    """Insert the seed rows, giving every user reference to the new General account.

    Returns the rows inserted per table, or {} when the database already has mission or Attack Lab data.
    """
    for table in SEED_GUARD_TABLES:
        if connection.exec_driver_sql(f'SELECT COUNT(*) FROM "{table}"').scalar():
            return {}
    tables = json.loads(SEED_PATH.read_text(encoding="utf-8"))["tables"]
    replacements = (
        ("@GENERAL_ID@", user_id),
        ("@GENERAL_NAME@", GENERAL_FULL_NAME),
        ("@GENERAL_USERNAME@", GENERAL_USERNAME),
    )

    def resolve(value):
        if isinstance(value, str):
            for placeholder, actual in replacements:
                value = value.replace(placeholder, actual)
        return value

    unknown = set(tables) - set(SEED_TABLES)
    if unknown:
        raise ValueError(f"The seed names unexpected tables: {sorted(unknown)}")
    inserted: dict[str, int] = {}
    for table in SEED_TABLES:
        if table not in tables:
            continue
        columns, rows = tables[table]["columns"], tables[table]["rows"]
        known = {row[1] for row in connection.exec_driver_sql(f'PRAGMA table_info("{table}")')}
        if not set(columns) <= known:
            raise ValueError(f"The seed has columns that {table} does not have")
        if rows:
            names = ", ".join(f'"{column}"' for column in columns)
            marks = ", ".join("?" for _ in columns)
            connection.exec_driver_sql(
                f'INSERT INTO "{table}" ({names}) VALUES ({marks})',
                [tuple(resolve(value) for value in row) for row in rows],
            )
        inserted[table] = len(rows)
    return inserted


def _load_seed_or_report(session, user_id: str) -> dict:
    """Load the seed inside a savepoint, so a failure undoes the seed and keeps the account."""
    connection = session.connection()
    if connection.dialect.name != "sqlite":
        return {"status": "skipped", "rows": {}, "message": "Sample data is only loaded into SQLite."}
    connection.exec_driver_sql("SAVEPOINT first_run_seed")
    try:
        rows = load_seed(connection, user_id)
    except Exception as exc:  # noqa: BLE001 - the account must still be created
        connection.exec_driver_sql("ROLLBACK TO SAVEPOINT first_run_seed")
        connection.exec_driver_sql("RELEASE SAVEPOINT first_run_seed")
        LOGGER.error("first-run sample data failed to load: %s", getattr(exc, "orig", None) or type(exc).__name__)
        return {
            "status": "failed",
            "rows": {},
            "message": "The account was created, but the sample data could not be loaded. See the backend log.",
        }
    connection.exec_driver_sql("RELEASE SAVEPOINT first_run_seed")
    if not rows:
        return {"status": "skipped", "rows": {}, "message": "The database already has mission data."}
    return {"status": "loaded", "rows": rows, "message": None}


@router.get("/api/auth/setup-status")
def setup_status() -> dict:
    return {"needs_setup": needs_setup()}


@router.post("/api/auth/first-run-setup", status_code=201)
def first_run_setup(payload: FirstRunSetupRequest, request: Request, response: Response) -> dict:
    require_trusted_origin(request)
    if not is_same_computer(request):
        raise HTTPException(status_code=403, detail=NOT_LOCAL)
    client_ip = request.client.host
    if login_is_throttled(client_ip):
        raise HTTPException(status_code=429, detail="Too many attempts. Try again later.")

    def refuse(status_code: int, detail: str) -> HTTPException:
        note_login_failure(client_ip)
        return HTTPException(status_code=status_code, detail=detail)

    if not needs_setup():
        raise refuse(409, SETUP_CLOSED)
    password = payload.password.get_secret_value()
    if password != payload.confirm_password.get_secret_value():
        raise refuse(422, "The two passwords are different.")
    try:
        encoded_hash = hash_password(password)
    except ValueError as exc:
        raise refuse(422, str(exc)) from None

    user_id = uuid.uuid4().hex
    request_id = getattr(request.state, "request_id", "request-unavailable")
    with SessionLocal() as session:
        # Holding the write lock from the check to the commit means only one of two callers can win.
        begin_write_transaction(session)
        if session.scalar(select(func.count()).select_from(UserRecord)):
            raise refuse(409, SETUP_CLOSED)
        record = UserRecord(
            id=user_id,
            full_name=GENERAL_FULL_NAME,
            username=GENERAL_USERNAME,
            email=None,
            password_hash=encoded_hash,
            requested_role=None,
            role="GENERAL",
            account_status="APPROVED",
            approved_at=utcnow_naive(),
        )
        session.add(record)
        session.flush()
        session.add(AuditLogRecord(
            id=secrets.token_hex(16),
            actor_user_id=user_id,
            actor_name=GENERAL_FULL_NAME,
            event_type="general_first_run_setup",
            target_type="user",
            target_id=user_id,
            outcome="success",
            reason="Initial General account created on the first-time setup screen",
            request_id=request_id,
            metadata_json=json.dumps({"actor_role": "GENERAL", "client_ip": client_ip}, sort_keys=True),
        ))
        session.flush()
        seed = _load_seed_or_report(session, user_id)
        session.commit()
        user = principal_from_record(record)

    LOGGER.info("first-run account created")
    if seed["status"] == "loaded":
        operator_state.restore()
    clear_login_failures(client_ip)
    return {**start_session(user, response), "seed": seed}
