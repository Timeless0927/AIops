"""Public session projection through the real identity/session owners."""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest

from aiops.domain.identity import SQLiteIdentityStore
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.gateway_sessions import GatewaySessions
from apps.aiops_k8s_gateway.identity_administration import IdentityAdministration
from apps.aiops_k8s_gateway.identity_http import IdentityHTTPAdapter


class Request:
    command = "GET"

    def __init__(self, headers=None):
        self.headers = headers or {}
        self.status = None
        self.payload = None
        self.response_headers = {}

    def write_json(self, status, payload, *, headers=None):
        self.status, self.payload = status, payload
        self.response_headers = headers or {}


@pytest.fixture
def identity(tmp_path):
    database = GatewayDatabase(tmp_path / "gateway.db")
    now = [100.0]
    ids = itertools.count(1)
    identities = IdentityAdministration(
        database, clock=lambda: now[0], id_factory=lambda prefix: f"{prefix}-{next(ids)}",
    )
    _, user = identities.mutate(
        collection="users", target_id=None,
        payload={"username": "alice", "display_name": "Alice", "password": "synthetic-password"},
        actor_id="setup", reason="test identity", action="users_create", request_id="setup",
    )

    def active_actor(username):
        store = SQLiteIdentityStore(database.db_path)
        try:
            return store.get_actor(username)
        finally:
            store.close()

    sessions = GatewaySessions(
        database, clock=lambda: now[0], token_factory=lambda: f"synthetic-session-{next(ids)}",
        active_actor_lookup=active_actor,
    )

    def login_not_used(_username, _password):
        raise AssertionError("session projection must not authenticate or issue sessions")

    adapter = IdentityHTTPAdapter(
        sessions, identities, GatewayAudit(database, clock=lambda: now[0]), login_not_used,
        lambda _handler: "req-session-test",
        lambda code, message, request_id: {"error": {"code": code, "message": message}, "request_id": request_id},
    )
    return SimpleNamespace(
        database=database, identities=identities, sessions=sessions, adapter=adapter,
        actor=active_actor("alice"), user=user, now=now,
    )


def project(identity, headers=None):
    request = Request(headers)
    assert identity.adapter.dispatch(request, "/auth/session")
    assert request.status == 200
    assert request.response_headers == {"Cache-Control": "no-store", "Vary": "Cookie, Authorization"}
    assert set(request.payload) == {"request_id", "actor"}
    return request.payload


@pytest.mark.parametrize("state", ["missing", "invalid", "malformed", "expired", "revoked", "disabled"])
def test_anonymous_projection_does_not_authorize_protected_reads(identity, state):
    headers = {}
    if state != "missing":
        session = identity.sessions.issue(identity.actor)
        headers = {"Cookie": f"aiops_session={session.token}"}
        if state == "invalid":
            headers = {"Cookie": "aiops_session=unknown"}
        elif state == "malformed":
            headers = {"Cookie": 'aiops_session="unterminated'}
        elif state == "expired":
            identity.now[0] = session.expires_at
        elif state == "revoked":
            identity.sessions.revoke(session.token)
        elif state == "disabled":
            identity.identities.mutate(
                collection="users", target_id=identity.user["id"], payload={"active": False},
                actor_id="setup", reason="disable test user", action="users_update", request_id="disable",
            )
    assert project(identity, headers)["actor"] is None
    for path in ("/api/v1/actor", "/auth/csrf"):
        protected = Request(headers)
        assert identity.adapter.dispatch(protected, path)
        assert protected.status == 401
        assert protected.payload["error"]["code"] == "unauthorized"


@pytest.mark.parametrize("mode", ["cookie", "bearer"])
def test_current_actor_projection_does_not_issue_extend_or_refresh_session(identity, mode):
    session = identity.sessions.issue(identity.actor)
    headers = ({"Cookie": f"aiops_session={session.token}"} if mode == "cookie"
               else {"Authorization": f"Bearer {session.token}"})
    identity.now[0] += 301
    with identity.database.connect() as conn:
        before = [tuple(row) for row in conn.execute("SELECT * FROM sessions")]
    actor = project(identity, headers)["actor"]
    assert actor == identity.sessions.actor_view(identity.actor)
    assert not identity.sessions.is_fresh(session.token)
    with identity.database.connect() as conn:
        assert [tuple(row) for row in conn.execute("SELECT * FROM sessions")] == before


def test_projection_reflects_current_identity_and_role_bindings(identity):
    session = identity.sessions.issue(identity.actor)
    headers = {"Cookie": f"aiops_session={session.token}"}
    assert project(identity, headers)["actor"]["is_platform_administrator"] is False
    identity.identities.ensure_platform_administrator(identity.actor.actor_id)
    actor = project(identity, headers)["actor"]
    assert actor["display_name"] == "Alice"
    assert actor["roles"] == ["platform_administrator"]
    assert actor["is_platform_administrator"] is True


def test_projection_does_not_bypass_csrf_or_refresh_fresh_auth(identity):
    identity.identities.ensure_platform_administrator(identity.actor.actor_id)
    session = identity.sessions.issue(identity.actor)
    headers = {"Cookie": f"aiops_session={session.token}"}
    identity.now[0] += 301
    project(identity, headers)
    logout = Request(headers)
    logout.command = "POST"
    assert identity.adapter.dispatch(logout, "/auth/logout")
    assert logout.status == 403
    assert logout.payload["error"]["code"] == "csrf_required"
    fresh = Request(headers)
    assert not identity.adapter.require_fresh_auth(
        fresh, identity.sessions.lookup(session.token), "req-fresh",
        audit_target=("users", None, "users_create"), reason="test fresh auth",
    )
    assert fresh.status == 403
    assert fresh.payload["error"]["code"] == "fresh_auth_required"


@pytest.mark.parametrize("authenticated", [False, True])
def test_session_projection_contract(identity, authenticated):
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    operation = spec["paths"]["/auth/session"]["get"]
    assert operation["security"] == []
    schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    headers = {}
    if authenticated:
        session = identity.sessions.issue(identity.actor)
        headers = {"Cookie": f"aiops_session={session.token}"}
    payload = project(identity, headers)
    validator = jsonschema.Draft202012Validator(schema, resolver=jsonschema.RefResolver.from_schema(spec))
    validator.validate(payload)
    for invalid in ({"request_id": "req"}, {**payload, "token": "must-not-leak"}):
        with pytest.raises(jsonschema.ValidationError):
            validator.validate(invalid)
