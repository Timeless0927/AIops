BEGIN TRANSACTION;
CREATE TABLE admin_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor_id TEXT,
            target_type TEXT NOT NULL,
            target_id TEXT,
            action TEXT NOT NULL,
            reason TEXT NOT NULL,
            before_json TEXT,
            after_json TEXT,
            result TEXT NOT NULL,
            request_id TEXT NOT NULL,
            created_at REAL NOT NULL
        );
INSERT INTO "admin_audit" VALUES(1,'setup','users','usr-1','users_create','local test',NULL,'{"active": true, "display_name": "alice", "email": null, "id": "usr-1", "updated_at": 1792972800.0, "username": "alice"}','success','fixture-setup',1792972800.0);
INSERT INTO "admin_audit" VALUES(2,'setup','users','usr-2','users_create','local test',NULL,'{"active": true, "display_name": "bob", "email": null, "id": "usr-2", "updated_at": 1792972800.0, "username": "bob"}','success','fixture-setup',1792972800.0);
INSERT INTO "admin_audit" VALUES(3,'setup','users','usr-3','users_create','local test',NULL,'{"active": true, "display_name": "admin", "email": null, "id": "usr-3", "updated_at": 1792972800.0, "username": "admin"}','success','fixture-setup',1792972800.0);
INSERT INTO "admin_audit" VALUES(4,'setup','teams','team-4','teams_create','local test',NULL,'{"active": true, "created_at": 1792972800.0, "description": "", "id": "team-4", "name": "Payments", "updated_at": 1792972800.0}','success','fixture-setup',1792972800.0);
INSERT INTO "admin_audit" VALUES(5,'setup','team-memberships','tm-5','team-memberships_create','local test',NULL,'{"active": true, "created_at": 1792972800.0, "id": "tm-5", "team_id": "team-4", "updated_at": 1792972800.0, "user_id": "usr-1"}','success','fixture-setup',1792972800.0);
INSERT INTO "admin_audit" VALUES(6,'setup','role-bindings','rb-6','role-bindings_create','local test',NULL,'{"active": true, "created_at": 1792972800.0, "id": "rb-6", "role": "sre", "scope_id": "team-4", "scope_type": "team", "updated_at": 1792972800.0, "user_id": "usr-1"}','success','fixture-setup',1792972800.0);
INSERT INTO "admin_audit" VALUES(7,'setup','role-bindings','rb-7','role-bindings_create','local test',NULL,'{"active": true, "created_at": 1792972800.0, "id": "rb-7", "role": "platform_administrator", "scope_id": null, "scope_type": "platform", "updated_at": 1792972800.0, "user_id": "usr-3"}','success','fixture-setup',1792972800.0);
INSERT INTO "admin_audit" VALUES(8,'setup','connector-enrollments','enr-00000000000000000000000000000002','connector-enrollments_create','test',NULL,'{"active": true, "cluster_id": "cluster-test", "connector_id": "connector-test", "id": "enr-00000000000000000000000000000002", "read_verification": "unverified", "registered": false, "rotation_expires_at": null, "state": "pending_registration"}','success','fixture-enroll',1792972800.0);
INSERT INTO "admin_audit" VALUES(9,NULL,'connectors','connector-test','connector_register','authenticated Connector registration',NULL,'{"cluster_id": "cluster-test", "connector_id": "connector-test", "display_name": "cluster-test", "environment": "prod", "failure_summary": "", "governance_notes": "", "last_heartbeat": 1792972800.0, "mutation_enabled": false, "runtime_status": "offline", "updated_at": 1792972800.0}','success','fixture-register',1792972800.0);
INSERT INTO "admin_audit" VALUES(10,NULL,'connectors','connector-test','connector_heartbeat','Connector runtime state transition','{"cluster_id": "cluster-test", "connector_id": "connector-test", "display_name": "cluster-test", "environment": "prod", "failure_summary": "", "governance_notes": "", "last_heartbeat": 1792972800.0, "mutation_enabled": false, "runtime_status": "offline", "updated_at": 1792972800.0}','{"cluster_id": "cluster-test", "connector_id": "connector-test", "display_name": "cluster-test", "environment": "prod", "failure_summary": "", "governance_notes": "", "last_heartbeat": 1792972800.0, "mutation_enabled": false, "runtime_status": "online", "updated_at": 1792972800.0}','success','fixture-heartbeat',1792972800.0);
INSERT INTO "admin_audit" VALUES(11,'setup','services','service-00000000000000000000000000000006','services_create','test',NULL,'{"active": true, "created_at": 1792972800.0, "description": "", "id": "service-00000000000000000000000000000006", "name": "Checkout", "team_id": "team-4", "updated_at": 1792972800.0}','success','fixture-service',1792972800.0);
INSERT INTO "admin_audit" VALUES(12,'setup','resource-bindings','binding-00000000000000000000000000000008','resource-bindings_create','test',NULL,'{"confirmed_at": 1792972800.0, "confirmed_by": "setup", "deployment_target_id": "target-00000000000000000000000000000007", "id": "binding-00000000000000000000000000000008", "revision": 1, "service_id": "service-00000000000000000000000000000006", "team_id": "team-4", "updated_at": 1792972800.0}','success','fixture-binding',1792972800.0);
INSERT INTO "admin_audit" VALUES(13,'setup','resource-bindings','binding-0000000000000000000000000000000c','resource-bindings_create','fixed fixture',NULL,'{"confirmed_at": 1792972800.0, "confirmed_by": "setup", "deployment_target_id": "target-0000000000000000000000000000000b", "id": "binding-0000000000000000000000000000000c", "revision": 1, "service_id": "service-00000000000000000000000000000006", "team_id": "team-4", "updated_at": 1792972800.0}','success','stale-binding',1792972800.0);
INSERT INTO "admin_audit" VALUES(14,'usr-1','resource_read','target-00000000000000000000000000000007','resource_read_authorize','k8s.deployment_status.v1',NULL,'{"authorizing_binding_ids": ["rb-6"], "binding_fingerprint": "a2b2eb80105cfdf28f258bc82ec7f5179be39800576c5455b9fd8a545a199108", "command_ref": null, "query_type": "k8s.deployment_status.v1"}','authorized','fixture-live',1792972800.0);
INSERT INTO "admin_audit" VALUES(15,'usr-1','dsh_input','0000000000000000000000000000000e','dsh_input','explicit_user_input',NULL,'{"binding_fingerprint": "a2b2eb80105cfdf28f258bc82ec7f5179be39800576c5455b9fd8a545a199108", "command_ref": null, "deployment_target_id": "target-00000000000000000000000000000007", "error_code": null, "query_type": "k8s.deployment_status.v1"}','reserved','fixture-live',1792972800.0);
INSERT INTO "admin_audit" VALUES(16,'usr-1','connector_commands','command-00000000000000000000000000000010','connector_command_queue','k8s.deployment_status.v1',NULL,'{"action": "get_resource", "cluster_id": "cluster-test", "namespace": "shop"}','success','0000000000000000000000000000000e',1792972800.0);
INSERT INTO "admin_audit" VALUES(17,'usr-1','resource_read','target-00000000000000000000000000000007','resource_read_queue','k8s.deployment_status.v1',NULL,'{"authorizing_binding_ids": ["rb-6"], "binding_fingerprint": "a2b2eb80105cfdf28f258bc82ec7f5179be39800576c5455b9fd8a545a199108", "command_ref": "command-00000000000000000000000000000010", "query_type": "k8s.deployment_status.v1"}','queued','0000000000000000000000000000000e',1792972800.0);
INSERT INTO "admin_audit" VALUES(18,'usr-1','resource_read','target-00000000000000000000000000000007','resource_read_deliver','k8s.deployment_status.v1',NULL,'{"authorizing_binding_ids": ["rb-6"], "binding_fingerprint": "a2b2eb80105cfdf28f258bc82ec7f5179be39800576c5455b9fd8a545a199108", "command_ref": "command-00000000000000000000000000000010", "query_type": "k8s.deployment_status.v1"}','succeeded','0000000000000000000000000000000e',1792972800.0);
INSERT INTO "admin_audit" VALUES(19,'usr-1','dsh_input','0000000000000000000000000000000e','dsh_input','explicit_user_input',NULL,'{"binding_fingerprint": "a2b2eb80105cfdf28f258bc82ec7f5179be39800576c5455b9fd8a545a199108", "command_ref": null, "deployment_target_id": "target-00000000000000000000000000000007", "error_code": null, "query_type": "k8s.deployment_status.v1"}','dispatch_authorized','fixture-live',1792972800.0);
INSERT INTO "admin_audit" VALUES(20,'usr-1','dsh_input','0000000000000000000000000000000e','dsh_input','explicit_user_input',NULL,'{"binding_fingerprint": "a2b2eb80105cfdf28f258bc82ec7f5179be39800576c5455b9fd8a545a199108", "command_ref": "command-00000000000000000000000000000010", "deployment_target_id": "target-00000000000000000000000000000007", "error_code": null, "query_type": "k8s.deployment_status.v1"}','submitted','fixture-live',1792972800.0);
INSERT INTO "admin_audit" VALUES(21,'usr-1','resource_read','target-0000000000000000000000000000000b','resource_read_authorize','k8s.deployment_status.v1',NULL,'{"authorizing_binding_ids": ["rb-6"], "binding_fingerprint": "0e9b2e139897967e36005a1173044f7373ec1ca61b3e53971fe72551cce54564", "command_ref": null, "query_type": "k8s.deployment_status.v1"}','authorized','fixture-stale-rebind',1792972800.0);
INSERT INTO "admin_audit" VALUES(22,'usr-1','dsh_input','00000000000000000000000000000019','dsh_input','explicit_user_input',NULL,'{"binding_fingerprint": "0e9b2e139897967e36005a1173044f7373ec1ca61b3e53971fe72551cce54564", "command_ref": null, "deployment_target_id": "target-0000000000000000000000000000000b", "error_code": null, "query_type": "k8s.deployment_status.v1"}','reserved','fixture-stale-rebind',1792972800.0);
INSERT INTO "admin_audit" VALUES(23,'usr-1','connector_commands','command-0000000000000000000000000000001b','connector_command_queue','k8s.deployment_status.v1',NULL,'{"action": "get_resource", "cluster_id": "cluster-test", "namespace": "shop"}','success','00000000000000000000000000000019',1792972800.0);
INSERT INTO "admin_audit" VALUES(24,'usr-1','resource_read','target-0000000000000000000000000000000b','resource_read_queue','k8s.deployment_status.v1',NULL,'{"authorizing_binding_ids": ["rb-6"], "binding_fingerprint": "0e9b2e139897967e36005a1173044f7373ec1ca61b3e53971fe72551cce54564", "command_ref": "command-0000000000000000000000000000001b", "query_type": "k8s.deployment_status.v1"}','queued','00000000000000000000000000000019',1792972800.0);
INSERT INTO "admin_audit" VALUES(25,'usr-1','resource_read','target-0000000000000000000000000000000b','resource_read_deliver','k8s.deployment_status.v1',NULL,'{"authorizing_binding_ids": ["rb-6"], "binding_fingerprint": "0e9b2e139897967e36005a1173044f7373ec1ca61b3e53971fe72551cce54564", "command_ref": "command-0000000000000000000000000000001b", "query_type": "k8s.deployment_status.v1"}','succeeded','00000000000000000000000000000019',1792972800.0);
INSERT INTO "admin_audit" VALUES(26,'usr-1','dsh_input','00000000000000000000000000000019','dsh_input','explicit_user_input',NULL,'{"binding_fingerprint": "0e9b2e139897967e36005a1173044f7373ec1ca61b3e53971fe72551cce54564", "command_ref": null, "deployment_target_id": "target-0000000000000000000000000000000b", "error_code": null, "query_type": "k8s.deployment_status.v1"}','dispatch_authorized','fixture-stale-rebind',1792972800.0);
INSERT INTO "admin_audit" VALUES(27,'usr-1','dsh_input','00000000000000000000000000000019','dsh_input','explicit_user_input',NULL,'{"binding_fingerprint": "0e9b2e139897967e36005a1173044f7373ec1ca61b3e53971fe72551cce54564", "command_ref": "command-0000000000000000000000000000001b", "deployment_target_id": "target-0000000000000000000000000000000b", "error_code": null, "query_type": "k8s.deployment_status.v1"}','submitted','fixture-stale-rebind',1792972800.0);
INSERT INTO "admin_audit" VALUES(28,'setup','teams','team-9','teams_create','same User owns both Teams',NULL,'{"active": true, "created_at": 1792972800.0, "description": "", "id": "team-9", "name": "替代责任团队", "updated_at": 1792972800.0}','success','rebind',1792972800.0);
INSERT INTO "admin_audit" VALUES(29,'setup','team-memberships','tm-10','team-memberships_create','same User owns both Teams',NULL,'{"active": true, "created_at": 1792972800.0, "id": "tm-10", "team_id": "team-9", "updated_at": 1792972800.0, "user_id": "usr-1"}','success','rebind',1792972800.0);
INSERT INTO "admin_audit" VALUES(30,'setup','role-bindings','rb-11','role-bindings_create','same User owns both Teams',NULL,'{"active": true, "created_at": 1792972800.0, "id": "rb-11", "role": "sre", "scope_id": "team-9", "scope_type": "team", "updated_at": 1792972800.0, "user_id": "usr-1"}','success','rebind',1792972800.0);
INSERT INTO "admin_audit" VALUES(31,'setup','services','service-00000000000000000000000000000023','services_create','fixed fixture',NULL,'{"active": true, "created_at": 1792972800.0, "description": "", "id": "service-00000000000000000000000000000023", "name": "Checkout replacement", "team_id": "team-9", "updated_at": 1792972800.0}','success','rebind-service',1792972800.0);
INSERT INTO "admin_audit" VALUES(32,'setup','resource-bindings','binding-0000000000000000000000000000000c','resource-bindings_update','stale-rebind fixture','{"confirmed_at": 1792972800.0, "confirmed_by": "setup", "deployment_target_id": "target-0000000000000000000000000000000b", "id": "binding-0000000000000000000000000000000c", "revision": 1, "service_id": "service-00000000000000000000000000000006", "team_id": "team-4", "updated_at": 1792972800.0}','{"confirmed_at": 1792972800.0, "confirmed_by": "setup", "deployment_target_id": "target-0000000000000000000000000000000b", "id": "binding-0000000000000000000000000000000c", "revision": 2, "service_id": "service-00000000000000000000000000000023", "team_id": "team-9", "updated_at": 1792972800.0}','success','rebind',1792972800.0);
INSERT INTO "admin_audit" VALUES(33,'usr-1','resource_read','target-00000000000000000000000000000007','resource_read_authorize','k8s.deployment_status.v1',NULL,'{"authorizing_binding_ids": ["rb-6"], "binding_fingerprint": "a2b2eb80105cfdf28f258bc82ec7f5179be39800576c5455b9fd8a545a199108", "command_ref": null, "query_type": "k8s.deployment_status.v1"}','authorized','before-live',1792972800.0);
INSERT INTO "admin_audit" VALUES(34,'usr-1','resource_read','target-0000000000000000000000000000000b','resource_read_authorize','k8s.deployment_status.v1',NULL,'{"authorizing_binding_ids": ["rb-11"], "binding_fingerprint": "b7e2db5da487254c55bbe26923082819a5dfdb86bc2df4bfe4bac4fe1e24025d", "command_ref": null, "query_type": "k8s.deployment_status.v1"}','authorized','before-stale-rebind',1792972800.0);
CREATE TABLE alert_signals (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    cluster_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL CHECK (length(fingerprint) > 0),
    alertname TEXT NOT NULL CHECK (length(alertname) > 0),
    status TEXT NOT NULL CHECK (status IN ('firing', 'recovered')),
    severity TEXT NOT NULL CHECK (severity IN ('critical', 'high', 'medium', 'low')),
    summary TEXT NOT NULL DEFAULT '',
    workload_kind TEXT,
    workload_name TEXT,
    started_at TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL, firing_webhook_request_id TEXT, recovered_webhook_request_id TEXT,
    FOREIGN KEY (incident_id) REFERENCES incidents(id),
    FOREIGN KEY (cluster_id) REFERENCES clusters(cluster_id)
);
INSERT INTO "alert_signals" VALUES('signal-00000000000000000000000000000017','incident-00000000000000000000000000000013','cluster-test','live','DeploymentUnavailable','firing','medium','','Deployment','checkout',NULL,1792972800.0,1792972800.0,NULL,NULL);
INSERT INTO "alert_signals" VALUES('signal-00000000000000000000000000000022','incident-0000000000000000000000000000001e','cluster-test','stale-rebind','DeploymentUnavailable','firing','medium','','Deployment','checkout-stale',NULL,1792972800.0,1792972800.0,NULL,NULL);
CREATE TABLE change_plan_phases (
    id TEXT PRIMARY KEY,
    change_request_id TEXT NOT NULL REFERENCES change_requests(id) ON DELETE CASCADE,
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    status TEXT NOT NULL CHECK (status IN ('planning', 'needs_input', 'validating', 'awaiting_approval')),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL, approval_status TEXT
    CHECK (approval_status IS NULL OR approval_status IN ('approved', 'expired')), execution_status TEXT
    CHECK (execution_status IS NULL OR execution_status IN (
        'executing', 'succeeded', 'failed', 'unknown_outcome'
    )), orchestration_status TEXT
    CHECK (orchestration_status IS NULL OR orchestration_status IN (
        'cancel_requested', 'cancelled', 'rolling_back', 'rolled_back', 'rollback_failed'
    )), availability_status TEXT
CHECK (availability_status IS NULL OR availability_status = 'secure_input_unavailable'), reconciliation_status TEXT
    CHECK (reconciliation_status IS NULL OR reconciliation_status IN (
        'unknown_outcome', 'effect_observed'
    )),
    UNIQUE(change_request_id, sequence)
);
CREATE TABLE change_plan_revisions (
    id TEXT PRIMARY KEY,
    change_request_id TEXT NOT NULL REFERENCES change_requests(id) ON DELETE CASCADE,
    phase_id TEXT NOT NULL REFERENCES change_plan_phases(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL CHECK (revision > 0),
    status TEXT NOT NULL CHECK (status IN ('needs_input', 'validating', 'superseded')),
    question TEXT,
    plan_json TEXT,
    created_at REAL NOT NULL,
    superseded_at REAL,
    UNIQUE(change_request_id, revision)
);
CREATE TABLE change_planning_retries (
    id TEXT PRIMARY KEY,
    change_request_id TEXT NOT NULL REFERENCES change_requests(id) ON DELETE CASCADE,
    actor_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(change_request_id, idempotency_key)
);
CREATE TABLE change_request_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    change_request_id TEXT NOT NULL REFERENCES change_requests(id) ON DELETE CASCADE,
    type TEXT NOT NULL,
    actor_id TEXT,
    payload_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE change_request_inputs (
    id TEXT PRIMARY KEY,
    change_request_id TEXT NOT NULL REFERENCES change_requests(id) ON DELETE CASCADE,
    actor_id TEXT NOT NULL,
    question TEXT NOT NULL,
    content TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    created_at REAL NOT NULL, question_revision_id TEXT,
    UNIQUE(change_request_id, idempotency_key)
);
CREATE TABLE change_requests (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL REFERENCES incidents(id),
    actor_id TEXT NOT NULL,
    desired_outcome TEXT NOT NULL,
    context TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL, planning_engine TEXT NOT NULL DEFAULT 'legacy_v1'
    CHECK (planning_engine IN ('legacy_v1','dsh_change_plan_v1')),
    UNIQUE(actor_id, idempotency_key)
);
CREATE TABLE chat_attachment_blobs (
    sha256 TEXT PRIMARY KEY CHECK (length(sha256) = 64),
    size INTEGER NOT NULL CHECK (size > 0)
);
CREATE TABLE chat_attachment_gc (
    sha256 TEXT PRIMARY KEY REFERENCES chat_attachment_blobs(sha256) ON DELETE CASCADE,
    queued_at REAL NOT NULL
);
CREATE TABLE chat_attachment_operations (
    owner_id TEXT NOT NULL,
    attachment_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL CHECK (length(request_hash) = 64),
    response_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY(owner_id, idempotency_key)
);
CREATE TABLE "chat_attachments" (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    content_type TEXT NOT NULL,
    declared_size INTEGER NOT NULL CHECK (declared_size > 0 AND declared_size <= 20971520),
    size INTEGER CHECK (size IS NULL OR (size > 0 AND size <= 20971520)),
    sha256 TEXT REFERENCES chat_attachment_blobs(sha256),
    status TEXT NOT NULL CHECK (status IN ('pending','uploading','scanning','ready','rejected','failed')),
    rejection_code TEXT,
    extracted_text TEXT,
    reserve_key TEXT NOT NULL,
    reserve_hash TEXT NOT NULL CHECK (length(reserve_hash)=64),
    message_id TEXT REFERENCES chat_messages(id) ON DELETE SET NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    parse_state TEXT NOT NULL DEFAULT 'pending',
    extracted_sha256 TEXT,
    model_use_status TEXT NOT NULL DEFAULT 'not_used',
    input_id TEXT REFERENCES dsh_chat_inputs(input_id) ON DELETE CASCADE,
    UNIQUE(owner_id,reserve_key)
);
CREATE TABLE chat_branch_operations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    operation TEXT NOT NULL CHECK (operation IN ('edit', 'reload', 'switch')),
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL CHECK (length(request_hash) = 64),
    source_message_id TEXT NOT NULL,
    created_message_id TEXT,
    response_json TEXT,
    created_at REAL NOT NULL,
    UNIQUE(owner_id, idempotency_key)
);
CREATE TABLE chat_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    type TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(session_id, idempotency_key)
);
INSERT INTO "chat_events" VALUES(1,'0000000000000000000000000000000d','session.created','session:0000000000000000000000000000000d','{"session_id":"0000000000000000000000000000000d"}',1792972800.0);
INSERT INTO "chat_events" VALUES(2,'00000000000000000000000000000018','session.created','session:00000000000000000000000000000018','{"session_id":"00000000000000000000000000000018"}',1792972800.0);
CREATE TABLE "chat_handoff_attachments" (
    handoff_id TEXT NOT NULL REFERENCES chat_handoffs(id) ON DELETE CASCADE,
    investigation_id TEXT NOT NULL REFERENCES investigations(id),
    source_attachment_id TEXT NOT NULL,
    source_message_id TEXT,
    sha256 TEXT NOT NULL REFERENCES chat_attachment_blobs(sha256),
    filename TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size INTEGER NOT NULL CHECK (size > 0),
    extracted_sha256 TEXT,
    created_at REAL NOT NULL,
    source_input_id TEXT,
    CHECK ((source_message_id IS NULL) != (source_input_id IS NULL)),
    PRIMARY KEY (handoff_id, source_attachment_id)
);
CREATE TABLE chat_handoffs (
    id TEXT PRIMARY KEY,
    actor_id TEXT NOT NULL,
    chat_session_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL CHECK (length(request_hash) = 64),
    target_type TEXT NOT NULL CHECK (target_type IN ('existing_incident', 'user_created_incident')),
    incident_id TEXT NOT NULL REFERENCES incidents(id),
    investigation_id TEXT NOT NULL REFERENCES investigations(id),
    selected_message_ids_json TEXT NOT NULL,
    created_at REAL NOT NULL, native_selection_json TEXT,
    UNIQUE(actor_id, idempotency_key)
);
CREATE TABLE chat_messages (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    status TEXT NOT NULL CHECK (status IN ('sending', 'completed', 'failed')),
    position INTEGER NOT NULL CHECK (position > 0),
    content TEXT NOT NULL,
    parent_id TEXT REFERENCES chat_messages(id),
    reply_to_id TEXT REFERENCES chat_messages(id),
    idempotency_key TEXT,
    request_hash TEXT,
    error_code TEXT,
    scope_json TEXT,
    result_json TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(session_id, idempotency_key),
    UNIQUE(session_id, position)
);
CREATE TABLE chat_session_mutations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    action TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL CHECK (length(request_hash) = 64),
    before_json TEXT,
    response_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(owner_id, idempotency_key)
);
CREATE TABLE chat_sessions (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    title TEXT NOT NULL,
    create_key TEXT NOT NULL,
    create_hash TEXT NOT NULL CHECK (length(create_hash) = 64),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL NOT NULL CHECK (expires_at > created_at), last_scope_json TEXT, title_manual INTEGER NOT NULL DEFAULT 0 CHECK (title_manual IN (0, 1)), pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1)), archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)), engine TEXT NOT NULL DEFAULT 'diagnosis'
    CHECK (engine IN ('diagnosis', 'dsh')), current_head_id TEXT REFERENCES chat_messages(id),
    UNIQUE(owner_id, create_key)
);
INSERT INTO "chat_sessions" VALUES('0000000000000000000000000000000d','usr-1','新对话','live','2b1c69ae8c36c71f71299838250817fa6b6d474e1bc8a44c065ae4750e421c0c',1792972800.0,1792972800.0,1795564800.0,NULL,0,0,0,'dsh',NULL);
INSERT INTO "chat_sessions" VALUES('00000000000000000000000000000018','usr-1','新对话','stale-rebind','2b1c69ae8c36c71f71299838250817fa6b6d474e1bc8a44c065ae4750e421c0c',1792972800.0,1792972800.0,1795564800.0,NULL,0,0,0,'dsh',NULL);
CREATE TABLE clusters (
    cluster_id TEXT PRIMARY KEY,
    connector_id TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    environment TEXT NOT NULL DEFAULT 'prod' CHECK (environment IN ('prod', 'staging', 'dev', 'test')),
    governance_notes TEXT NOT NULL DEFAULT '',
    mutation_enabled INTEGER NOT NULL DEFAULT 0 CHECK (mutation_enabled IN (0, 1)),
    runtime_status TEXT NOT NULL DEFAULT 'online' CHECK (runtime_status IN ('online', 'offline', 'degraded')),
    failure_summary TEXT NOT NULL DEFAULT '',
    last_heartbeat REAL NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    FOREIGN KEY (connector_id) REFERENCES connector_enrollments(connector_id)
);
INSERT INTO "clusters" VALUES('cluster-test','connector-test','cluster-test','prod','',0,'online','',1792972800.0,1792972800.0,1792972800.0);
CREATE TABLE command_leases (
    lease_id TEXT PRIMARY KEY,
    command_id TEXT NOT NULL,
    connector_id TEXT NOT NULL,
    granted_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    started_at REAL,
    FOREIGN KEY (command_id) REFERENCES connector_commands(id) ON DELETE CASCADE
);
INSERT INTO "command_leases" VALUES('lease-00000000000000000000000000000004','command-00000000000000000000000000000003','connector-test',1792972800.0,1792972830.0,1792972800.0);
INSERT INTO "command_leases" VALUES('lease-00000000000000000000000000000011','command-00000000000000000000000000000010','connector-test',1792972800.0,1792972830.0,1792972800.0);
INSERT INTO "command_leases" VALUES('lease-0000000000000000000000000000001c','command-0000000000000000000000000000001b','connector-test',1792972800.0,1792972830.0,1792972800.0);
CREATE TABLE connector_commands (
    id TEXT PRIMARY KEY,
    connector_id TEXT NOT NULL,
    cluster_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN (
        'get_resource', 'validate_kubernetes_change', 'execute_kubernetes_change',
        'reconcile_kubernetes_change'
    )),
    parameters_json TEXT NOT NULL CHECK (json_valid(parameters_json)),
    kubernetes_execution_grant_id TEXT UNIQUE,
    execution_grant_expires_at REAL,
    action_hash TEXT,
    status TEXT NOT NULL CHECK (status IN (
        'queued', 'leased', 'started', 'succeeded', 'failed', 'rejected', 'unknown_outcome'
    )),
    lease_id TEXT,
    lease_expires_at REAL,
    execution_expires_at REAL,
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count BETWEEN 0 AND 3),
    result_json TEXT CHECK (result_json IS NULL OR json_valid(result_json)),
    result_hash TEXT,
    result_received_at REAL,
    journal_recorded_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    CHECK (
        (action IN ('get_resource', 'validate_kubernetes_change', 'reconcile_kubernetes_change')
         AND kubernetes_execution_grant_id IS NULL
         AND execution_grant_expires_at IS NULL AND action_hash IS NULL)
        OR (action = 'execute_kubernetes_change'
            AND kubernetes_execution_grant_id IS NOT NULL
            AND execution_grant_expires_at IS NOT NULL AND length(action_hash) = 64)
    ),
    FOREIGN KEY (connector_id) REFERENCES connector_enrollments(connector_id),
    FOREIGN KEY (cluster_id) REFERENCES clusters(cluster_id),
    FOREIGN KEY (kubernetes_execution_grant_id) REFERENCES kubernetes_execution_grants(id)
);
INSERT INTO "connector_commands" VALUES('command-00000000000000000000000000000003','connector-test','cluster-test','default','get_resource','{"output":"json","resource_kind":"pods"}',NULL,NULL,NULL,'succeeded','lease-00000000000000000000000000000004',1792972830.0,NULL,1,'{"error_code":null,"error_message":null,"exit_code":0,"status":"succeeded","stderr":"","stdout":"{\"apiVersion\":\"v1\",\"kind\":\"PodList\",\"items\":[]}","truncated":false}','9855a51c8588f77b0ad606365d815ca9fd1dc58522059c9f9627feace212dd85',1792972800.0,NULL,1792972800.0,1792972800.0);
INSERT INTO "connector_commands" VALUES('command-00000000000000000000000000000010','connector-test','cluster-test','shop','get_resource','{"name":"checkout","output":"json","resource_kind":"deployments"}',NULL,NULL,NULL,'succeeded','lease-00000000000000000000000000000011',1792972830.0,NULL,1,'{"error_code":null,"error_message":null,"exit_code":0,"status":"succeeded","stderr":"","stdout":"{\"apiVersion\": \"apps/v1\", \"kind\": \"Deployment\", \"metadata\": {\"namespace\": \"shop\", \"name\": \"checkout\", \"uid\": \"uid-checkout\", \"resourceVersion\": \"41\", \"generation\": 3, \"annotations\": {\"secret\": \"annotation-secret\"}}, \"spec\": {\"template\": {\"spec\": {\"containers\": [{\"env\": [{\"name\": \"PASSWORD\", \"value\": \"env-secret\"}]}]}}}, \"status\": {\"observedGeneration\": 3, \"replicas\": 2, \"readyReplicas\": 1, \"updatedReplicas\": 2, \"availableReplicas\": 1, \"unavailableReplicas\": 1, \"conditions\": [{\"type\": \"Available\", \"status\": \"False\", \"reason\": \"MinimumReplicasUnavailable\", \"message\": \"Deployment has insufficient availability\", \"lastTransitionTime\": \"2026-10-26T00:00:00Z\"}]}}","truncated":false}','98c9a3f286deb33ed864b4ce76914280d0cc044227b081304dab81bdc40ebdfd',1792972800.0,NULL,1792972800.0,1792972800.0);
INSERT INTO "connector_commands" VALUES('command-0000000000000000000000000000001b','connector-test','cluster-test','shop','get_resource','{"name":"checkout-stale","output":"json","resource_kind":"deployments"}',NULL,NULL,NULL,'succeeded','lease-0000000000000000000000000000001c',1792972830.0,NULL,1,'{"error_code":null,"error_message":null,"exit_code":0,"status":"succeeded","stderr":"","stdout":"{\"apiVersion\": \"apps/v1\", \"kind\": \"Deployment\", \"metadata\": {\"namespace\": \"shop\", \"name\": \"checkout-stale\", \"uid\": \"uid-checkout\", \"resourceVersion\": \"41\", \"generation\": 3, \"annotations\": {\"secret\": \"annotation-secret\"}}, \"spec\": {\"template\": {\"spec\": {\"containers\": [{\"env\": [{\"name\": \"PASSWORD\", \"value\": \"env-secret\"}]}]}}}, \"status\": {\"observedGeneration\": 3, \"replicas\": 2, \"readyReplicas\": 1, \"updatedReplicas\": 2, \"availableReplicas\": 1, \"unavailableReplicas\": 1, \"conditions\": [{\"type\": \"Available\", \"status\": \"False\", \"reason\": \"MinimumReplicasUnavailable\", \"message\": \"Deployment has insufficient availability\", \"lastTransitionTime\": \"2026-10-26T00:00:00Z\"}]}}","truncated":false}','2fa664a3135f1a602238c17e077b27ad0a381a013e029d3475245974f613c409',1792972800.0,NULL,1792972800.0,1792972800.0);
CREATE TABLE connector_enrollments (
    id TEXT PRIMARY KEY,
    connector_id TEXT NOT NULL UNIQUE CHECK (length(connector_id) > 0),
    cluster_id TEXT NOT NULL UNIQUE CHECK (length(cluster_id) > 0),
    credential_hash TEXT NOT NULL UNIQUE CHECK (length(credential_hash) = 64),
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
, rotation_state TEXT NOT NULL DEFAULT 'current'
    CHECK (rotation_state IN ('current', 'pending')), candidate_credential_hash TEXT, candidate_expires_at REAL);
