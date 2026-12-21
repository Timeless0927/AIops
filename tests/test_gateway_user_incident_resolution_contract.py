"""Direct HTTP/Report/schema consumers for manual outcome confirmation; no listener needed."""
import json
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest
from test_gateway_user_incident_resolution import resolve
from test_gateway_user_incident_resolution import scene as scene  # noqa: PLC0414 - public fixture

from apps.aiops_k8s_gateway.incident_http import IncidentHTTPAdapter


def handler(body, method='POST'):
    output = []
    return SimpleNamespace(command=method, read_json_body=lambda: body,
                           write_json=lambda status, payload: output.append((int(status), payload))), output


def adapter(s, *, authenticated=True, csrf=True, mode='cookie'):
    return IncidentHTTPAdapter(None, None, None, None, lambda _: (s.session if authenticated else None, mode),
        lambda _: 'http-request', lambda code, message, request: {'code': code, 'message': message, 'request_id': request},
        s.resolver, lambda *_: csrf, s.audit)


def test_http_contract_current_auth_csrf_body_and_durable_result(scene):
    s = scene
    spec = json.loads(Path('api/openapi/gateway-v1.json').read_text())
    route = f'/api/v1/incidents/{s.incident}/manual-resolution'
    for authenticated, csrf, status in [(False, True, 401), (True, False, 403)]:
        request, output = handler(s.body)
        assert adapter(s, authenticated=authenticated, csrf=csrf).dispatch(request, route)
        assert output[0][0] == status
    request, output = handler(s.body)
    assert adapter(s).dispatch(request, route)
    assert output[0][0] == 200
    schema = spec['components']['schemas']['ManualIncidentResolutionResponse']
    jsonschema.Draft202012Validator(schema, resolver=jsonschema.RefResolver.from_schema(spec)).validate(output[0][1])
    request2, output2 = handler(s.body)
    adapter(s).dispatch(request2, route)
    assert output2 == output
    wrong, out = handler({}, method='GET')
    assert not adapter(s).dispatch(wrong, route) and not out
    with closing(s.db.connect()) as conn:
        assert conn.execute("SELECT count(*) FROM admin_audit WHERE action='incident_manual_resolution' AND result='success'").fetchone()[0] == 1


def test_late_findings_are_retained_but_actions_never_revive(scene):
    from apps.aiops_k8s_gateway.evidence_decisions import (
        project,
        record_diagnosis_facts,
    )
    s = scene
    resolve(s)
    with closing(s.db.connect()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        result = record_diagnosis_facts(conn, request_id='late-input', investigation_id=s.investigation,
            payload={'evidence_steps': [], 'diagnosis': {'summary': 'Late findings preserved',
                'recommended_actions': [{'id': 'late-action', 'summary': 'manual review recommended',
                    'change_intent': 'generic', 'evidence_step_ids': [], 'safeguards': []}]}}, created_at=s.now[0])
        assert result['recommended_actions'][0]['stale']
        projection = project(conn, s.investigation, now=s.now[0])
        assert projection['judgment']['summary'] == 'Late findings preserved'
        assert projection['recommended_actions'][0]['stale']
        assert projection['recommended_actions'][0]['gate']['status'] == 'incomplete'


def test_manual_command_does_not_rewrite_raw_history_or_dispatch(scene):
    s = scene
    tables = ['investigations', 'dsh_investigations', 'dsh_investigation_inputs', 'investigation_events',
              'tool_fact_payloads', 'connector_commands', 'recovery_observations']
    def snapshot():
        with closing(s.db.connect()) as conn:
            return {table: [tuple(row) for row in conn.execute(f'SELECT * FROM {table} ORDER BY rowid')] for table in tables}
    before = snapshot()
    resolve(s)
    resolve(s)
    assert snapshot() == before


@pytest.mark.parametrize('body', [{}, {'reason': '', 'expected_revision': 1, 'idempotency_key': 'k'},
                                  {'reason': 'r', 'expected_revision': 1, 'idempotency_key': 'k', 'actor_id': 'forged'}])
def test_request_schema_rejects_unowned_input(body):
    spec = json.loads(Path('api/openapi/gateway-v1.json').read_text())
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.Draft202012Validator(spec['components']['schemas']['ManualIncidentResolutionRequest']).validate(body)


@pytest.mark.parametrize('audit_failure', [False, True])
def test_action_and_phase_invalidation_share_resolution_commit(scene, audit_failure):
    from test_gateway_user_incident_resolution import phase

    from apps.aiops_k8s_gateway.evidence_decisions import record_diagnosis_facts
    from apps.aiops_k8s_gateway.user_incident_resolution import (
        UserIncidentResolutionError,
    )
    s = scene
    phase(s)
    with closing(s.db.connect()) as conn, conn:
        record_diagnosis_facts(conn, request_id='existing-input', investigation_id=s.investigation,
            payload={'evidence_steps': [], 'diagnosis': {'summary': 'Earlier findings',
                'recommended_actions': [{'id': 'existing-action', 'summary': 'review',
                    'change_intent': 'generic', 'evidence_step_ids': [], 'safeguards': []}]}}, created_at=s.now[0])
        if audit_failure:
            conn.execute("CREATE TRIGGER p4_fail_audit BEFORE INSERT ON admin_audit WHEN NEW.result='success' "
                         "BEGIN SELECT RAISE(ABORT,'audit unavailable'); END")
    if audit_failure:
        with pytest.raises(UserIncidentResolutionError):
            resolve(s)
    else:
        resolve(s)
    with closing(s.db.connect()) as conn:
        assert conn.execute("SELECT stale FROM recommended_actions WHERE id='existing-action'").fetchone()[0] == (not audit_failure)
        assert conn.execute("SELECT approval_status FROM change_plan_phases WHERE id='phase-1'").fetchone()[0] == (
            'approved' if audit_failure else 'expired')
        assert conn.execute('SELECT count(*) FROM manual_resolutions').fetchone()[0] == (not audit_failure)
