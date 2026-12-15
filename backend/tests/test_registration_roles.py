"""Registration without a role: the applicant never chooses one, there is no registration ID or status lookup, the sign-in page says "waiting" or
"rejected" only after a correct password, and only a signed-in General approves, rejects and assigns roles."""
from __future__ import annotations

import json
import uuid
from datetime import datetime

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import app
from app.persistence.database import AuditLogRecord, SessionLocal, SessionRecord, UserRecord, utcnow_naive
from app.security import hash_password, token_digest
from conftest import GENERAL_PASSWORD, OPERATOR_PASSWORD, register_and_approve

GENERIC = "Invalid username or password"


def register(client, username=None, **extra):
    username = username or f"applicant-{uuid.uuid4().hex[:8]}"
    response = client.post("/api/auth/register", json={"full_name": "New Applicant", "username": username, "password": OPERATOR_PASSWORD, "justification": "Test", **extra})
    assert response.status_code == 201, response.text
    return username, response.json()


def stored(username):
    with SessionLocal() as db:
        return db.scalar(select(UserRecord).where(UserRecord.username == username))


def sign_in(username, password=OPERATOR_PASSWORD):
    return TestClient(app).post("/api/auth/login", json={"username": username, "password": password})


def decide(general, user_id, decision, **body):
    return general.post(f"/api/general/users/{user_id}/decision", json={"decision": decision, **body})


def test_any_role_sent_with_a_registration_is_ignored(general_client):
    applicant = TestClient(app)
    username, receipt = register(applicant, role="GENERAL", requested_role="GENERAL", account_status="APPROVED", approved_by="someone", is_general=True,
                                 permissions=["user.manage"])
    assert receipt == {"status": "PENDING"}
    row = stored(username)
    assert row.role is None and row.requested_role is None and row.account_status == "PENDING" and row.approved_by is None
    assert sign_in(username).status_code == 403                                                # it cannot sign in
    assert applicant.get("/api/general/users").status_code == 401                              # and holds no session
    assert applicant.post("/api/simulations", json={}).status_code == 401


def test_there_is_no_registration_status_endpoint(general_client):
    username, _receipt = register(TestClient(app))
    user_id = stored(username).id
    assert TestClient(app).get(f"/api/auth/registration/{user_id}").status_code == 404
    assert not any("/api/auth/registration" in getattr(route, "path", "") for route in app.routes)


def test_waiting_and_rejected_are_said_only_for_the_correct_password(general_client):
    general, _ = general_client
    waiting, _r = register(TestClient(app))
    rejected, _r = register(TestClient(app))
    assert decide(general, stored(rejected).id, "reject", rejection_message="Not a project member.").status_code == 200

    pending = sign_in(waiting)
    assert pending.status_code == 403 and pending.json()["detail"] == {
        "code": "account_pending", "message": "Your registration request is waiting for approval by a General. You can sign in once it is approved."}
    refused = sign_in(rejected)
    assert refused.status_code == 403 and refused.json()["detail"] == {
        "code": "account_rejected", "message": "Your registration request was rejected. Reason given: Not a project member."}
    for response in (pending, refused):
        assert "trinetra_session" not in response.cookies

    # a wrong password looks exactly like an unknown username: nobody can find out which usernames exist
    answers = [sign_in(name, "Wrong-Password-123!") for name in (waiting, rejected, "nobody-here")]
    assert [(a.status_code, a.json()["detail"]) for a in answers] == [(401, GENERIC)] * 3


def test_a_session_of_an_account_that_is_not_approved_opens_nothing(general_client):
    username, _receipt = register(TestClient(app))
    token = "forged-session-token"
    with SessionLocal() as db:                       # even a session row for a waiting account is refused
        db.add(SessionRecord(id=uuid.uuid4().hex, user_id=stored(username).id, token_hash=token_digest(token), csrf_token="c",
                             expires_at=datetime(2999, 1, 1)))
        db.commit()
    client = TestClient(app)
    client.cookies.set("trinetra_session", token)
    for path in ("/api/auth/session", "/api/general/users", "/api/replay/flights", "/api/general/audit"):
        assert client.get(path).status_code == 401, path
    assert client.post("/api/simulations", json={}, headers={"X-CSRF-Token": "c"}).status_code == 401


