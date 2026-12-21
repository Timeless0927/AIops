"""Collision rejection is one transaction through the public Chat interface."""
import json
import sqlite3
from types import SimpleNamespace

import pytest

from apps.aiops_k8s_gateway.dsh_chat import DshChatError
from apps.aiops_k8s_gateway.tool_access import ToolAccessError
from dsh_resource_target_fixtures import business_rows
from test_gateway_dsh_grant_manifest import add_tool, manifest_scene
from test_gateway_dsh_chat import start
from test_gateway_dsh_tool_access import continuation
from tool_access_fixtures import rows


TABLES = ('tool_sessions', 'tool_grants', 'tool_calls', 'dsh_chat_inputs', 'dsh_chat_links')


def collision_input(f, existing):
    if existing:
        f.submit()
        assert f.invoke(f.call(arguments={'counts': [1], 'interface': 'eth'}))['status'] == 'fetched'
    add_tool(f, 'netdev_interfaces', version=2)
    if existing:
        return continuation(SimpleNamespace(core=f.chat_core, session=f.session, chat_id=f.chat), 'r1-collision')
    value = start(f.scope.deployment_target_id)
    value.pop('query_type')
    return value


def receipt_audits(f):
    return [row for row in rows(f, 'admin_audit')
            if row['action'] in {'tool_grant_denied', 'dsh_input'}]


@pytest.mark.parametrize('existing', [False, True])
@pytest.mark.parametrize('failure', ['tool_grant_denied', 'rejected_receipt'])
def test_collision_audit_failure_rolls_back_then_same_request_rejects_idempotently(tmp_path, existing, failure):
    f = manifest_scene(tmp_path)
    value = collision_input(f, existing)
    before = {table: rows(f, table) for table in TABLES}
    before_business = business_rows(f.state)
    audits = receipt_audits(f)
    posts = [req for req in f.opener.calls if req.method == 'POST']
    condition = ("NEW.action='tool_grant_denied'" if failure == 'tool_grant_denied'
                 else "NEW.action='dsh_input' AND NEW.result='rejected'")
    with f.state.database.connect() as conn:
        conn.execute('CREATE TRIGGER deny_collision_audit BEFORE INSERT ON admin_audit WHEN ' + condition +
                     " BEGIN SELECT RAISE(ABORT, 'collision audit unavailable'); END")
    with pytest.raises(sqlite3.IntegrityError, match='collision audit unavailable'):
        f.chat_core.submit_input(f.session, f.chat, value, request_id='r1-collision')
    assert {table: rows(f, table) for table in TABLES} == before
    assert business_rows(f.state) == before_business
    assert receipt_audits(f) == audits
    assert not [row for row in rows(f, 'dsh_chat_inputs') if row['admission'] == 'reserved']
    assert [req for req in f.opener.calls if req.method == 'POST'] == posts

    with f.state.database.connect() as conn:
        conn.execute('DROP TRIGGER deny_collision_audit')
    with pytest.raises(DshChatError) as rejected:
        f.chat_core.submit_input(f.session, f.chat, value, request_id='r1-collision')
    assert rejected.value.code == 'tool_set_too_large'
    receipt = rejected.value.submission
    assert receipt['admission'] == 'rejected' and receipt['error_code'] == 'tool_set_too_large'
    assert {table: rows(f, table) for table in TABLES[:3]} == {table: before[table] for table in TABLES[:3]}
    inputs = rows(f, 'dsh_chat_inputs')
    assert len(inputs) == len(before['dsh_chat_inputs']) + 1
    assert not [row for row in inputs if row['admission'] == 'reserved']
    new_audits = receipt_audits(f)[len(audits):]
    assert [(row['action'], row['result']) for row in new_audits] == [
        ('dsh_input', 'reserved'), ('tool_grant_denied', 'tool_set_too_large'), ('dsh_input', 'rejected')]
    assert json.loads(new_audits[1]['after_json'])['reason'] == 'tool_name_collision'
    assert json.loads(new_audits[2]['after_json'])['error_code'] == 'tool_set_too_large'
    assert new_audits[0]['request_id'] == new_audits[2]['request_id'] == 'r1-collision'
    assert new_audits[1]['request_id'] == receipt['input_id']
    saved_audits = receipt_audits(f)
    assert f.chat_core.submit_input(f.session, f.chat, value, request_id='r1-replay') == (receipt, False)
    assert rows(f, 'dsh_chat_inputs') == inputs and receipt_audits(f) == saved_audits
    assert [req for req in f.opener.calls if req.method == 'POST'] == posts


@pytest.mark.parametrize('existing', [False, True])
@pytest.mark.parametrize('code,cause', [
    ('runtime_state_unknown', 'tool_name_collision'),
    ('tool_set_too_large', None),
    ('tool_set_too_large', 'other_manifest_reason'),
])
def test_unknown_tool_access_error_propagates_and_rolls_back(tmp_path, monkeypatch, existing, code, cause):
    f = manifest_scene(tmp_path)
    value = collision_input(f, existing)
    before = {table: rows(f, table) for table in TABLES}
    before_business = business_rows(f.state)
    audits = receipt_audits(f)
    posts = [req for req in f.opener.calls if req.method == 'POST']
    error = ToolAccessError(code)

    def fail(conn, *args, **kwargs):
        assert conn.in_transaction
        if cause is not None:
            raise error from ValueError(cause)
        raise error

    monkeypatch.setattr(f.access, 'issue_grant_in', fail)
    with pytest.raises(ToolAccessError) as raised:
        f.chat_core.submit_input(f.session, f.chat, value, request_id='unknown-tool-error')
    assert raised.value is error
    assert {table: rows(f, table) for table in TABLES} == before
    assert business_rows(f.state) == before_business
    assert receipt_audits(f) == audits
    assert not [row for row in rows(f, 'dsh_chat_inputs') if row['admission'] == 'reserved']
    assert [req for req in f.opener.calls if req.method == 'POST'] == posts
