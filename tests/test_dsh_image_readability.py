"""Persisted image read policy without Runtime, a server or a model."""
import sqlite3

import pytest

from apps.aiops_k8s_gateway.dsh_image_readability import withheld_sequences_in


@pytest.mark.parametrize('receipts,expected', [
    ([], []),
    ([(None, None), ('complete', None)], []),
    ([('pending', None)], None),
    ([('unknown', None)], None),
    ([('failed', None)], None),
    ([('pending', 42)], [42]),
    ([('unknown', 42)], [42]),
    ([('failed', 42)], [42]),
    ([('complete', 99), ('failed', 42), ('unknown', 5), ('pending', 42)], [5, 42]),
    ([('complete', 99), ('failed', 42), ('unknown', None)], None),
])
def test_persisted_boundaries_refuse_unknown_and_preserve_exact_withheld(receipts, expected):
    # This focused DB adapter fixture models only the columns read by the
    # capability; production schema and authority are covered by read consumers.
    with sqlite3.connect(':memory:') as conn:
        conn.execute('CREATE TABLE dsh_chat_inputs '
                     '(chat_id TEXT, image_delivery_state TEXT, image_delivery_seq INTEGER)')
        conn.executemany('INSERT INTO dsh_chat_inputs VALUES (?, ?, ?)',
                         [('own', state, seq) for state, seq in receipts])
        conn.execute("INSERT INTO dsh_chat_inputs VALUES ('other', 'unknown', NULL)")
        conn.commit()
        before = conn.total_changes
        conn.execute('PRAGMA query_only=ON')
        for _ in range(2):
            assert withheld_sequences_in(conn, 'own') == expected
            assert not conn.in_transaction
        assert conn.total_changes == before


def test_persisted_boundary_read_failure_is_not_converted_to_readable():
    with sqlite3.connect(':memory:') as conn:
        with pytest.raises(sqlite3.OperationalError):
            withheld_sequences_in(conn, 'own')