INSERT INTO "connector_enrollments" VALUES('enr-00000000000000000000000000000002','connector-test','cluster-test','60127246ec9be37c51845068c0ba45b778408c637461a1771f85773a4d61435b',1,1792972800.0,1792972800.0,'current',NULL,NULL);
CREATE TABLE connector_read_verifications (
    cluster_id TEXT PRIMARY KEY,
    command_id TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('verifying', 'verified', 'failed')),
    identity_json TEXT NOT NULL CHECK (json_valid(identity_json)),
    discovery_json TEXT CHECK (discovery_json IS NULL OR json_valid(discovery_json)),
    permission_summary_json TEXT CHECK (permission_summary_json IS NULL OR json_valid(permission_summary_json)),
    checked_at REAL,
    reason_code TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    FOREIGN KEY (cluster_id) REFERENCES clusters(cluster_id) ON DELETE CASCADE
);
INSERT INTO "connector_read_verifications" VALUES('cluster-test','command-00000000000000000000000000000003','verified','{"capabilities":[],"cluster_id":"cluster-test","connector_id":"connector-test","namespace_scope":["default"],"verification_namespace":"default"}','{"api_version":"v1","kind":"PodList"}','[{"allowed":true,"namespace":"default","resource":"pods","verb":"list"}]',1792972800.0,'',1792972800.0,1792972800.0);
CREATE TABLE deployment_targets (
    id TEXT PRIMARY KEY,
    candidate_id TEXT NOT NULL UNIQUE,
    cluster_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    workload_kind TEXT NOT NULL,
    workload_name TEXT NOT NULL,
    service_identity TEXT,
    created_at REAL NOT NULL,
    UNIQUE (cluster_id, namespace, workload_kind, workload_name),
    FOREIGN KEY (candidate_id) REFERENCES discovery_candidates(id),
    FOREIGN KEY (cluster_id) REFERENCES clusters(cluster_id)
);
INSERT INTO "deployment_targets" VALUES('target-00000000000000000000000000000007','candidate-00000000000000000000000000000005','cluster-test','shop','Deployment','checkout',NULL,1792972800.0);
INSERT INTO "deployment_targets" VALUES('target-0000000000000000000000000000000b','candidate-0000000000000000000000000000000a','cluster-test','shop','Deployment','checkout-stale',NULL,1792972800.0);
CREATE TABLE diagnosis_requests (
    id TEXT PRIMARY KEY,
    investigation_id TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('pending', 'accepted', 'rejected', 'expired', 'cancelled')),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    next_attempt_at REAL NOT NULL,
    deadline_at REAL NOT NULL,
    last_error TEXT,
    result_hash TEXT,
    result_json TEXT,
    outcome TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    accepted_at REAL, routing_version TEXT NOT NULL DEFAULT 'legacy_v1'
    CHECK (routing_version IN ('legacy_v1','dsh_alert_v1')),
    FOREIGN KEY (investigation_id) REFERENCES investigations(id)
);
INSERT INTO "diagnosis_requests" VALUES('diagnosis-request-00000000000000000000000000000015','investigation-00000000000000000000000000000014','pending',0,1792972800.0,1792973700.0,NULL,NULL,NULL,NULL,1792972800.0,1792972800.0,NULL,'dsh_alert_v1');
INSERT INTO "diagnosis_requests" VALUES('diagnosis-request-00000000000000000000000000000020','investigation-0000000000000000000000000000001f','pending',0,1792972800.0,1792973700.0,NULL,NULL,NULL,NULL,1792972800.0,1792972800.0,NULL,'dsh_alert_v1');
CREATE TABLE discovery_candidates (
    id TEXT PRIMARY KEY,
    cluster_id TEXT NOT NULL,
    namespace TEXT NOT NULL CHECK (length(namespace) > 0),
    workload_kind TEXT NOT NULL CHECK (length(workload_kind) > 0),
    workload_name TEXT NOT NULL CHECK (length(workload_name) > 0),
    service_name TEXT,
    service_hint TEXT,
    team_hint TEXT,
    first_seen_at REAL NOT NULL,
    last_seen_at REAL NOT NULL, deleted_at REAL,
    UNIQUE (cluster_id, namespace, workload_kind, workload_name),
    FOREIGN KEY (cluster_id) REFERENCES clusters(cluster_id)
);
INSERT INTO "discovery_candidates" VALUES('candidate-00000000000000000000000000000005','cluster-test','shop','Deployment','checkout',NULL,NULL,NULL,1792972800.0,1792972800.0,NULL);
INSERT INTO "discovery_candidates" VALUES('candidate-0000000000000000000000000000000a','cluster-test','shop','Deployment','checkout-stale',NULL,NULL,NULL,1792972800.0,1792972800.0,NULL);
CREATE TABLE dsh_change_planning_inputs (
    input_id TEXT PRIMARY KEY, change_request_id TEXT NOT NULL REFERENCES change_requests(id),
    phase_id TEXT NOT NULL REFERENCES change_plan_phases(id), base_revision_id TEXT,
    generation INTEGER NOT NULL, action TEXT NOT NULL CHECK(action IN ('submit','input','retry')),
    idempotency_key TEXT NOT NULL, request_hash TEXT NOT NULL, actor_id TEXT NOT NULL,
    session_hash TEXT NOT NULL, process_epoch TEXT NOT NULL, native_id TEXT NOT NULL UNIQUE,
    planning_json TEXT NOT NULL, input_digest TEXT NOT NULL,
    model_revision TEXT, profile_digest TEXT, runtime_epoch TEXT,
    admission TEXT NOT NULL CHECK(admission IN ('reserved','submitted','rejected','uncertain')),
    execution TEXT NOT NULL DEFAULT 'not_started', error_code TEXT,
    settled INTEGER NOT NULL DEFAULT 0 CHECK(settled IN (0,1)),
    projected INTEGER NOT NULL DEFAULT 0 CHECK(projected IN (0,1)),
    reconcile_order INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
    UNIQUE(change_request_id,idempotency_key), UNIQUE(change_request_id,generation)
);
CREATE TABLE "dsh_chat_inputs" (
    input_id TEXT PRIMARY KEY,
    chat_id TEXT NOT NULL REFERENCES "dsh_chat_links"(chat_id) ON DELETE CASCADE,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL CHECK (length(request_hash)=64),
    actor_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('start','continue','confirm_query','message')),
    admission TEXT NOT NULL CHECK (admission IN ('reserved','submitted','rejected','uncertain')),
    process_epoch TEXT NOT NULL,
    runtime_epoch TEXT,
    command_ref TEXT REFERENCES connector_commands(id),
    fact_id TEXT,
    fact_digest TEXT,
    error_code TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    model_revision TEXT, image_delivery_state TEXT
    CHECK (image_delivery_state IN ('pending','complete','failed','unknown')), image_delivery_error_code TEXT
    CHECK (image_delivery_error_code IS NULL OR length(image_delivery_error_code) BETWEEN 1 AND 200), image_delivery_seq INTEGER
    CHECK (image_delivery_seq IS NULL OR image_delivery_seq >= 0),
    UNIQUE(chat_id, idempotency_key)
);
INSERT INTO "dsh_chat_inputs" VALUES('0000000000000000000000000000000e','0000000000000000000000000000000d','live','08c51784e36e74759adce06071ac04a43b2dafa1b95a61ac7d35f067bb3953d9','usr-1','start','submitted','gateway-epoch-1','runtime-epoch-1','command-00000000000000000000000000000010','fact-00000000000000000000000000000012','82c83429bab995fdf2a7e1c242ff458aaf3780b791f5cf47e9d39cc708b1527a',NULL,1792972800.0,1792972800.0,'model:one',NULL,NULL,NULL);
INSERT INTO "dsh_chat_inputs" VALUES('00000000000000000000000000000019','00000000000000000000000000000018','stale-rebind','5a564134f95911b4f4428c6b377af20a5d72727fcad7a153e8f81824f95f473c','usr-1','start','submitted','gateway-epoch-1','runtime-epoch-1','command-0000000000000000000000000000001b','fact-0000000000000000000000000000001d','943858e626c7d4e525147fb098506a39e7a065aec6294dbf1013b33383ae7b85',NULL,1792972800.0,1792972800.0,'model:one',NULL,NULL,NULL);
CREATE TABLE "dsh_chat_links" (
    chat_id TEXT PRIMARY KEY REFERENCES chat_sessions(id) ON DELETE CASCADE,
    native_id TEXT NOT NULL UNIQUE,
    deployment_target_id TEXT REFERENCES deployment_targets(id),
    binding_fingerprint TEXT CHECK (length(binding_fingerprint)=64),
    profile_digest TEXT NOT NULL CHECK (length(profile_digest)=64),
    created_at REAL NOT NULL,
    CHECK ((deployment_target_id IS NULL) = (binding_fingerprint IS NULL))
);
INSERT INTO "dsh_chat_links" VALUES('0000000000000000000000000000000d','0000000000000000000000000000000f','target-00000000000000000000000000000007','a2b2eb80105cfdf28f258bc82ec7f5179be39800576c5455b9fd8a545a199108','aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',1792972800.0);
INSERT INTO "dsh_chat_links" VALUES('00000000000000000000000000000018','0000000000000000000000000000001a','target-0000000000000000000000000000000b','0e9b2e139897967e36005a1173044f7373ec1ca61b3e53971fe72551cce54564','aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',1792972800.0);
CREATE TABLE "dsh_investigation_inputs" (
    input_id TEXT PRIMARY KEY,
    investigation_id TEXT NOT NULL REFERENCES "dsh_investigations"(investigation_id),
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('start','continue','confirm_query')),
    admission TEXT NOT NULL CHECK (admission IN ('reserved','submitted','rejected','uncertain')),
    process_epoch TEXT NOT NULL,
    runtime_epoch TEXT,
    model_revision TEXT,
    profile_digest TEXT,
    input_json TEXT,
    fact_json TEXT,
    command_ref TEXT REFERENCES connector_commands(id),
    projected INTEGER NOT NULL DEFAULT 0 CHECK (projected IN (0,1)),
    error_code TEXT,
    created_at REAL NOT NULL,
    UNIQUE(investigation_id,idempotency_key)
);
CREATE TABLE "dsh_investigations" (
    investigation_id TEXT PRIMARY KEY REFERENCES investigations(id),
    request_id TEXT UNIQUE REFERENCES diagnosis_requests(id),
    native_id TEXT NOT NULL UNIQUE,
    ingress_verified INTEGER NOT NULL CHECK (ingress_verified IN (0,1)),
    target_snapshot_json TEXT,
    binding_fingerprint TEXT,
    profile_digest TEXT,
    execution TEXT NOT NULL DEFAULT 'not_started',
    cursor TEXT,
    error_code TEXT,
    created_at REAL NOT NULL,
    reconcile_order INTEGER NOT NULL DEFAULT 0,
    start_policy TEXT NOT NULL DEFAULT 'automatic_alert'
        CHECK (start_policy IN ('automatic_alert','explicit')),
    CHECK ((start_policy='automatic_alert' AND request_id IS NOT NULL)
        OR (start_policy='explicit' AND request_id IS NULL AND ingress_verified=0
            AND target_snapshot_json IS NOT NULL AND binding_fingerprint IS NOT NULL))
);
INSERT INTO "dsh_investigations" VALUES('investigation-00000000000000000000000000000014','diagnosis-request-00000000000000000000000000000015','00000000000000000000000000000016',1,'{"deployment_target_id": "target-00000000000000000000000000000007", "cluster_id": "cluster-test", "namespace": "shop", "workload_kind": "Deployment", "workload_name": "checkout", "service_id": "service-00000000000000000000000000000006", "team_id": "team-4", "binding_id": "binding-00000000000000000000000000000008", "binding_revision": 1}','a2b2eb80105cfdf28f258bc82ec7f5179be39800576c5455b9fd8a545a199108',NULL,'not_started',NULL,NULL,1792972800.0,0,'automatic_alert');
INSERT INTO "dsh_investigations" VALUES('investigation-0000000000000000000000000000001f','diagnosis-request-00000000000000000000000000000020','00000000000000000000000000000021',1,'{"deployment_target_id": "target-0000000000000000000000000000000b", "cluster_id": "cluster-test", "namespace": "shop", "workload_kind": "Deployment", "workload_name": "checkout-stale", "service_id": "service-00000000000000000000000000000006", "team_id": "team-4", "binding_id": "binding-0000000000000000000000000000000c", "binding_revision": 1}','0e9b2e139897967e36005a1173044f7373ec1ca61b3e53971fe72551cce54564',NULL,'not_started',NULL,NULL,1792972800.0,0,'automatic_alert');
CREATE TABLE dsh_plugin_admission_generations (
    plugin_id TEXT NOT NULL,
    version TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 1 CHECK (generation > 0),
    PRIMARY KEY (plugin_id, version),
    FOREIGN KEY (plugin_id, version)
        REFERENCES dsh_plugin_versions(plugin_id, version)
        ON DELETE CASCADE
);
CREATE TABLE dsh_plugin_approvals (
    plugin_id TEXT NOT NULL,
    version TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('approved', 'revoked')),
    actor_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (plugin_id, version),
    FOREIGN KEY (plugin_id, version) REFERENCES dsh_plugin_versions(plugin_id, version)
);
CREATE TABLE dsh_plugin_sources (
    id TEXT PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,
    title TEXT,
    description TEXT,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    last_status TEXT NOT NULL DEFAULT 'never' CHECK (last_status IN ('never', 'ready', 'failed')),
    last_error TEXT,
    last_fetched_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE dsh_plugin_versions (
    plugin_id TEXT NOT NULL REFERENCES dsh_plugins(id) ON DELETE CASCADE,
    version TEXT NOT NULL,
    publish_timestamp REAL NOT NULL,
    source_json TEXT NOT NULL CHECK (json_valid(source_json)),
    engines_json TEXT NOT NULL CHECK (json_valid(engines_json)),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL, withdrawn INTEGER NOT NULL DEFAULT 0 CHECK (withdrawn IN (0, 1)), revision_hash TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (plugin_id, version)
);
CREATE TABLE dsh_plugins (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES dsh_plugin_sources(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    title TEXT,
    description TEXT,
    author TEXT,
    homepage TEXT,
    repository_json TEXT CHECK (repository_json IS NULL OR json_valid(repository_json)),
    metadata_json TEXT NOT NULL CHECK (json_valid(metadata_json)),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL, withdrawn INTEGER NOT NULL DEFAULT 0 CHECK (withdrawn IN (0, 1)),
    UNIQUE (source_id, name)
);
CREATE TABLE evidence_steps (
            id TEXT NOT NULL,
            investigation_id TEXT NOT NULL,
            sequence INTEGER NOT NULL CHECK (sequence > 0),
            purpose TEXT NOT NULL CHECK (length(purpose) > 0),
            source TEXT NOT NULL CHECK (length(source) > 0),
            scope_json TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('running', 'succeeded', 'partial', 'failed', 'skipped')),
            result TEXT,
            impact TEXT NOT NULL CHECK (length(impact) > 0),
            evidence_references_json TEXT NOT NULL,
            missing_guidance TEXT,
            observed_at REAL NOT NULL,
            expires_at REAL NOT NULL CHECK (expires_at >= observed_at),
            PRIMARY KEY (investigation_id, id),
            UNIQUE (investigation_id, sequence),
            FOREIGN KEY (investigation_id) REFERENCES investigations(id)
        );
CREATE TABLE incident_report_drafts (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    source_revision INTEGER NOT NULL CHECK (source_revision > 0),
    source_resolved_at REAL NOT NULL,
    included_investigation_ids_json TEXT NOT NULL CHECK (json_valid(included_investigation_ids_json)),
    facts_json TEXT NOT NULL CHECK (json_valid(facts_json)),
    decision_action_history_json TEXT NOT NULL CHECK (json_valid(decision_action_history_json)),
    evidence_references_json TEXT NOT NULL CHECK (json_valid(evidence_references_json)),
    impact TEXT NOT NULL DEFAULT '',
    root_cause TEXT NOT NULL DEFAULT '',
    resolution_summary TEXT NOT NULL DEFAULT '',
    follow_up TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'published')),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    updated_by TEXT NOT NULL,
    UNIQUE (incident_id, source_revision),
    FOREIGN KEY (incident_id) REFERENCES incidents(id),
    FOREIGN KEY (updated_by) REFERENCES users(id)
);
CREATE TABLE incident_report_publications (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    draft_id TEXT NOT NULL UNIQUE,
    version INTEGER NOT NULL CHECK (version > 0),
    report_json TEXT NOT NULL CHECK (json_valid(report_json)),
    published_by TEXT NOT NULL,
    published_at REAL NOT NULL,
    UNIQUE (incident_id, version),
    FOREIGN KEY (incident_id) REFERENCES incidents(id),
    FOREIGN KEY (draft_id) REFERENCES incident_report_drafts(id),
    FOREIGN KEY (published_by) REFERENCES users(id)
);
CREATE TABLE incidents (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL CHECK (length(title) > 0),
            severity TEXT NOT NULL CHECK (severity IN ('critical', 'high', 'medium', 'low')),
            status TEXT NOT NULL CHECK (status IN ('active', 'resolved')),
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL CHECK (updated_at >= created_at)
        , cluster_id TEXT REFERENCES clusters(cluster_id), namespace TEXT, alertname TEXT, binding_status TEXT CHECK (binding_status IN ('bound', 'unbound')), correlation_key TEXT, deployment_target_id TEXT REFERENCES deployment_targets(id), resource_binding_id TEXT REFERENCES resource_bindings(id), binding_revision INTEGER, service_id TEXT REFERENCES services(id), team_id TEXT REFERENCES teams(id), workload_kind TEXT, workload_name TEXT, revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0), lifecycle_state TEXT NOT NULL DEFAULT 'firing'
    CHECK (lifecycle_state IN ('firing', 'stabilizing', 'resolved', 'reopened')), resolved_at REAL, reopened_at REAL, evidence_revision INTEGER NOT NULL DEFAULT 0 CHECK (evidence_revision >= 0), origin TEXT NOT NULL DEFAULT 'alert' CHECK (origin IN ('alert', 'user')));