def test_only_a_signed_in_general_can_approve_reject_or_assign_a_role(general_client, operator_client):
    general, _ = general_client
    operator, _operator_user = operator_client
    username, _receipt = register(TestClient(app))
    user_id = stored(username).id
    for body in ({"decision": "approve", "role": "OPERATOR"}, {"decision": "reject"}, {"decision": "hold"}):
        assert TestClient(app).post(f"/api/general/users/{user_id}/decision", json=body).status_code == 401
        assert operator.post(f"/api/general/users/{user_id}/decision", json=body).status_code == 403
    assert operator.put(f"/api/general/users/{user_id}/role", json={"role": "GENERAL"}).status_code == 403
    no_csrf = TestClient(app)
    no_csrf.cookies.update(general.cookies)
    assert no_csrf.post(f"/api/general/users/{user_id}/decision", json={"decision": "approve", "role": "OPERATOR"}).status_code == 403
    assert stored(username).account_status == "PENDING" and stored(username).role is None
    assert decide(general, user_id, "approve").status_code == 409                      # a role has to be chosen
    assert decide(general, user_id, "approve", role="ADMIN").status_code == 422


def test_a_general_cannot_decide_their_own_request_or_role(general_client):
    general, user = general_client
    for body in ({"decision": "approve", "role": "GENERAL"}, {"decision": "reject"}, {"decision": "hold"}):
        refused = general.post(f"/api/general/users/{user.id}/decision", json=body)
        assert refused.status_code == 409 and "your own" in refused.json()["detail"]
    assert general.put(f"/api/general/users/{user.id}/role", json={"role": "OPERATOR"}).status_code == 409
    with SessionLocal() as db:
        assert db.get(UserRecord, user.id).role == "GENERAL"


def test_the_general_chooses_the_role_and_the_audit_log_records_who_whom_which_and_when(general_client):
    general, user = general_client
    first, _r = register(TestClient(app))
    second, _r = register(TestClient(app))
    before = utcnow_naive()
    assert decide(general, stored(first).id, "approve", role="GENERAL").status_code == 200
    assert decide(general, stored(second).id, "reject").status_code == 200
    assert stored(first).role == "GENERAL" and sign_in(first).json()["user"]["role"] == "GENERAL"
    with SessionLocal() as db:
        approved = db.scalar(select(AuditLogRecord).where(AuditLogRecord.event_type == "registration_approved"))
        rejected = db.scalar(select(AuditLogRecord).where(AuditLogRecord.event_type == "registration_rejected"))
    assert approved.actor_user_id == user.id and approved.actor_name == user.full_name and approved.target_id == stored(first).id and approved.created_at >= before
    assert json.loads(approved.metadata_json) == {"actor_role": "GENERAL", "role": "GENERAL", "username": first, "full_name": "New Applicant"}
    assert approved.reason == f"General approved the registration of {first} and assigned the role GENERAL"
    assert rejected.actor_user_id == user.id and rejected.target_id == stored(second).id and json.loads(rejected.metadata_json)["username"] == second


def test_old_accounts_and_old_pending_requests_with_a_requested_role_still_work(general_client):
    """Rows written before this change: a pending request that carries a requested role, a rejected one whose password hash was erased, and an approved user."""
    general, _ = general_client
    existing = register_and_approve(general_client)
    with SessionLocal() as db:
        db.add(UserRecord(id="old-pending", full_name="Old Pending", username="old-pending", password_hash=hash_password(OPERATOR_PASSWORD),
                          requested_role="GENERAL", role=None, account_status="PENDING"))
        db.add(UserRecord(id="old-rejected", full_name="Old Rejected", username="old-rejected", password_hash=None,
                          requested_role="OPERATOR", role=None, account_status="REJECTED"))
        db.commit()
    listed = {item["username"]: item for item in general.get("/api/general/users").json()["users"]}
    assert listed["old-pending"]["account_status"] == "PENDING" and listed["old-pending"]["role"] is None and listed[existing.username]["role"] == "OPERATOR"
    assert sign_in("old-pending").json()["detail"]["code"] == "account_pending"
    assert sign_in("old-rejected").json()["detail"] == GENERIC                # its password was erased then, so it cannot prove who it is
    assert decide(general, "old-pending", "approve", role="OPERATOR").status_code == 200           # the old value is ignored
    row = stored("old-pending")
    assert row.role == "OPERATOR" and row.requested_role == "GENERAL"          # history is kept, not used
    assert sign_in(existing.username).status_code == 200


def test_a_waiting_account_does_not_reset_the_failed_sign_in_counter(general_client):
    username, _receipt = register(TestClient(app))
    client = TestClient(app)
    last = None
    for _ in range(12):
        last = client.post("/api/auth/login", json={"username": "nobody-here", "password": "Wrong-Password-123!"})
        client.post("/api/auth/login", json={"username": username, "password": OPERATOR_PASSWORD})     # a correct, waiting account in between
        if last.status_code == 429:
            break
    assert last.status_code == 429


def test_general_sign_in_still_works(general_client):
    _general, user = general_client
    assert sign_in(user.username, GENERAL_PASSWORD).status_code == 200
