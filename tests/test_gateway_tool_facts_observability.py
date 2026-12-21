"""Fact storage/history boundaries; synthetic admitted rows do not authorize dispatch."""
from tool_access_fixtures import issuing_input
from test_dsh_tool_proxy_contract import fact_context
import copy
from dataclasses import replace
import itertools
import json
import sqlite3

import pytest

from aiops.contracts.dsh import DshContractError, canonical_json, validate
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway.gateway_db import token_hash
from apps.aiops_k8s_gateway.tool_access import ToolContext, ToolPrincipal
from apps.aiops_k8s_gateway.tool_facts import ToolFacts
from apps.aiops_k8s_gateway.tool_registry import ToolRegistry
from dsh_tool_contract_fixtures import tool_fact
from test_dsh_tool_proxy_contract import observability_fact
from tool_access_fixtures import change, rows, tool_state


KINDS = ("prometheus.metric.v1", "loki.logs.v1", "topology.service.v1")


def fact_state(tmp_path, *, state=None):
    f = tool_state(tmp_path, state=state)
    f.chats = ChatSessions(f.state.database, clock=lambda: f.state.now[0])
    f.owner = ToolFacts(f.state.database, authorization=f.state.authorization,
                        chats=f.chats, clock=lambda: f.state.now[0])
    f.context = ToolContext("chat", "chat-1", "native-1", f.scope.actor_id,
                           f.scope.deployment_target_id, f.scope.binding_fingerprint)
    f.tools = ToolRegistry(f.state.database, adapters={}, mcp=None, clock=lambda: f.state.now[0])
    f.admin = f.state.session("admin")
    f.ids = itertools.count(1)
    f.registrations = {}
    for index, kind in enumerate(KINDS):
        f.registrations[kind] = register(f, f"observation_{index}")
    return f


def register(f, name, version=1, title="Original observation display"):
    # Drafts only: this fixture must not enable an observability tool or issue a grant for it.
    return f.tools.register(specification={"tool_id": name, "version": version,
        "provider_kind": "builtin", "provider_ref": {"adapter": "fixture.only", "adapter_version": 1},
        "input_schema": {"type": "object", "additionalProperties": False, "properties": {}},
        "output_schema": {"type": "object"}, "risk": "read", "resource_types": ["k8s.deployment@1"],
        "max_result_bytes": 32768, "timeout_seconds": 12, "description": "Storage fixture only",
        "display": {"title": title, "sections": []}},
        session=f.admin, reason="storage fixture", request_id=f"draft-{name}-{version}")


def observed(f, kind=KINDS[0]):
    fact = observability_fact(kind)
    fact.update(fact_id=f"observed-{next(f.ids)}", deployment_target_id=f.scope.deployment_target_id,
                binding_fingerprint=f.scope.binding_fingerprint)
    if kind != KINDS[2]:
        fact['scope']['owner_scrape_interval_seconds'] = 15
    # Preserve arbitrary topology data, nanosecond offsets and large integers as facts.
    if kind == KINDS[2]:
        fact["data"] = {"label": "中文", "value": 9007199254740993, "number": -0.0}
    return validate("DshObservabilityToolFact", fact)