INSERT INTO "incidents" VALUES('incident-00000000000000000000000000000013','DeploymentUnavailable - Checkout','medium','active',1792972800.0,1792972800.0,'cluster-test','shop','DeploymentUnavailable','bound','target:target-00000000000000000000000000000007|alert:DeploymentUnavailable','target-00000000000000000000000000000007','binding-00000000000000000000000000000008',1,'service-00000000000000000000000000000006','team-4','Deployment','checkout',1,'firing',NULL,NULL,0,'alert');
INSERT INTO "incidents" VALUES('incident-0000000000000000000000000000001e','DeploymentUnavailable - Checkout','medium','active',1792972800.0,1792972800.0,'cluster-test','shop','DeploymentUnavailable','bound','target:target-0000000000000000000000000000000b|alert:DeploymentUnavailable','target-0000000000000000000000000000000b','binding-0000000000000000000000000000000c',1,'service-00000000000000000000000000000006','team-4','Deployment','checkout-stale',1,'firing',NULL,NULL,0,'alert');
CREATE TABLE investigation_events (
    investigation_id TEXT NOT NULL,
    event_id INTEGER NOT NULL CHECK (event_id > 0),
    idempotency_key TEXT NOT NULL CHECK (length(idempotency_key) > 0),
    event_type TEXT NOT NULL CHECK (length(event_type) > 0),
    actor_id TEXT,
    payload_json TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (investigation_id, event_id),
    UNIQUE (investigation_id, idempotency_key),
    FOREIGN KEY (investigation_id) REFERENCES investigations(id)
);
INSERT INTO "investigation_events" VALUES('investigation-00000000000000000000000000000014',1,'lifecycle:queued','investigation.lifecycle',NULL,'{"from":null,"reason":"alert_signal","to":"queued"}','e66d041d0ae0ce7812ef4c12486b26594c067234df1986f6e00d1ba34f90f8e0',1792972800.0);
INSERT INTO "investigation_events" VALUES('investigation-0000000000000000000000000000001f',1,'lifecycle:queued','investigation.lifecycle',NULL,'{"from":null,"reason":"alert_signal","to":"queued"}','e66d041d0ae0ce7812ef4c12486b26594c067234df1986f6e00d1ba34f90f8e0',1792972800.0);
CREATE TABLE investigation_judgments (
            investigation_id TEXT PRIMARY KEY,
            summary TEXT NOT NULL CHECK (length(summary) > 0),
            valid INTEGER NOT NULL DEFAULT 1 CHECK (valid IN (0, 1)),
            evidence_gate_status TEXT NOT NULL CHECK (evidence_gate_status IN ('complete', 'incomplete')),
            next_evidence_guidance_json TEXT NOT NULL,
            FOREIGN KEY (investigation_id) REFERENCES investigations(id)
        );
