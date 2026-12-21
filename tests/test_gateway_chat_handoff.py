"""Native Handoff owns new transfer; historical Human Input and pins stay durable."""

from apps.aiops_k8s_gateway.chat_handoffs import ChatHandoffs
from apps.aiops_k8s_gateway.investigation_events import InvestigationEvents
from dsh_handoff_fixtures import handoff_state, transfer


def test_native_transfer_is_human_input_and_saved_receipt_survives_source_delete(
    tmp_path,
):
    env = handoff_state(tmp_path)
    state, _, _, _, _, chats, _, native, session, chat_id, _handoffs, _ = env
    assert not hasattr(ChatHandoffs, "execute")
    accepted = transfer(env)
    events = InvestigationEvents(state.database).list(accepted["investigation_id"])[
        "events"
    ]
    assertions = [e for e in events if e["type"] == "human_input.assertion"]
    assert len(assertions) == 2
    assert {e["payload"]["source"] for e in assertions} == {"chat_handoff"}
    native.fail_history = True
    assert transfer(env) == {**accepted, "idempotent": True}
    chats.delete(session.actor.actor_id, chat_id, idempotency_key="delete-source")
    assert (
        InvestigationEvents(state.database).list(accepted["investigation_id"])["events"]
        == events
    )
    with state.database.connect() as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM chat_handoffs WHERE id=?", (accepted["id"],)
            ).fetchone()[0]
            == 1
        )
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
