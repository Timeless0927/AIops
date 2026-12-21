"""Load declared, already-admitted legacy history; never execute a Chat writer.

The four samples contain fixed identities, positions and ancestry. The loader
does not choose a source from live state, reserve an operation, invoke a model,
or reproduce the retired edit/reload algorithm. Snapshots below are historical test data; the public API only returns metadata.
"""

import hashlib
import json
from types import SimpleNamespace

_SAMPLES = {
    "original": (("u0", "user", None, None, 1, "旧问题"),
                 ("a0", "assistant", "u0", "u0", 2, "保存的旧答案")),
    "edit": (("u1", "user", None, None, 3, "旧编辑问题"),
             ("a1", "assistant", "u1", "u1", 4, "保存的旧答案")),
    "reload": (("a2", "assistant", "u0", "u0", 3, "保存的旧答案"),),
    "reload-edit": (("a3", "assistant", "u1", "u1", 5, "重新回答"),),
}
_RECEIPTS = {
    "original": ("send", None, "old-send"),
    "edit": ("edit", "u0", "old-edit"),
    "reload": ("reload", "a0", "old-reload"),
    "reload-edit": ("reload", "a1", "reload-1"),
}
_OUTCOMES = {
    "completed": ("completed", None, None),
    "failed": ("failed", "原503失败", "model_unavailable"),
    "sending": ("sending", "原部分输出", None),
    "unknown": ("sending", "原部分输出", None),
    "cancelled": ("completed", "原部分输出", None),
}


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def seed_legacy_branch_history(database, *, chats, owner_id, session_id, case,
                               scope=None, outcome="completed", attachment_id=None,
                               ids=None, contents=None, key=None, explicit_scope=False,
                               position_offset=0, saved_result=None, saved_deltas=()):
    """Insert one declared sample; callers explicitly select each historical stage."""
    sample = _SAMPLES[case]
    names = {name: f"{session_id}-{name}" for name in ("u0", "a0", "u1", "a1", "a2", "a3")}
    names.update(ids or {})
    text = {name: content for rows in _SAMPLES.values() for name, _, _, _, _, content in rows}
    text.update(contents or {})
    operation, source_name, default_key = _RECEIPTS[case]
    key = key or default_key
    source = names[source_name] if source_name else None
    head = names[sample[-1][0]]
    at = chats.get(owner_id, session_id)["created_at"]
    if operation == "send":
        hashed = {"content": text["u0"], "scope": scope}
        payload = {"content": text["u0"], "idempotency_key": key}
        if scope is not None:
            payload["scope"] = scope["selection"]
        if attachment_id:
            hashed["attachment_ids"] = [attachment_id]
            payload["attachment_ids"] = [attachment_id]
    else:
        hashed = {"message_id": source}
        payload = {"idempotency_key": key}
        if operation == "edit":
            hashed.update(content=text["u1"], scope=scope if explicit_scope else None)
            payload["content"] = text["u1"]
            if explicit_scope:
                payload["scope"] = scope["selection"]
    request_hash = hashlib.sha256(_json(hashed).encode()).hexdigest()
    state, partial, error = _OUTCOMES[outcome]
    with database.connect() as conn:
        for name, role, parent, reply, position, _ in sample:
            status = "completed" if role == "user" else state
            content = text[name] if role == "user" or partial is None else partial
            result = None
            if role == "assistant" and outcome == "completed":
                result = {"mode": "environment" if scope else "knowledge", "answer": content, "scope": scope,
                          "tool_activity": [], "evidence_references": [], "uncertainty": None, "next_step": None,
                          "skill_versions": [], "completion": {"status": "completed", "stopping_reason": "knowledge_answered"}}
            elif role == "assistant" and outcome in {"unknown", "cancelled"}:
                result = {"completion": {"status": outcome, "stopping_reason":
                          "lost_ack" if outcome == "unknown" else "user_cancelled"}}
            if role == "assistant" and saved_result is not None:
                result = saved_result
            conn.execute(
                """INSERT INTO chat_messages
                   (id,session_id,role,status,position,content,parent_id,reply_to_id,idempotency_key,
                    request_hash,error_code,scope_json,result_json,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (names[name], session_id, role, status, position + position_offset, content,
                 names[parent] if parent else None, names[reply] if reply else None,
                 key if case == "original" and role == "user" else None,
                 request_hash if role == "user" else None, error if role == "assistant" else None,
                 _json(scope) if scope is not None else None, _json(result) if result is not None else None, at, at),
            )
            conn.execute("INSERT INTO chat_events(session_id,type,idempotency_key,payload_json,created_at) VALUES (?,?,?,?,?)",
                         (session_id, "message.created", f"fixture:{names[name]}:created", _json({"message_id": names[name]}), at))
        if attachment_id:
            # Fixed historical binding, after the upload/scanning fixture has accepted the bytes.
            conn.execute("UPDATE chat_attachments SET message_id=?,model_use_status='included' WHERE id=?",
                         (names["u0"], attachment_id))
        conn.execute("UPDATE chat_sessions SET current_head_id=?,last_scope_json=?,updated_at=? WHERE id=?",
                     (head, _json(scope) if scope is not None else None, at, session_id))
        if case != "original":
            conn.execute("INSERT INTO chat_branch_operations "
                         "(owner_id,session_id,operation,idempotency_key,request_hash,source_message_id,created_message_id,created_at) "
                         "VALUES (?,?,?,?,?,?,?,?)", (owner_id, session_id, operation, key, request_hash, source, head, at))
            conn.execute("INSERT INTO chat_events(session_id,type,idempotency_key,payload_json,created_at) VALUES (?,?,?,?,?)",
                         (session_id, "branch.created", f"fixture:{key}:branch",
                          _json({"operation": operation, "source_message_id": source,
                                 "message_ids": [names[row[0]] for row in sample], "head_id": head}), at))
        for index, delta in enumerate(saved_deltas):
            conn.execute("INSERT INTO chat_events(session_id,type,idempotency_key,payload_json,created_at) VALUES (?,?,?,?,?)",
                         (session_id, "message.delta", f"fixture:{key}:delta:{index}",
                          _json({"message_id": head, "delta": delta}), at))
        if outcome not in {"sending", "unknown"}:
            conn.execute("INSERT INTO chat_events(session_id,type,idempotency_key,payload_json,created_at) VALUES (?,?,?,?,?)",
                         (session_id, "message.cancelled" if outcome == "cancelled" else f"message.{state}",
                          f"fixture:{key}:terminal", _json({"message_id": head}), at))
    current = legacy_payload(database, chats=chats, owner_id=owner_id, session_id=session_id)
    if case != "original" and outcome not in {"sending", "unknown"}:
        with database.connect() as conn:
            conn.execute("UPDATE chat_branch_operations SET response_json=? WHERE owner_id=? AND idempotency_key=?",
                         (_json(current), owner_id, key))
    return SimpleNamespace(current=current, ids=names, operation=operation, source=source,
                           payload=payload, head=head, request_hash=request_hash)


def seed_legacy_session(database, *, chats, owner_id, idempotency_key, session_id=None):
    """Load an admitted legacy metadata row without using current create admission."""
    session_id = (
        session_id
        or "legacy-"
        + hashlib.sha256((owner_id + idempotency_key).encode()).hexdigest()[:16]
    )
    now = chats._clock()
    with database.connect() as conn:
        conn.execute(
            """INSERT INTO chat_sessions
            (id,owner_id,title,create_key,create_hash,created_at,updated_at,expires_at,engine)
            VALUES (?,?,'旧对话',?,?,?,?,?,'diagnosis')""",
            (
                session_id,
                owner_id,
                idempotency_key,
                hashlib.sha256(b"{}").hexdigest(),
                now,
                now,
                now + 2592000,
            ),
        )
    return chats.get(owner_id, session_id)


def legacy_payload(database, *, chats, owner_id, session_id):
    """Read raw fixture state, never restore a production legacy projection."""
    with database.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM chat_messages WHERE session_id=? ORDER BY position",
            (session_id,),
        ).fetchall()
        head = conn.execute(
            "SELECT current_head_id FROM chat_sessions WHERE id=?", (session_id,)
        ).fetchone()[0]
    messages = []
    for row in rows:
        result = json.loads(row["result_json"]) if row["result_json"] else {}
        messages.append(
            {
                **dict(row),
                **result,
                "scope": json.loads(row["scope_json"]) if row["scope_json"] else None,
            }
        )
    return {
        **chats.get(owner_id, session_id),
        "messages": messages,
        "current_branch_head_id": head,
    }


def seed_committed_handoff(
    database,
    *,
    actor_id,
    session_id,
    message_ids,
    idempotency_key,
    team_ids=None,
    target_incident_id=None,
    problem_summary=None,
    frozen_scope=None,
):
    """Declare a saved legacy transfer as fixture data, with no legacy writer/replay.

    Rows describe one already-committed test topology. No admission, target
    creation owner, routing, replay or retired transfer implementation is called.
    """
    from apps.aiops_k8s_gateway.investigation_events import append_event
    from apps.aiops_k8s_gateway.resource_catalog import ResourceCatalog
    from apps.aiops_k8s_gateway.resource_targets import ResourceTargets

    hid = (
        "saved-handoff-"
        + hashlib.sha256((actor_id + idempotency_key).encode()).hexdigest()[:12]
    )
    with database.connect() as conn:
        now = conn.execute(
            "SELECT created_at FROM chat_sessions WHERE id=?", (session_id,)
        ).fetchone()[0]
        if target_incident_id is None:
            resource = frozen_scope["resources"][0]
            target = ResourceCatalog.read_target_in(
                conn, resource["deployment_target_id"]
            )
            target_incident_id, investigation_id = (
                "incident-" + hid,
                "investigation-" + hid,
            )
            conn.execute(
                """INSERT INTO incidents
                (id,title,severity,status,created_at,updated_at,cluster_id,namespace,alertname,binding_status,
                 deployment_target_id,resource_binding_id,binding_revision,service_id,team_id,workload_kind,workload_name,revision,origin)
                VALUES (?,?,'medium','active',?,? ,?,?,'UserReport','bound',?,?,?,?,?,?,?,1,'user')""",
                (
                    target_incident_id,
                    problem_summary,
                    now,
                    now,
                    target["cluster_id"],
                    target["namespace"],
                    target["deployment_target_id"],
                    target["binding_id"],
                    target["binding_revision"],
                    target["service_id"],
                    target["team_id"],
                    target["workload_kind"],
                    target["workload_name"],
                ),
            )
            conn.execute(
                "INSERT INTO investigations(id,incident_id,sequence,status,created_at,updated_at) VALUES (?,?,1,'queued',?,?)",
                (investigation_id, target_incident_id, now, now),
            )
            append_event(
                conn,
                investigation_id=investigation_id,
                event_type="investigation.lifecycle",
                idempotency_key="lifecycle:queued",
                actor_id=None,
                created_at=now,
                payload={"from": None, "to": "queued", "reason": "user_handoff"},
            )
            conn.execute(
                """INSERT INTO dsh_investigations
                (investigation_id,request_id,native_id,ingress_verified,target_snapshot_json,binding_fingerprint,
                 created_at,start_policy,resource_snapshot_json) VALUES (?,NULL,?,0,?,?,?,'explicit',?)""",
                (
                    investigation_id,
                    "native-" + hid,
                    _json(target),
                    hashlib.sha256(_json(target).encode()).hexdigest(),
                    now,
                    _json(
                        ResourceTargets.read_in(conn, resource["deployment_target_id"])
                    ),
                ),
            )
            target_type = "user_created_incident"
        else:
            investigation_id = conn.execute(
                "SELECT id FROM investigations WHERE incident_id=? ORDER BY sequence DESC LIMIT 1",
                (target_incident_id,),
            ).fetchone()[0]
            target_type = "existing_incident"
        conn.execute(
            """INSERT INTO chat_handoffs
            (id,actor_id,chat_session_id,idempotency_key,request_hash,target_type,incident_id,investigation_id,selected_message_ids_json,created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                hid,
                actor_id,
                session_id,
                idempotency_key,
                "f" * 64,
                target_type,
                target_incident_id,
                investigation_id,
                _json(message_ids),
                now,
            ),
        )
        append_event(
            conn,
            investigation_id=investigation_id,
            event_type="handoff.created",
            idempotency_key=hid,
            actor_id=actor_id,
            created_at=now,
            payload={
                "handoff_id": hid,
                "chat_session_id": session_id,
                "selected_message_ids": message_ids,
                "material_classification": "human_input",
            },
        )
        for mid in message_ids:
            m = conn.execute(
                "SELECT * FROM chat_messages WHERE id=?", (mid,)
            ).fetchone()
            pins = []
            for a in conn.execute(
                "SELECT * FROM chat_attachments WHERE message_id=?", (mid,)
            ).fetchall():
                conn.execute(
                    """INSERT INTO chat_handoff_attachments
                    (handoff_id,investigation_id,source_attachment_id,source_message_id,sha256,filename,content_type,size,extracted_sha256,created_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (
                        hid,
                        investigation_id,
                        a["id"],
                        mid,
                        a["sha256"],
                        a["filename"],
                        a["content_type"],
                        a["size"],
                        a["extracted_sha256"],
                        now,
                    ),
                )
                pins.append(
                    {
                        "source_attachment_id": a["id"],
                        "retained_reference_id": f"handoff:{hid}:attachment:{a['id']}",
                        "filename": a["filename"],
                        "content_type": a["content_type"],
                        "size": a["size"],
                        "sha256": a["sha256"],
                        "extracted_sha256": a["extracted_sha256"],
                    }
                )
            append_event(
                conn,
                investigation_id=investigation_id,
                event_type="human_input.assertion",
                idempotency_key=hid + mid,
                actor_id=actor_id,
                created_at=now,
                payload={
                    "handoff_id": hid,
                    "source": "chat_handoff",
                    "chat_session_id": session_id,
                    "chat_message_id": mid,
                    "chat_role": m["role"],
                    "content": m["content"],
                    "content_sha256": hashlib.sha256(m["content"].encode()).hexdigest(),
                    "attachments": pins,
                },
            )
    return {
        "id": hid,
        "chat_session_id": session_id,
        "target_type": target_type,
        "incident_id": target_incident_id,
        "investigation_id": investigation_id,
        "selected_message_ids": message_ids,
        "created_at": now,
        "idempotent": False,
    }


def seed_legacy_attachment(database, *, owner_id, session_id, content):
    """Fixed predecessor ready blob, not an upload through the retired engine."""
    digest = hashlib.sha256(content).hexdigest()
    aid = "saved-file-" + hashlib.sha256(session_id.encode()).hexdigest()[:12]
    blob = database.db_path.parent / "chat-attachments" / "blobs" / digest
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(content)
    with database.connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO chat_attachment_blobs VALUES (?,?)",
            (digest, len(content)),
        )
        conn.execute(
            """INSERT INTO chat_attachments
            (id,owner_id,session_id,filename,content_type,declared_size,size,sha256,status,reserve_key,reserve_hash,
             extracted_text,extracted_sha256,created_at,updated_at,parse_state,model_use_status)
            VALUES (?,?,?,'synthetic.log','text/plain',?,?,?,'ready',?,?,?, ?,1000,1000,'ready','not_used')""",
            (
                aid,
                owner_id,
                session_id,
                len(content),
                len(content),
                digest,
                aid,
                "a" * 64,
                content.decode(),
                digest,
            ),
        )
    return {"id": aid, "sha256": digest, "size": len(content)}


def read_committed_handoff(database, *, actor_id, idempotency_key, **_unused):
    """Inspect a fixture's retained archival row; this is not a public replay API."""
    with database.connect() as conn:
        row = conn.execute(
            "SELECT * FROM chat_handoffs WHERE actor_id=? AND idempotency_key=?",
            (actor_id, idempotency_key),
        ).fetchone()
        return {
            key: row[key]
            for key in (
                "id",
                "chat_session_id",
                "target_type",
                "incident_id",
                "investigation_id",
                "created_at",
            )
        } | {
            "selected_message_ids": json.loads(row["selected_message_ids_json"]),
            "idempotent": True,
        }