CREATE TABLE investigations (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'paused', 'human_led', 'completed', 'failed', 'terminated')),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE (incident_id, sequence),
    FOREIGN KEY (incident_id) REFERENCES incidents(id)
);
INSERT INTO "investigations" VALUES('investigation-00000000000000000000000000000014','incident-00000000000000000000000000000013',1,'queued',1792972800.0,1792972800.0);
INSERT INTO "investigations" VALUES('investigation-0000000000000000000000000000001f','incident-0000000000000000000000000000001e',1,'queued',1792972800.0,1792972800.0);
CREATE TABLE kubernetes_change_authorities (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    environment TEXT NOT NULL CHECK (environment IN ('prod', 'staging', 'dev', 'test')),
    scope_type TEXT NOT NULL CHECK (scope_type IN ('object', 'namespace', 'service', 'cluster')),
    scope_json TEXT NOT NULL CHECK (json_valid(scope_json)),
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(user_id, environment, scope_type, scope_json)
);
CREATE TABLE kubernetes_change_execution_steps (
    id TEXT PRIMARY KEY,
    execution_id TEXT NOT NULL REFERENCES kubernetes_change_executions(id),
    ordinal INTEGER NOT NULL CHECK (ordinal > 0),
    direction TEXT NOT NULL CHECK (direction IN ('forward', 'rollback')),
    source_step_id TEXT REFERENCES kubernetes_change_execution_steps(id),
    command_id TEXT NOT NULL UNIQUE,
    change_hash TEXT NOT NULL CHECK (length(change_hash) = 64),
    change_json TEXT NOT NULL CHECK (json_valid(change_json)),
    inverse_change_json TEXT CHECK (inverse_change_json IS NULL OR json_valid(inverse_change_json)),
    status TEXT NOT NULL CHECK (status IN (
        'pending', 'queued', 'dispatched', 'started', 'succeeded', 'failed',
        'stale', 'post_check_failed', 'unknown_outcome', 'rolled_back', 'cancelled'
    )),
    result_json TEXT CHECK (result_json IS NULL OR json_valid(result_json)),
    created_at REAL NOT NULL,
    started_at REAL,
    completed_at REAL, secure_inputs_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(secure_inputs_json)),
    UNIQUE(execution_id, direction, ordinal),
    UNIQUE(source_step_id)
);
CREATE TABLE kubernetes_change_executions (
    id TEXT PRIMARY KEY,
    change_request_id TEXT NOT NULL REFERENCES change_requests(id),
    phase_id TEXT NOT NULL UNIQUE REFERENCES change_plan_phases(id),
    revision_id TEXT NOT NULL REFERENCES change_plan_revisions(id),
    approval_id TEXT NOT NULL UNIQUE REFERENCES kubernetes_phase_approvals(id),
    connector_id TEXT NOT NULL REFERENCES connector_enrollments(connector_id),
    cluster_id TEXT NOT NULL REFERENCES clusters(cluster_id),
    actor_id TEXT NOT NULL REFERENCES users(id),
    reason TEXT NOT NULL,
    request_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL CHECK (length(request_hash) = 64),
    execution_timeout_seconds INTEGER NOT NULL CHECK (execution_timeout_seconds BETWEEN 300 AND 1800),
    rollback_policy TEXT NOT NULL CHECK (rollback_policy IN ('stop_only', 'rollback_completed')),
    status TEXT NOT NULL CHECK (status IN (
        'queued', 'dispatched', 'started', 'succeeded', 'failed', 'stale',
        'post_check_failed', 'unknown_outcome', 'cancel_requested', 'cancelled',
        'rolling_back', 'rolled_back', 'rollback_failed'
    )),
    result_json TEXT CHECK (result_json IS NULL OR json_valid(result_json)),
    created_at REAL NOT NULL,
    started_at REAL,
    completed_at REAL,
    cancel_requested_at REAL,
    cancelled_at REAL, availability_status TEXT
CHECK (availability_status IS NULL OR availability_status = 'secure_input_unavailable'),
    UNIQUE(actor_id, idempotency_key)
);
CREATE TABLE kubernetes_change_reconciliations (
    id TEXT PRIMARY KEY,
    execution_id TEXT NOT NULL REFERENCES kubernetes_change_executions(id),
    step_id TEXT NOT NULL UNIQUE REFERENCES kubernetes_change_execution_steps(id),
    mutation_command_id TEXT NOT NULL UNIQUE,
    observation_command_id TEXT NOT NULL UNIQUE REFERENCES connector_commands(id),
    classification TEXT NOT NULL CHECK (classification IN ('unknown_outcome', 'effect_observed')),
    state TEXT NOT NULL CHECK (state IN ('pending', 'observed', 'accepted', 'resolved')),
    evidence_json TEXT NOT NULL CHECK (json_valid(evidence_json)),
    evidence_sha256 TEXT NOT NULL CHECK (length(evidence_sha256) = 64),
    observed_at REAL,
    accepted_by TEXT REFERENCES users(id),
    acceptance_reason TEXT,
    acceptance_request_id TEXT,
    acceptance_idempotency_key TEXT,
    acceptance_request_hash TEXT CHECK (
        acceptance_request_hash IS NULL OR length(acceptance_request_hash) = 64
    ),
    accepted_at REAL,
    replanning_phase_id TEXT UNIQUE REFERENCES change_plan_phases(id),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(accepted_by, acceptance_idempotency_key)
);
CREATE TABLE kubernetes_change_validation_secure_inputs (
    validation_id TEXT NOT NULL REFERENCES kubernetes_change_validations(id) ON DELETE CASCADE,
    secure_input_id TEXT NOT NULL REFERENCES secure_inputs(id),
    PRIMARY KEY (validation_id, secure_input_id)
);
CREATE TABLE kubernetes_change_validations (
    id TEXT PRIMARY KEY,
    change_request_id TEXT NOT NULL REFERENCES change_requests(id) ON DELETE CASCADE,
    phase_id TEXT NOT NULL REFERENCES change_plan_phases(id) ON DELETE CASCADE,
    revision_id TEXT NOT NULL REFERENCES change_plan_revisions(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL CHECK (ordinal > 0),
    cluster_id TEXT NOT NULL REFERENCES clusters(cluster_id),
    command_id TEXT UNIQUE REFERENCES connector_commands(id),
    draft_json TEXT NOT NULL CHECK (json_valid(draft_json)),
    status TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed', 'superseded')),
    policy_error_json TEXT CHECK (policy_error_json IS NULL OR json_valid(policy_error_json)),
    result_json TEXT CHECK (result_json IS NULL OR json_valid(result_json)),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(revision_id, ordinal)
);
CREATE TABLE kubernetes_execution_cancellations (
    execution_id TEXT PRIMARY KEY REFERENCES kubernetes_change_executions(id),
    actor_id TEXT NOT NULL REFERENCES users(id),
    reason TEXT NOT NULL,
    request_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL CHECK (length(request_hash) = 64),
    requested_at REAL NOT NULL,
    UNIQUE(actor_id, idempotency_key)
);
CREATE TABLE kubernetes_execution_grants (
    id TEXT PRIMARY KEY,
    execution_id TEXT NOT NULL REFERENCES kubernetes_change_executions(id),
    step_id TEXT NOT NULL UNIQUE REFERENCES kubernetes_change_execution_steps(id),
    phase_id TEXT NOT NULL REFERENCES change_plan_phases(id),
    approval_id TEXT NOT NULL REFERENCES kubernetes_phase_approvals(id),
    command_id TEXT NOT NULL UNIQUE,
    change_hash TEXT NOT NULL CHECK (length(change_hash) = 64),
    issued_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    consumed_at REAL,
    revoked_at REAL,
    CHECK (expires_at > issued_at)
);
CREATE TABLE kubernetes_phase_approval_audit (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    change_request_id TEXT NOT NULL REFERENCES change_requests(id),
    phase_id TEXT REFERENCES change_plan_phases(id),
    actor_id TEXT,
    result TEXT NOT NULL,
    reason TEXT NOT NULL,
    request_id TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE kubernetes_phase_approvals (
    id TEXT PRIMARY KEY,
    phase_id TEXT NOT NULL UNIQUE REFERENCES change_plan_phases(id),
    revision_id TEXT NOT NULL UNIQUE REFERENCES change_plan_revisions(id),
    approver_id TEXT NOT NULL REFERENCES users(id),
    authority_ids_json TEXT NOT NULL CHECK (json_valid(authority_ids_json)),
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL CHECK (length(request_hash) = 64),
    reason TEXT NOT NULL,
    request_id TEXT NOT NULL,
    rollback_policy TEXT NOT NULL CHECK (rollback_policy IN ('stop_only', 'rollback_completed')),
    target_confirmations_json TEXT NOT NULL CHECK (json_valid(target_confirmations_json)),
    frozen_changes_json TEXT NOT NULL CHECK (json_valid(frozen_changes_json)),
    dry_run_expires_at REAL NOT NULL,
    approved_at REAL NOT NULL,
    start_expires_at REAL NOT NULL,
    UNIQUE(approver_id, idempotency_key)
);
CREATE TABLE ldap_group_mappings (
    group_dn TEXT NOT NULL,
    role_name TEXT NOT NULL,
    scope_type TEXT NOT NULL,
    scope_value TEXT NOT NULL,
    PRIMARY KEY (group_dn, role_name, scope_type, scope_value)
);
CREATE TABLE mcp_integrations (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    credential_nonce BLOB,
    credential_ciphertext BLOB,
    credential_sha256 TEXT,
    credential_key_fingerprint TEXT,
    capabilities_json TEXT NOT NULL CHECK (json_valid(capabilities_json)),
    allowed_scope_json TEXT NOT NULL CHECK (json_valid(allowed_scope_json)),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    revision TEXT NOT NULL,
    verification_state TEXT NOT NULL CHECK (verification_state IN ('unverified', 'verified', 'failed')),
    verification_reason TEXT,
    verified_revision TEXT,
    capability_snapshot_json TEXT CHECK (capability_snapshot_json IS NULL OR json_valid(capability_snapshot_json)),
    verified_snapshot_json TEXT CHECK (verified_snapshot_json IS NULL OR json_valid(verified_snapshot_json)),
    health_status TEXT NOT NULL CHECK (health_status IN ('unknown', 'ok', 'unavailable')),
    health_error TEXT,
    health_checked_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    CHECK ((credential_nonce IS NULL) = (credential_ciphertext IS NULL)),
    CHECK ((credential_nonce IS NULL) = (credential_sha256 IS NULL)),
    CHECK ((credential_nonce IS NULL) = (credential_key_fingerprint IS NULL))
);
CREATE TABLE notification_connector_presence (
    cluster_id TEXT PRIMARY KEY,
    connector_id TEXT NOT NULL,
    observed_status TEXT NOT NULL CHECK (observed_status IN ('online', 'offline')),
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    updated_at REAL NOT NULL
);
CREATE TABLE notification_requests (
    event_id TEXT PRIMARY KEY,
    content_hash TEXT NOT NULL CHECK (length(content_hash) = 64),
    request_json TEXT NOT NULL CHECK (json_valid(request_json)),
    status TEXT NOT NULL CHECK (status IN ('pending', 'accepted')),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    next_attempt_at REAL NOT NULL,
    last_error TEXT,
    accepted_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
INSERT INTO "notification_requests" VALUES('incident.opened:incident-00000000000000000000000000000013:1','bf764739adac4f411a5d83a2604577678f9b10ac493510f98e492c6a7e88a6b4','{"console_path":"/incidents/incident-00000000000000000000000000000013","event_id":"incident.opened:incident-00000000000000000000000000000013:1","event_type":"incident.opened","facts":{"incident_id":"incident-00000000000000000000000000000013","status":"opened"},"occurred_at":"2026-10-26T00:00:00Z","scope":{"cluster_id":"cluster-test","environment":"prod","namespace":"shop","resource_id":"checkout","resource_type":"Deployment","service_id":"service-00000000000000000000000000000006","team_id":"team-4"},"severity":"warning","subject":{"id":"incident-00000000000000000000000000000013","type":"incident","version":1},"summary":"DeploymentUnavailable - Checkout: opened","version":1}','pending',0,1792972800.0,NULL,NULL,1792972800.0,1792972800.0);
INSERT INTO "notification_requests" VALUES('incident.opened:incident-0000000000000000000000000000001e:1','ddb68b9539fd29eaccebe81fa85216d2fa0219b2d0adab154b7120d8738aaf60','{"console_path":"/incidents/incident-0000000000000000000000000000001e","event_id":"incident.opened:incident-0000000000000000000000000000001e:1","event_type":"incident.opened","facts":{"incident_id":"incident-0000000000000000000000000000001e","status":"opened"},"occurred_at":"2026-10-26T00:00:00Z","scope":{"cluster_id":"cluster-test","environment":"prod","namespace":"shop","resource_id":"checkout-stale","resource_type":"Deployment","service_id":"service-00000000000000000000000000000006","team_id":"team-4"},"severity":"warning","subject":{"id":"incident-0000000000000000000000000000001e","type":"incident","version":1},"summary":"DeploymentUnavailable - Checkout: opened","version":1}','pending',0,1792972800.0,NULL,NULL,1792972800.0,1792972800.0);
CREATE TABLE platform_configuration_resume_operations (
    request_id TEXT PRIMARY KEY,
    actor_id TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (length(reason) > 0),
    resumed INTEGER NOT NULL CHECK (resumed IN (0, 1)),
    decided_at REAL NOT NULL
);
CREATE TABLE platform_setup_decision_operations (
    request_id TEXT PRIMARY KEY,
    capability TEXT NOT NULL CHECK (capability = 'notification'),
    decision TEXT NOT NULL CHECK (decision IN ('active', 'skipped')),
    actor_id TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (length(reason) > 0),
    decided_at REAL NOT NULL
, expected_revision TEXT, identity_version INTEGER NOT NULL DEFAULT 1);
CREATE TABLE platform_setup_decisions (
    capability TEXT PRIMARY KEY CHECK (capability = 'notification'),
    decision TEXT NOT NULL CHECK (decision IN ('active', 'skipped')),
    actor_id TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (length(reason) > 0),
    decided_at REAL NOT NULL,
    request_id TEXT NOT NULL
);
CREATE TABLE recommended_actions (
            id TEXT NOT NULL,
            investigation_id TEXT NOT NULL,
            version INTEGER NOT NULL CHECK (version > 0),
            summary TEXT NOT NULL CHECK (length(summary) > 0),
            change_intent TEXT NOT NULL CHECK (change_intent IN ('generic', 'controlled_restart')),
            target_json TEXT NOT NULL CHECK (json_valid(target_json)),
            evidence_step_ids_json TEXT NOT NULL CHECK (json_valid(evidence_step_ids_json)),
            safeguards_json TEXT NOT NULL CHECK (json_valid(safeguards_json)),
            gate_status TEXT NOT NULL CHECK (gate_status IN ('complete', 'incomplete')),
            gate_reasons_json TEXT NOT NULL CHECK (json_valid(gate_reasons_json)),
            action_hash TEXT NOT NULL CHECK (length(action_hash) = 64),
            stale INTEGER NOT NULL DEFAULT 0 CHECK (stale IN (0, 1)),
            created_at REAL NOT NULL,
            PRIMARY KEY (investigation_id, id, version),
            FOREIGN KEY (investigation_id) REFERENCES investigations(id)
        );
CREATE TABLE recovery_observations (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    evidence_revision INTEGER NOT NULL CHECK (evidence_revision > 0),
    observed_at REAL NOT NULL,
    stabilizes_at REAL NOT NULL CHECK (stabilizes_at >= observed_at),
    cancelled_at REAL,
    resolved_at REAL, resolved_webhook_request_id TEXT,
    CHECK (cancelled_at IS NULL OR resolved_at IS NULL),
    FOREIGN KEY (incident_id) REFERENCES incidents(id)
);
CREATE TABLE rejected_change_request_proposals (
    change_request_id TEXT PRIMARY KEY, incident_id TEXT NOT NULL, actor_id TEXT NOT NULL,
    desired_outcome TEXT NOT NULL,
    context TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_id TEXT NOT NULL,
    result TEXT NOT NULL, reason TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE resource_bindings (
    id TEXT PRIMARY KEY,
    deployment_target_id TEXT NOT NULL UNIQUE,
    service_id TEXT NOT NULL,
    team_id TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
    confirmed_by TEXT NOT NULL,
    confirmed_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    FOREIGN KEY (deployment_target_id) REFERENCES deployment_targets(id),
    FOREIGN KEY (service_id) REFERENCES services(id),
    FOREIGN KEY (team_id) REFERENCES teams(id)
);
INSERT INTO "resource_bindings" VALUES('binding-00000000000000000000000000000008','target-00000000000000000000000000000007','service-00000000000000000000000000000006','team-4',1,'setup',1792972800.0,1792972800.0);
INSERT INTO "resource_bindings" VALUES('binding-0000000000000000000000000000000c','target-0000000000000000000000000000000b','service-00000000000000000000000000000023','team-9',2,'setup',1792972800.0,1792972800.0);
CREATE TABLE role_bindings (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            role TEXT NOT NULL CHECK (role IN ('platform_administrator', 'sre')),
            scope_type TEXT NOT NULL CHECK (scope_type IN ('platform', 'team')),
            scope_id TEXT,
            active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            CHECK (
                (role = 'platform_administrator' AND scope_type = 'platform' AND scope_id IS NULL)
                OR (role = 'sre' AND scope_type = 'team' AND scope_id IS NOT NULL)
            ),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (scope_id) REFERENCES teams(id) ON DELETE CASCADE
        );
INSERT INTO "role_bindings" VALUES('rb-6','usr-1','sre','team','team-4',1,1792972800.0,1792972800.0);
INSERT INTO "role_bindings" VALUES('rb-7','usr-3','platform_administrator','platform',NULL,1,1792972800.0,1792972800.0);
INSERT INTO "role_bindings" VALUES('rb-11','usr-1','sre','team','team-9',1,1792972800.0,1792972800.0);
CREATE TABLE role_permissions (
    role_id TEXT NOT NULL,
    permission TEXT NOT NULL,
    PRIMARY KEY (role_id, permission),
    FOREIGN KEY (role_id) REFERENCES roles(id) ON DELETE CASCADE
);
INSERT INTO "role_permissions" VALUES('admin','view_settings');
INSERT INTO "role_permissions" VALUES('admin','sync_ldap');
INSERT INTO "role_permissions" VALUES('admin','execute_mutation');
INSERT INTO "role_permissions" VALUES('admin','view_users');
INSERT INTO "role_permissions" VALUES('admin','manage_service_ownership');
INSERT INTO "role_permissions" VALUES('admin','k8s_read');
INSERT INTO "role_permissions" VALUES('admin','manage_users');
INSERT INTO "role_permissions" VALUES('admin','manage_runbooks');
INSERT INTO "role_permissions" VALUES('admin','manage_settings');
INSERT INTO "role_permissions" VALUES('admin','view_cost');
INSERT INTO "role_permissions" VALUES('admin','configure_notifications');
INSERT INTO "role_permissions" VALUES('admin','approve_action');
INSERT INTO "role_permissions" VALUES('admin','view_incident');
INSERT INTO "role_permissions" VALUES('admin','query_audit');
INSERT INTO "role_permissions" VALUES('admin','view_evidence');
INSERT INTO "role_permissions" VALUES('admin','view_runbooks');
INSERT INTO "role_permissions" VALUES('admin','view_policy');
INSERT INTO "role_permissions" VALUES('viewer','view_incident');
INSERT INTO "role_permissions" VALUES('viewer','view_runbooks');
INSERT INTO "role_permissions" VALUES('viewer','view_cost');
INSERT INTO "role_permissions" VALUES('viewer','view_evidence');
INSERT INTO "role_permissions" VALUES('operator','k8s_read');
INSERT INTO "role_permissions" VALUES('operator','view_evidence');
INSERT INTO "role_permissions" VALUES('operator','view_incident');
INSERT INTO "role_permissions" VALUES('operator','view_runbooks');
INSERT INTO "role_permissions" VALUES('operator','view_cost');
INSERT INTO "role_permissions" VALUES('approver','view_incident');
INSERT INTO "role_permissions" VALUES('approver','approve_action');
INSERT INTO "role_permissions" VALUES('approver','view_cost');
INSERT INTO "role_permissions" VALUES('approver','view_evidence');
INSERT INTO "role_permissions" VALUES('auditor','view_settings');
INSERT INTO "role_permissions" VALUES('auditor','query_audit');
INSERT INTO "role_permissions" VALUES('auditor','view_evidence');
INSERT INTO "role_permissions" VALUES('auditor','view_runbooks');
INSERT INTO "role_permissions" VALUES('auditor','view_policy');
INSERT INTO "role_permissions" VALUES('auditor','view_users');
CREATE TABLE roles (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    builtin INTEGER NOT NULL DEFAULT 0
);
INSERT INTO "roles" VALUES('admin','admin',1);
INSERT INTO "roles" VALUES('viewer','viewer',1);
INSERT INTO "roles" VALUES('operator','operator',1);
INSERT INTO "roles" VALUES('approver','approver',1);
INSERT INTO "roles" VALUES('auditor','auditor',1);
CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at REAL NOT NULL);
INSERT INTO "schema_migrations" VALUES(1,1792972800.0);
INSERT INTO "schema_migrations" VALUES(2,1792972800.0);
INSERT INTO "schema_migrations" VALUES(3,1792972800.0);
INSERT INTO "schema_migrations" VALUES(4,1792972800.0);
INSERT INTO "schema_migrations" VALUES(5,1792972800.0);
INSERT INTO "schema_migrations" VALUES(6,1792972800.0);
INSERT INTO "schema_migrations" VALUES(7,1792972800.0);
INSERT INTO "schema_migrations" VALUES(8,1792972800.0);
INSERT INTO "schema_migrations" VALUES(9,1792972800.0);
INSERT INTO "schema_migrations" VALUES(10,1792972800.0);
INSERT INTO "schema_migrations" VALUES(11,1792972800.0);
INSERT INTO "schema_migrations" VALUES(12,1792972800.0);
INSERT INTO "schema_migrations" VALUES(13,1792972800.0);
INSERT INTO "schema_migrations" VALUES(14,1792972800.0);
INSERT INTO "schema_migrations" VALUES(15,1792972800.0);
INSERT INTO "schema_migrations" VALUES(16,1792972800.0);
INSERT INTO "schema_migrations" VALUES(17,1792972800.0);
INSERT INTO "schema_migrations" VALUES(18,1792972800.0);
INSERT INTO "schema_migrations" VALUES(19,1792972800.0);
INSERT INTO "schema_migrations" VALUES(20,1792972800.0);
INSERT INTO "schema_migrations" VALUES(21,1792972800.0);
INSERT INTO "schema_migrations" VALUES(22,1792972800.0);
INSERT INTO "schema_migrations" VALUES(23,1792972800.0);
INSERT INTO "schema_migrations" VALUES(24,1792972800.0);
INSERT INTO "schema_migrations" VALUES(25,1792972800.0);
INSERT INTO "schema_migrations" VALUES(26,1792972800.0);
INSERT INTO "schema_migrations" VALUES(27,1792972800.0);
INSERT INTO "schema_migrations" VALUES(28,1792972800.0);
INSERT INTO "schema_migrations" VALUES(29,1792972800.0);
INSERT INTO "schema_migrations" VALUES(30,1792972800.0);
INSERT INTO "schema_migrations" VALUES(31,1792972800.0);
INSERT INTO "schema_migrations" VALUES(32,1792972800.0);
INSERT INTO "schema_migrations" VALUES(33,1792972800.0);
INSERT INTO "schema_migrations" VALUES(34,1792972800.0);
INSERT INTO "schema_migrations" VALUES(35,1792972800.0);
INSERT INTO "schema_migrations" VALUES(36,1792972800.0);
INSERT INTO "schema_migrations" VALUES(37,1792972800.0);
INSERT INTO "schema_migrations" VALUES(38,1792972800.0);
INSERT INTO "schema_migrations" VALUES(39,1792972800.0);
INSERT INTO "schema_migrations" VALUES(40,1792972800.0);
INSERT INTO "schema_migrations" VALUES(41,1792972800.0);
INSERT INTO "schema_migrations" VALUES(42,1792972800.0);
INSERT INTO "schema_migrations" VALUES(43,1792972800.0);
INSERT INTO "schema_migrations" VALUES(44,1792972800.0);
INSERT INTO "schema_migrations" VALUES(45,1792972800.0);
INSERT INTO "schema_migrations" VALUES(46,1792972800.0);
INSERT INTO "schema_migrations" VALUES(47,1792972800.0);
INSERT INTO "schema_migrations" VALUES(48,1792972800.0);
INSERT INTO "schema_migrations" VALUES(49,1792972800.0);
INSERT INTO "schema_migrations" VALUES(50,1792972800.0);
INSERT INTO "schema_migrations" VALUES(51,1792972800.0);
INSERT INTO "schema_migrations" VALUES(52,1792972800.0);
INSERT INTO "schema_migrations" VALUES(53,1792972800.0);
INSERT INTO "schema_migrations" VALUES(54,1792972800.0);
INSERT INTO "schema_migrations" VALUES(55,1792972800.0);
INSERT INTO "schema_migrations" VALUES(56,1792972800.0);
INSERT INTO "schema_migrations" VALUES(57,1792972800.0);
INSERT INTO "schema_migrations" VALUES(58,1792972800.0);
INSERT INTO "schema_migrations" VALUES(59,1792972800.0);
INSERT INTO "schema_migrations" VALUES(60,1792972800.0);
INSERT INTO "schema_migrations" VALUES(61,1792972800.0);
INSERT INTO "schema_migrations" VALUES(62,1792972800.0);
INSERT INTO "schema_migrations" VALUES(63,1792972800.0);
INSERT INTO "schema_migrations" VALUES(64,1792972800.0);
INSERT INTO "schema_migrations" VALUES(65,1792972800.0);
INSERT INTO "schema_migrations" VALUES(66,1792972800.0);
INSERT INTO "schema_migrations" VALUES(67,1792972800.0);
INSERT INTO "schema_migrations" VALUES(68,1792972800.0);
INSERT INTO "schema_migrations" VALUES(69,1792972800.0);
CREATE TABLE secure_input_revision_holds (
    secure_input_id TEXT NOT NULL REFERENCES secure_inputs(id) ON DELETE CASCADE,
    revision_id TEXT NOT NULL,
    released_at REAL,
    PRIMARY KEY (secure_input_id, revision_id)
);
CREATE TABLE secure_inputs (
    id TEXT PRIMARY KEY,
    actor_id TEXT NOT NULL REFERENCES users(id),
    key_name TEXT NOT NULL,
    placeholder TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL CHECK (source IN ('user', 'generated')),
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    key_fingerprint TEXT NOT NULL CHECK (length(key_fingerprint) = 64),
    nonce BLOB,
    ciphertext BLOB,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL CHECK (length(request_hash) = 64),
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    cleanup_after REAL,
    deleted_at REAL,
    UNIQUE(actor_id, idempotency_key),
    CHECK ((nonce IS NULL) = (ciphertext IS NULL)),
    CHECK ((ciphertext IS NULL) = (deleted_at IS NOT NULL))
);
CREATE TABLE services (
    id TEXT PRIMARY KEY,
    team_id TEXT NOT NULL,
    name TEXT NOT NULL CHECK (length(name) > 0),
    description TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE (team_id, name),
    FOREIGN KEY (team_id) REFERENCES teams(id)
);
INSERT INTO "services" VALUES('service-00000000000000000000000000000006','team-4','Checkout','',1,1792972800.0,1792972800.0);
INSERT INTO "services" VALUES('service-00000000000000000000000000000023','team-9','Checkout replacement','',1,1792972800.0,1792972800.0);
CREATE TABLE session_actors (
            actor_id TEXT PRIMARY KEY,
            actor_json TEXT NOT NULL CHECK (json_valid(actor_json))
        );
INSERT INTO "session_actors" VALUES('usr-1','{"actor_id":"usr-1","username":"alice","display_name":"alice","email":null,"roles":["viewer"],"scope":{"clusters":[],"services":[],"teams":[],"namespaces":[]},"groups":[],"department":null,"auth_source":"local","permissions":["view_cost","view_evidence","view_incident","view_runbooks"]}');
CREATE TABLE sessions (
            token_hash TEXT PRIMARY KEY CHECK (length(token_hash) = 64),
            actor_id TEXT NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL CHECK (expires_at > created_at), fresh_at REAL,
            FOREIGN KEY (actor_id) REFERENCES session_actors(actor_id) ON DELETE CASCADE
        );
INSERT INTO "sessions" VALUES('8ab315005e267dc18c06fa1f02c7769148ff30ad83159c928803e289588109b8','usr-1',1792972800.0,1793001600.0,1792972800.0);
CREATE TABLE skill_versions (
    skill_id TEXT NOT NULL REFERENCES skills(id),
    version INTEGER NOT NULL CHECK (version > 0),
    instruction TEXT NOT NULL,
    workflow_json TEXT NOT NULL CHECK (json_valid(workflow_json)),
    applicable_scope_json TEXT NOT NULL CHECK (json_valid(applicable_scope_json)),
    required_mcp_json TEXT NOT NULL CHECK (json_valid(required_mcp_json)),
    created_by TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (skill_id, version)
);
CREATE TABLE skills (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    active_version INTEGER CHECK (active_version IS NULL OR active_version > 0),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE team_memberships (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            team_id TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            UNIQUE (user_id, team_id),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE
        );
INSERT INTO "team_memberships" VALUES('tm-5','usr-1','team-4',1,1792972800.0,1792972800.0);
INSERT INTO "team_memberships" VALUES('tm-10','usr-1','team-9',1,1792972800.0,1792972800.0);
CREATE TABLE teams (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE CHECK (length(name) > 0),
            description TEXT NOT NULL DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
INSERT INTO "teams" VALUES('team-4','Payments','',1,1792972800.0,1792972800.0);
INSERT INTO "teams" VALUES('team-9','替代责任团队','',1,1792972800.0,1792972800.0);
CREATE TABLE tool_calls (
    id TEXT PRIMARY KEY,
    tool_grant_id TEXT NOT NULL REFERENCES tool_grants(id),
    request_id TEXT NOT NULL UNIQUE,
    tool_call_id TEXT NOT NULL,
    tool_revision TEXT NOT NULL REFERENCES tool_registrations(tool_revision),
    arguments_sha256 TEXT NOT NULL CHECK (length(arguments_sha256) = 64),
    transport_key_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('admitted', 'fetched', 'failed', 'withheld', 'pending')),
    error_code TEXT, command_ref TEXT REFERENCES connector_commands(id),
    fact_id TEXT UNIQUE, result_bytes INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE tool_grants (
    id TEXT PRIMARY KEY,
    tool_session_id TEXT NOT NULL REFERENCES tool_sessions(id),
    handle_sha256 TEXT NOT NULL UNIQUE CHECK (length(handle_sha256) = 64),
    issuing_input_id TEXT NOT NULL, session_hash TEXT,
    authorizing_binding_ids_json TEXT NOT NULL,
    runtime_epoch TEXT NOT NULL,
    profile_digest TEXT NOT NULL CHECK (length(profile_digest) = 64),
    tool_revisions_json TEXT NOT NULL,
    max_calls INTEGER NOT NULL CHECK (max_calls > 0),
    max_result_bytes INTEGER NOT NULL CHECK (max_result_bytes > 0),
    calls_used INTEGER NOT NULL DEFAULT 0 CHECK (calls_used BETWEEN 0 AND max_calls),
    result_bytes_used INTEGER NOT NULL DEFAULT 0 CHECK (result_bytes_used BETWEEN 0 AND max_result_bytes),
    issued_at REAL NOT NULL, expires_at REAL NOT NULL CHECK (expires_at > issued_at),
    state TEXT NOT NULL CHECK (state IN ('active', 'revoked')),
    revoked_at REAL, revoke_reason TEXT CHECK (revoke_reason IN ('superseded', 'dispatch_rejected',
        'session_revoked', 'principal_revoked', 'admission_revoked', 'runtime_epoch_changed')),
    CHECK ((state = 'revoked') = (revoked_at IS NOT NULL AND revoke_reason IS NOT NULL))
);
CREATE TABLE tool_registrations (
    tool_revision TEXT PRIMARY KEY,
    tool_name TEXT NOT NULL, version INTEGER NOT NULL CHECK (version > 0),
    read_only INTEGER NOT NULL CHECK (read_only = 1),
    adapter TEXT NOT NULL CHECK (adapter IN ('resource_reads.deployment_status')),
    input_schema_json TEXT NOT NULL, output_schema_json TEXT NOT NULL,
    provider_package TEXT NOT NULL,
    max_result_bytes INTEGER NOT NULL CHECK (max_result_bytes BETWEEN 1 AND 65536),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    created_at REAL NOT NULL, UNIQUE (tool_name, version)
);
INSERT INTO "tool_registrations" VALUES('k8s_deployment_status@1','k8s_deployment_status',1,1,'resource_reads.deployment_status','{"type":"object","additionalProperties":false,"properties":{}}','{"$ref":"DshReadFact"}','platform',32768,1,1792972800.0);
CREATE TABLE tool_sessions (
    id TEXT PRIMARY KEY,
    context_kind TEXT NOT NULL CHECK (context_kind IN ('chat', 'investigation')),
    context_id TEXT NOT NULL, native_id TEXT NOT NULL UNIQUE,
    principal_kind TEXT NOT NULL CHECK (principal_kind IN ('user', 'alert')),
    actor_id TEXT NOT NULL,
    alert_investigation_id TEXT CHECK ((principal_kind = 'alert') = (alert_investigation_id IS NOT NULL)),
    deployment_target_id TEXT NOT NULL,
    binding_fingerprint TEXT NOT NULL CHECK (length(binding_fingerprint) = 64),
    created_at REAL NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('active', 'revoked')),
    revoked_at REAL, revoke_reason TEXT CHECK (revoke_reason IN ('context_ended', 'principal_changed', 'scope_changed')),
    CHECK ((state = 'revoked') = (revoked_at IS NOT NULL AND revoke_reason IS NOT NULL)),
    UNIQUE (context_kind, context_id)
);
CREATE TABLE user_roles (
    user_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    PRIMARY KEY (user_id, role_id),
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
    FOREIGN KEY (role_id) REFERENCES roles(id) ON DELETE CASCADE
);
INSERT INTO "user_roles" VALUES('usr-1','viewer');
INSERT INTO "user_roles" VALUES('usr-2','viewer');
INSERT INTO "user_roles" VALUES('usr-3','viewer');
CREATE TABLE user_scopes (
    user_id TEXT NOT NULL,
    scope_type TEXT NOT NULL,
    scope_value TEXT NOT NULL,
    PRIMARY KEY (user_id, scope_type, scope_value),
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);
CREATE TABLE users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    email TEXT,
    department TEXT,
    disabled INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    last_login_at REAL,
    password TEXT,
    auth_source TEXT NOT NULL DEFAULT 'local'
);
INSERT INTO "users" VALUES('usr-1','alice','alice',NULL,NULL,0,1792972800.0,1792972800.0,NULL,NULL,'local');
INSERT INTO "users" VALUES('usr-2','bob','bob',NULL,NULL,0,1792972800.0,1792972800.0,NULL,NULL,'local');
INSERT INTO "users" VALUES('usr-3','admin','admin',NULL,NULL,0,1792972800.0,1792972800.0,NULL,NULL,'local');
CREATE UNIQUE INDEX idx_users_username ON users(username);
CREATE INDEX idx_user_roles_user_id ON user_roles(user_id);
CREATE INDEX idx_role_permissions_role_id_permission ON role_permissions(role_id, permission);
CREATE INDEX idx_user_scopes_user_id_type_value ON user_scopes(user_id, scope_type, scope_value);
CREATE INDEX idx_ldap_group_mappings_group_dn ON ldap_group_mappings(group_dn);
CREATE INDEX sessions_by_expiry ON sessions(expires_at);
CREATE UNIQUE INDEX role_binding_identity
            ON role_bindings(user_id, role, scope_type, IFNULL(scope_id, ''));
CREATE INDEX admin_audit_recent ON admin_audit(created_at DESC);
CREATE UNIQUE INDEX incidents_active_correlation
    ON incidents(correlation_key) WHERE status = 'active' AND correlation_key IS NOT NULL;
CREATE INDEX incidents_visible_by_team ON incidents(team_id, status, updated_at DESC);
CREATE UNIQUE INDEX investigations_one_active
    ON investigations(incident_id)
    WHERE status IN ('queued', 'running', 'paused', 'human_led');
CREATE INDEX alert_signals_by_incident ON alert_signals(incident_id, created_at, id);
CREATE INDEX alert_signals_latest_fingerprint ON alert_signals(cluster_id, fingerprint, created_at DESC);
CREATE UNIQUE INDEX recovery_observations_one_active
    ON recovery_observations(incident_id) WHERE cancelled_at IS NULL AND resolved_at IS NULL;
CREATE INDEX recovery_observations_latest ON recovery_observations(incident_id, observed_at DESC, id DESC);
CREATE INDEX diagnosis_requests_due ON diagnosis_requests(status, next_attempt_at, created_at);
CREATE INDEX investigation_events_replay ON investigation_events(investigation_id, event_id);
CREATE INDEX evidence_steps_by_investigation
            ON evidence_steps(investigation_id, sequence);
CREATE INDEX incident_report_drafts_by_incident
    ON incident_report_drafts(incident_id, source_revision DESC);
CREATE INDEX incident_report_publications_by_incident
    ON incident_report_publications(incident_id, version DESC);
CREATE TRIGGER incident_report_publications_no_update
BEFORE UPDATE ON incident_report_publications
BEGIN SELECT RAISE(ABORT, 'published Incident Reports are immutable'); END;
CREATE TRIGGER incident_report_publications_no_delete
BEFORE DELETE ON incident_report_publications
BEGIN SELECT RAISE(ABORT, 'published Incident Reports are immutable'); END;
CREATE INDEX notification_requests_handoff
ON notification_requests(status, next_attempt_at, created_at);
CREATE INDEX change_requests_by_incident ON change_requests(incident_id, created_at, id);
CREATE INDEX change_request_events_by_request ON change_request_events(change_request_id, event_id);
CREATE UNIQUE INDEX connector_candidate_credential
    ON connector_enrollments(candidate_credential_hash) WHERE candidate_credential_hash IS NOT NULL;
CREATE INDEX kubernetes_change_authorities_by_user
    ON kubernetes_change_authorities(user_id, active, environment);
CREATE INDEX kubernetes_change_executions_by_status
    ON kubernetes_change_executions(connector_id, cluster_id, status, created_at, id);
CREATE INDEX kubernetes_change_execution_steps_by_status
    ON kubernetes_change_execution_steps(execution_id, direction, status, ordinal);
CREATE INDEX secure_inputs_cleanup ON secure_inputs(cleanup_after) WHERE ciphertext IS NOT NULL;
CREATE INDEX secure_input_active_holds
    ON secure_input_revision_holds(secure_input_id) WHERE released_at IS NULL;
CREATE INDEX recommended_actions_by_investigation
            ON recommended_actions(investigation_id, version, id);
CREATE INDEX connector_commands_poll
    ON connector_commands(connector_id, cluster_id, status, lease_expires_at, created_at);
CREATE INDEX kubernetes_change_validations_by_command
    ON kubernetes_change_validations(command_id) WHERE command_id IS NOT NULL;
CREATE INDEX kubernetes_change_reconciliations_by_command
    ON kubernetes_change_reconciliations(observation_command_id);
CREATE INDEX kubernetes_change_reconciliations_by_state
    ON kubernetes_change_reconciliations(state, updated_at);
CREATE INDEX chat_sessions_owner ON chat_sessions(owner_id, updated_at DESC);
CREATE INDEX chat_sessions_expiry ON chat_sessions(expires_at);
CREATE INDEX chat_events_session ON chat_events(session_id, event_id);
CREATE INDEX chat_handoffs_incident ON chat_handoffs(incident_id, created_at, id);
CREATE INDEX mcp_integrations_by_enabled ON mcp_integrations(enabled, verification_state);
CREATE INDEX skills_by_active_version ON skills(active_version, created_at);
CREATE INDEX chat_session_mutations_session ON chat_session_mutations(owner_id, session_id, created_at DESC);
CREATE INDEX dsh_plugins_by_name ON dsh_plugins(name);
CREATE TRIGGER chat_engine_immutable BEFORE UPDATE OF engine ON chat_sessions
    WHEN NEW.engine != OLD.engine BEGIN SELECT RAISE(ABORT, 'immutable Chat engine'); END;
CREATE TRIGGER investigation_route_immutable BEFORE UPDATE OF routing_version ON diagnosis_requests
    WHEN NEW.routing_version != OLD.routing_version
    BEGIN SELECT RAISE(ABORT, 'immutable Investigation route'); END;
CREATE UNIQUE INDEX dsh_investigation_reservation
    ON dsh_investigation_inputs(investigation_id) WHERE admission='reserved';
CREATE TRIGGER dsh_investigation_route_immutable
BEFORE UPDATE OF start_policy,request_id,native_id,ingress_verified ON dsh_investigations
WHEN NEW.start_policy IS NOT OLD.start_policy OR NEW.request_id IS NOT OLD.request_id
    OR NEW.native_id IS NOT OLD.native_id OR NEW.ingress_verified IS NOT OLD.ingress_verified
BEGIN SELECT RAISE(ABORT, 'immutable dsh Investigation route'); END;
CREATE INDEX chat_handoff_attachments_investigation
    ON chat_handoff_attachments(investigation_id, created_at, source_attachment_id);
CREATE INDEX chat_handoff_attachments_blob ON chat_handoff_attachments(sha256);
CREATE TRIGGER change_planning_route_immutable BEFORE UPDATE OF planning_engine ON change_requests
WHEN NEW.planning_engine != OLD.planning_engine
BEGIN SELECT RAISE(ABORT,'immutable Change Request planning route'); END;
CREATE UNIQUE INDEX dsh_change_planning_one_pending
    ON dsh_change_planning_inputs(change_request_id) WHERE settled=0;
CREATE TRIGGER tool_registrations_frozen BEFORE UPDATE OF tool_revision, tool_name, version,
    read_only, adapter, input_schema_json, output_schema_json, provider_package, max_result_bytes, created_at
    ON tool_registrations BEGIN SELECT RAISE(ABORT, 'immutable tool registration'); END;
CREATE TRIGGER tool_registrations_no_delete BEFORE DELETE ON tool_registrations
    BEGIN SELECT RAISE(ABORT, 'retained tool registration'); END;
CREATE TRIGGER tool_sessions_frozen BEFORE UPDATE OF context_kind, context_id, native_id,
    principal_kind, actor_id, alert_investigation_id, deployment_target_id, binding_fingerprint, created_at
    ON tool_sessions BEGIN SELECT RAISE(ABORT, 'immutable tool session binding'); END;
CREATE TRIGGER tool_sessions_no_revive BEFORE UPDATE OF state ON tool_sessions
    WHEN OLD.state = 'revoked' BEGIN SELECT RAISE(ABORT, 'revoked tool session'); END;
CREATE TRIGGER tool_sessions_revocation_frozen BEFORE UPDATE OF revoked_at, revoke_reason ON tool_sessions
    WHEN OLD.state = 'revoked' BEGIN SELECT RAISE(ABORT, 'immutable tool session revocation'); END;
CREATE TRIGGER tool_sessions_no_delete BEFORE DELETE ON tool_sessions
    BEGIN SELECT RAISE(ABORT, 'retained tool session'); END;
CREATE UNIQUE INDEX tool_grants_one_active ON tool_grants(tool_session_id) WHERE state = 'active';
CREATE TRIGGER tool_grants_frozen BEFORE UPDATE OF id, tool_session_id, handle_sha256,
    issuing_input_id, session_hash, authorizing_binding_ids_json, runtime_epoch, profile_digest,
    tool_revisions_json, max_calls, max_result_bytes, issued_at, expires_at ON tool_grants
    BEGIN SELECT RAISE(ABORT, 'immutable tool grant'); END;
CREATE TRIGGER tool_grants_no_revive BEFORE UPDATE OF state ON tool_grants
    WHEN OLD.state = 'revoked' BEGIN SELECT RAISE(ABORT, 'revoked tool grant'); END;
CREATE TRIGGER tool_grants_revocation_frozen BEFORE UPDATE OF revoked_at, revoke_reason ON tool_grants
    WHEN OLD.state = 'revoked' BEGIN SELECT RAISE(ABORT, 'immutable tool grant revocation'); END;
CREATE TRIGGER tool_grants_no_delete BEFORE DELETE ON tool_grants
    BEGIN SELECT RAISE(ABORT, 'retained tool grant'); END;
CREATE INDEX tool_calls_by_grant ON tool_calls(tool_grant_id, created_at);
CREATE TRIGGER tool_calls_frozen BEFORE UPDATE OF tool_grant_id, request_id, tool_call_id,
    tool_revision, arguments_sha256, transport_key_id, created_at ON tool_calls
    BEGIN SELECT RAISE(ABORT, 'immutable tool call binding'); END;
CREATE TRIGGER tool_calls_terminal BEFORE UPDATE ON tool_calls
    WHEN OLD.state IN ('fetched', 'failed', 'withheld')
    BEGIN SELECT RAISE(ABORT, 'immutable terminal tool call'); END;
CREATE TRIGGER tool_calls_no_delete BEFORE DELETE ON tool_calls
    BEGIN SELECT RAISE(ABORT, 'retained tool call'); END;
CREATE INDEX chat_messages_session ON chat_messages(session_id, created_at, id);
CREATE INDEX chat_messages_parent ON chat_messages(session_id, parent_id, role, position);
CREATE INDEX chat_branch_operations_session ON chat_branch_operations(owner_id, session_id, created_at DESC);
CREATE INDEX dsh_chat_inputs_recent ON dsh_chat_inputs(chat_id, created_at DESC);
CREATE UNIQUE INDEX dsh_chat_input_reservation ON dsh_chat_inputs(chat_id) WHERE admission='reserved';
CREATE INDEX chat_attachments_session ON chat_attachments(owner_id,session_id,created_at,id);
CREATE INDEX chat_attachments_search ON chat_attachments(owner_id,filename);
CREATE TRIGGER chat_attachment_gc_delete AFTER DELETE ON chat_attachments
WHEN OLD.sha256 IS NOT NULL BEGIN
    INSERT OR IGNORE INTO chat_attachment_gc(sha256,queued_at) VALUES (OLD.sha256,strftime('%s','now'));
END;
CREATE TRIGGER chat_attachment_gc_replace AFTER UPDATE OF sha256 ON chat_attachments
WHEN OLD.sha256 IS NOT NULL AND OLD.sha256 <> NEW.sha256 BEGIN
    INSERT OR IGNORE INTO chat_attachment_gc(sha256,queued_at) VALUES (OLD.sha256,strftime('%s','now'));
END;
CREATE TRIGGER chat_attachment_native_binding BEFORE UPDATE OF input_id ON chat_attachments
BEGIN
    SELECT CASE WHEN NEW.input_id IS NOT NULL AND (NEW.message_id IS NOT NULL OR NOT EXISTS (
        SELECT 1 FROM dsh_chat_inputs WHERE input_id=NEW.input_id AND chat_id=NEW.session_id
    )) THEN RAISE(ABORT, 'invalid native attachment binding') END;
    SELECT CASE WHEN OLD.input_id IS NOT NULL AND NEW.input_id IS NOT OLD.input_id
        THEN RAISE(ABORT, 'immutable native attachment binding') END;
END;
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('admin_audit',34);
INSERT INTO "sqlite_sequence" VALUES('chat_events',2);
COMMIT;