def admitted(f, revision, *, state="admitted"):
    call_id = f"storage-call-{next(f.ids)}"
    with f.state.database.connect() as conn:
        grant = dict(conn.execute("""SELECT g.*,s.context_kind,s.context_id FROM tool_grants g
            JOIN tool_sessions s ON s.id=g.tool_session_id WHERE g.handle_sha256=?""",
                                  (token_hash(f.grant["capability"]),)).fetchone())
        conn.execute("""INSERT INTO tool_calls
            (id,tool_grant_id,request_id,tool_call_id,tool_revision,arguments_sha256,
             transport_key_id,state,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (call_id, grant["id"], f"request-{call_id}", call_id, revision, "a" * 64,
             "fixture-transport", state, f.state.now[0], f.state.now[0]))
    return grant, call_id


def persist(f, fact, *, anchor=None, finish=True, revision=None):
    revision = revision or f.registrations[fact["query_type"]]["tool_revision"]
    grant, call_id = admitted(f, revision)
    payload = canonical_json(fact)
    with f.state.database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        metadata = (f.chats.metadata_in(conn, f.principal.actor_id, "chat-1")
                    if grant["context_kind"] == "chat" else None)
        f.owner.persist_in(conn, grant, call_id, fact, payload, anchor, metadata)
        if finish:
            conn.execute("UPDATE tool_grants SET result_bytes_used=result_bytes_used+? WHERE id=?",
                         (len(payload), grant["id"]))
            conn.execute("UPDATE tool_calls SET state='fetched',fact_id=?,result_bytes=? WHERE id=?",
                         (fact["fact_id"], len(payload), call_id))
    return call_id


def history(f, ids, *, context=None, principal=None):
    with f.state.database.connect() as conn:
        return f.core.accepted_facts_in(conn, context=context or f.context, fact_ids=ids, principal=principal or f.principal, input_operation_id=issuing_input(f, f.grant))


def generic(f):
    fact = tool_fact()
    fact.update(fact_id="generic-fact", tool_revision="k8s_deployment_status@1",
                resource_type="k8s.deployment@1", target_id=f.scope.deployment_target_id,
                binding_fingerprint=f.scope.binding_fingerprint,
                deployment_created_at="2026-10-25T01:00:00.12345678901234567890+01:00")
    return validate("DshToolFact", fact)


def test_mixed_original_payloads_history_and_registration_revision_survive_reopen(tmp_path):
    f = fact_state(tmp_path)
    facts = [generic(f), *[observed(f, kind) for kind in KINDS]]
    persist(f, facts[0], revision=facts[0]["tool_revision"])
    for fact in facts[1:]:
        persist(f, fact)
    saved = rows(f, "tool_fact_payloads")
    assert [row["payload_json"].encode() for row in saved] == [canonical_json(fact) for fact in facts]
    assert [row["tool_revision"] for row in saved] == ["k8s_deployment_status@1",
        *[f.registrations[kind]["tool_revision"] for kind in KINDS]]
    for registration in f.registrations.values():
        register(f, registration["tool_id"], version=2, title="New revision display")
        f.tools.transition(registration["tool_revision"], state="revoked", expected_seq=1,
            session=f.admin, reason="retained history", request_id="revoke")
    f.state.now[0] += 901  # Expired grants and revoked registrations do not erase history.
    f.core = f.build()
    ids = [fact["fact_id"] for fact in facts]
    accepted = history(f, [*ids, ids[0], "unknown"])
    assert [item["fact"] for item in accepted] == facts
    assert [item["tool_revision"] for item in accepted] == [row["tool_revision"] for row in saved]
    assert [item["display"]["title"] for item in accepted] == ["Deployment status"] + [
        "Original observation display"] * 3
    assert validate("DshFactsResponse", {"request_id": "history", "facts": accepted, "fact_context": fact_context(accepted)})["facts"] == accepted


@pytest.mark.parametrize("pinned", [False, True])
def test_observations_never_pin_or_rewrite_deployment_anchor(tmp_path, pinned):
    f = fact_state(tmp_path)
    if pinned:
        fact = generic(f)
        persist(f, fact, revision=fact["tool_revision"], anchor={"metadata": {"uid": "original"}})
    before = rows(f, "tool_session_anchors")
    for kind in KINDS:
        persist(f, observed(f, kind), anchor={"metadata": {"uid": "forged-replacement"}})
    assert rows(f, "tool_session_anchors") == before
    if pinned:
        assert before[0]["deployment_created_at"] == fact["deployment_created_at"]


@pytest.mark.parametrize("field,value", [("tool_revision", "k8s_deployment_status@1"),
    ("display", {"title": "Forged", "sections": []}), ("resource_type", "k8s.deployment@1")])
def test_observability_payload_cannot_impersonate_revision_or_display(tmp_path, field, value):
    f = fact_state(tmp_path)
    fact = observed(f)
    fact[field] = value
    with pytest.raises(DshContractError):
        persist(f, fact, anchor={"metadata": {"uid": "forged"}})
    assert rows(f, "tool_fact_payloads") == rows(f, "tool_session_anchors") == []
    assert rows(f, "tool_calls")[-1]["state"] == "admitted"


@pytest.mark.parametrize("problem", ["unknown_call", "wrong_grant", "failed", "pending", "fetched"])
def test_observability_requires_its_own_admitted_registered_call(tmp_path, problem):
    f = fact_state(tmp_path)
    fact = observed(f)
    grant, call_id = admitted(f, f.registrations[KINDS[0]]["tool_revision"],
        state=problem if problem in {"failed", "pending", "fetched"} else "admitted")
    if problem == "unknown_call":
        call_id = "missing"
    if problem == "wrong_grant":
        grant = {**grant, "id": "different-grant"}
    with pytest.raises(ValueError, match="admitted registered call"):
        with f.state.database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            f.owner.persist_in(conn, grant, call_id, fact, canonical_json(fact), None,
                               f.chats.metadata_in(conn, f.principal.actor_id, "chat-1"))
    assert rows(f, "tool_fact_payloads") == []


@pytest.mark.parametrize("event", ["permission", "login", "foreign", "binding", "environment",
    "native", "context", "expired", "deleted"])
def test_observed_history_rechecks_current_reader_and_context(tmp_path, event):
    f = fact_state(tmp_path)
    fact = observed(f)
    persist(f, fact)
    assert history(f, [fact["fact_id"]])[0]["fact"] == fact
    principal, context = f.principal, f.context
    if event == "permission":
        change(f, "UPDATE role_bindings SET active=0 WHERE role='sre'")
    elif event == "login":
        f.state.sessions.revoke(f.session.token)
    elif event == "foreign":
        other = f.state.session("bob")
        principal = ToolPrincipal("user", other.actor.actor_id, token_hash(other.token))
    elif event == "binding":
        change(f, "UPDATE resource_bindings SET revision=revision+1")
    elif event == "environment":
        change(f, "UPDATE clusters SET environment='test'")
    elif event in {"native", "context"}:
        context = replace(context, **({"native_id": "foreign"} if event == "native" else {"context_id": "foreign"}))
    elif event == "expired":
        f.state.now[0] = rows(f, "tool_fact_payloads")[0]["chat_expires_at"]
        renewed = f.state.session()
        principal = ToolPrincipal("user", renewed.actor.actor_id, token_hash(renewed.token))
    else:
        f.chats.delete(f.principal.actor_id, "chat-1", idempotency_key="delete")
    assert history(f, [fact["fact_id"]], context=context, principal=principal) == []
    assert rows(f, "tool_calls")[-1]["state"] == "fetched"


def test_only_fetched_matching_payloads_read_and_retention_keeps_durable_records(tmp_path):
    f = fact_state(tmp_path)
    facts = [observed(f, kind) for kind in KINDS]
    persist(f, facts[0], finish=False)
    call_id = persist(f, facts[1])
    persist(f, facts[2])
    with f.state.database.connect() as conn:
        # An admitted row with a payload and a fact_id still is not fetched.
        conn.execute("UPDATE tool_calls SET fact_id=? WHERE state='admitted'", (facts[0]["fact_id"],))
    assert [item["fact"] for item in history(f, [fact["fact_id"] for fact in facts])] == facts[1:]
    change(f, f"DELETE FROM tool_fact_payloads WHERE tool_call_id='{call_id}'")
    assert history(f, [facts[1]["fact_id"]]) == []
    before = {table: rows(f, table) for table in (
        "tool_calls", "tool_grants", "tool_registrations", "tool_registration_events", "tool_session_anchors")}
    expiry = rows(f, "tool_fact_payloads")[0]["chat_expires_at"]
    assert f.core.purge_expired_payloads(expiry - 0.001) == 0
    assert f.core.purge_expired_payloads(expiry, limit=1) == 1
    assert f.core.purge_expired_payloads(expiry) == 1
    assert rows(f, "tool_fact_payloads") == []
    assert {table: rows(f, table) for table in before} == before


def test_investigation_observations_share_history_without_chat_retention(tmp_path, monkeypatch):
    from dsh_investigation_fixtures import setup, ingest
    state, incidents, _, _ = setup(tmp_path)
    # The source owner establishes the real, frozen principal; no model input is started.
    _, investigation_id = ingest(incidents, monkeypatch)
    f = fact_state(tmp_path, state=state)
    f.scope = state.authorization.authorize_alert_read(investigation_id, request_id="storage-investigation")
    f.principal = ToolPrincipal("alert", f.scope.actor_id, alert_investigation_id=investigation_id)
    f.contexts[investigation_id] = "native-alert"
    f.grant = f.issue(principal=f.principal, scope=f.scope, context_id=investigation_id,
        native_id="native-alert", context_kind="investigation")
    f.context = ToolContext("investigation", investigation_id, "native-alert", f.scope.actor_id,
                            f.scope.deployment_target_id, f.scope.binding_fingerprint)
    facts = [observed(f, kind) for kind in KINDS]
    for fact in facts:
        persist(f, fact)
    assert [item["fact"] for item in history(f, [fact["fact_id"] for fact in facts])] == facts
    saved = rows(f, "tool_fact_payloads")
    assert all(row["investigation_id"] == investigation_id and row["chat_id"] is None
               and row["chat_expires_at"] is None for row in saved)
    assert f.core.purge_expired_payloads(state.now[0] + 10000000) == 0
    assert rows(f, "tool_fact_payloads") == saved
    other = replace(f.principal, alert_investigation_id="other-investigation")
    assert history(f, [facts[0]["fact_id"]], principal=other) == []


def test_fetched_call_must_reference_the_persisted_fact_id(tmp_path):
    f = fact_state(tmp_path)
    fact = observed(f)
    call_id = persist(f, fact, finish=False)
    with f.state.database.connect() as conn:
        conn.execute("UPDATE tool_calls SET state='fetched',fact_id='different-fact' WHERE id=?", (call_id,))
    assert rows(f, "tool_fact_payloads")[0]["fact_id"] == fact["fact_id"]
    assert history(f, [fact["fact_id"], "different-fact"]) == []


@pytest.mark.parametrize("point", ["payload", "budget", "fetched", "audit"])
def test_same_transaction_storage_failure_rolls_back_observation_and_delivery(tmp_path, point):
    f = fact_state(tmp_path)
    fact = observed(f)
    grant, call_id = admitted(f, f.registrations[KINDS[0]]["tool_revision"])
    statements = {
        "payload": "BEFORE INSERT ON tool_fact_payloads",
        "budget": "BEFORE UPDATE OF result_bytes_used ON tool_grants",
        "fetched": "BEFORE UPDATE OF state ON tool_calls WHEN NEW.state='fetched'",
        "audit": "BEFORE INSERT ON admin_audit WHEN NEW.action='tool_call_fetched'",
    }
    change(f, f"CREATE TRIGGER reject_delivery {statements[point]} BEGIN SELECT RAISE(ABORT,'delivery failed'); END")
    before = {table: rows(f, table) for table in (
        "tool_calls", "tool_grants", "tool_fact_payloads", "tool_session_anchors", "admin_audit")}
    with pytest.raises(sqlite3.IntegrityError, match="delivery failed"):
        with f.state.database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            payload = canonical_json(fact)
            f.owner.persist_in(conn, grant, call_id, fact, payload, {"metadata": {"uid": "unused"}},
                               f.chats.metadata_in(conn, f.principal.actor_id, "chat-1"))
            conn.execute("UPDATE tool_grants SET result_bytes_used=result_bytes_used+? WHERE id=?",
                         (len(payload), grant["id"]))
            conn.execute("UPDATE tool_calls SET state='fetched',fact_id=?,result_bytes=? WHERE id=?",
                         (fact["fact_id"], len(payload), call_id))
            conn.execute("""INSERT INTO admin_audit
                (actor_id,action,target_type,target_id,reason,request_id,result,created_at)
                VALUES (?,'tool_call_fetched','tool-call',?,'fetched','storage-test','success',?)""",
                (f.principal.actor_id, call_id, f.state.now[0]))
    assert {table: rows(f, table) for table in before} == before
    assert history(f, [fact["fact_id"]]) == []


def store_payload_in(conn, f, grant, call_id, fact, payload):
    f.owner.persist_in(conn, grant, call_id, fact, payload, {"metadata": {"uid": "must-not-pin"}},
                       f.chats.metadata_in(conn, f.principal.actor_id, "chat-1"))
    conn.execute("UPDATE tool_grants SET result_bytes_used=result_bytes_used+? WHERE id=?",
                 (len(payload), grant["id"]))
    conn.execute("UPDATE tool_calls SET state='fetched',fact_id=?,result_bytes=? WHERE id=?",
                 (fact["fact_id"], len(payload), call_id))


@pytest.mark.parametrize("difference", ["fact_id", "source", "boolean", "decimal_precision",
    "large_number_precision", "underflow", "numeric_decode_loss"])
def test_observation_payload_must_match_validated_fact_without_numeric_coercion(tmp_path, difference):
    f = fact_state(tmp_path)
    fact = observed(f, KINDS[2])
    if difference == "boolean":
        fact["data"] = {"value": True}
    elif difference == "decimal_precision":
        fact["data"] = {"value": 0.1}
    elif difference == "large_number_precision":
        fact["data"] = {"value": 9007199254740992.0}
    elif difference == "underflow":
        fact["data"] = {"value": 0.0}
    elif difference == "numeric_decode_loss":
        fact["data"] = {"value": 9007199254740993}
    other = copy.deepcopy(fact)
    if difference == "fact_id":
        other["fact_id"] = "different-payload-id"
    elif difference == "source":
        other["source"]["integration_id"] = "different-source"
    elif difference == "boolean":
        other["data"]["value"] = 1
    payload = canonical_json(other)
    replacements = {
        "decimal_precision": (b'"value":0.1', b'"value":0.100000000000000001'),
        "large_number_precision": (b'"value":9007199254740992.0', b'"value":9007199254740993.0'),
        "underflow": (b'"value":0.0', b'"value":1e-4000'),
        "numeric_decode_loss": (b'"value":9007199254740993', b'"value":9007199254740993.0'),
    }
    if difference in replacements:
        before, after = replacements[difference]
        assert before in payload
        payload = payload.replace(before, after)
    validate("DshObservabilityToolFact", fact)
    validate("DshObservabilityToolFact", json.loads(payload))
    grant, call_id = admitted(f, f.registrations[KINDS[2]]["tool_revision"])
    before = {table: rows(f, table) for table in (
        "tool_calls", "tool_grants", "tool_fact_payloads", "tool_session_anchors", "admin_audit")}
    with pytest.raises(ValueError):
        with f.state.database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # Also prove a prior write in this caller-owned transaction rolls back.
            conn.execute("UPDATE tool_grants SET result_bytes_used=1 WHERE id=?", (grant["id"],))
            store_payload_in(conn, f, grant, call_id, fact, payload)
    assert {table: rows(f, table) for table in before} == before
    assert history(f, [fact["fact_id"]]) == []


@pytest.mark.parametrize("invalid", ["syntax", "schema", "duplicate", "nonfinite", "utf8"])
def test_observation_payload_rejects_invalid_json_and_fact(tmp_path, invalid):
    f = fact_state(tmp_path)
    fact = observed(f, KINDS[2])
    payload = canonical_json(fact)
    payload = {
        "syntax": b'{', "schema": b'{}',
        "duplicate": b'{"fact_id":"shadowed",' + payload[1:],
        "nonfinite": payload.replace(b'"number":-0.0', b'"number":NaN'),
        "utf8": b'\xff',
    }[invalid]
    grant, call_id = admitted(f, f.registrations[KINDS[2]]["tool_revision"])
    with pytest.raises(ValueError):
        with f.state.database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            store_payload_in(conn, f, grant, call_id, fact, payload)
    assert rows(f, "tool_fact_payloads") == rows(f, "tool_session_anchors") == []
    assert rows(f, "tool_calls")[-1]["state"] == "admitted"
    assert rows(f, "tool_grants")[-1]["result_bytes_used"] == 0


@pytest.mark.parametrize("kind", KINDS)
def test_observation_payload_preserves_semantically_equal_noncanonical_bytes(tmp_path, kind):
    f = fact_state(tmp_path)
    fact = observed(f, kind)
    if kind == KINDS[2]:
        fact["data"].update(equivalent_number=1, escaped="中文")
    payload = json.dumps(fact, ensure_ascii=kind == KINDS[2], indent=2).encode()
    # JSON numbers may have equivalent spellings; a bool remains a distinct type.
    payload = payload.replace(b'"equivalent_number": 1,', b'"equivalent_number": 1e0,')
    assert payload != canonical_json(fact)
    grant, call_id = admitted(f, f.registrations[kind]["tool_revision"])
    with f.state.database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        store_payload_in(conn, f, grant, call_id, fact, payload)
    saved = rows(f, "tool_fact_payloads")[0]
    assert saved["payload_json"].encode() == payload
    assert saved["tool_revision"] == f.registrations[kind]["tool_revision"]
    assert history(f, [fact["fact_id"]]) == [{"tool_revision": saved["tool_revision"], "fact": json.loads(payload),
        "display": f.registrations[kind]["display"]}]
    assert rows(f, "tool_session_anchors") == []


def test_old_and_interval15_payloads_keep_exact_history_and_retention(tmp_path):
    f=fact_state(tmp_path)
    old=observed(f)
    old['scope'].pop('owner_scrape_interval_seconds',None)
    new=observed(f)
    new['scope']['owner_scrape_interval_seconds']=15
    ids=[old['fact_id'],new['fact_id']]
    for fact in (old,new):persist(f,fact)
    accepted=history(f,ids)
    assert [row['fact'] for row in accepted]==[old,new]
    assert 'owner_scrape_interval_seconds' not in accepted[0]['fact']['scope']
    assert accepted[1]['fact']['scope']['owner_scrape_interval_seconds']==15
    originals=rows(f,'tool_calls')
    expiry=max(row['chat_expires_at'] for row in rows(f,'tool_fact_payloads'))
    assert f.core.purge_expired_payloads(expiry)==2
    assert rows(f,'tool_calls')==originals
