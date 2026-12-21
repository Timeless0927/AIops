"""AIOps Gateway V1 process entry point."""

from __future__ import annotations

import argparse
from functools import partial, lru_cache
import json
import math
import os
import secrets
import threading
import time
import uuid
from http import HTTPStatus
from typing import Any
from urllib.parse import urlparse

from aiops.domain.identity import Actor, IdentityConfig, IdentityProvider, SQLiteIdentityStore
from aiops.contracts.alert_sources import AlertSourceError
from apps.service_http import JsonHandler, connectivity_payload, serve

from . import connector_command_governed_schema  # noqa: F401 - Command migration registration
from . import APP_NAME, dsh_plugin_registry_http, mcp_registry_http, skill_registry_http
from . import (
    change_center_http,
    change_request_http,
    chat_http,
    connector_command_http,
    connector_enrollment_http,
    incident_http,
    incident_report_http,
    investigation_event_http,
    kubernetes_change_execution_http,
    kubernetes_phase_approval_http,
    model_provider_http,
    notification_admin_http,
    notification_handoff_http,
    notification_requests,
    platform_status_http,
    resource_catalog_http,
    secure_input_http,
)
from .alertmanager_webhook import handle_http_request as handle_alertmanager_request
from .alert_source_credentials import AlertSourceCredentials
from .alert_source_http import AlertSourceHTTPAdapter
from .alert_sources import AlertSources
from .change_plan_phases import ChangePlanPhases, reconcile_change_notifications
from .change_center import ChangeCenter
from .change_requests import ChangeRequests
from .change_planning_access import ChangePlanningAccess
from .dsh_change_planning import DshChangePlanning, start_change_planning
from .chat_sessions import ChatSessions
from .chat_attachments import ChatAttachments, attachment_scanning
from .chat_handoffs import ChatHandoffs
from .kubernetes_change_authorities import KubernetesChangeAuthorities
from .kubernetes_change_validation import KubernetesChangeValidation
from .kubernetes_phase_approvals import KubernetesPhaseApprovals
from .kubernetes_change_executions import KubernetesChangeExecutions
from .kubernetes_reconciliation import KubernetesReconciliations
from .connector_commands import ConnectorCommands
from .connector_enrollments import ConnectorEnrollments
from .connector_identity import ConnectorIdentity
from .gateway_audit import GatewayAudit
from .observability_runtime import GatewayObservabilityRuntime
from .gateway_db import GatewayDatabase
from .gateway_sessions import GatewaySessions
from .identity_administration import IdentityAdministration
from .identity_http import IdentityHTTPAdapter
from .incident_runtime import incident_service, start_incident_reconciler, user_incident_resolution
from .incident_reports import IncidentReports
from .investigation_events import InvestigationEvents
from .mcp_registry import MCPRegistry
from .observability_reads import ObservabilityReads
from .observability import metrics_body as gateway_metrics_body
from .platform_status import PlatformSetupDecisions, PlatformStatus
from .platform_status_observability import read_status as read_observability_status
from .resource_catalog import ResourceCatalog
from .resource_targets import ResourceTargets
from .resource_types import ResourceTypes
from .resource_types_http import ResourceTypesHTTPAdapter
from .resource_authorization import ResourceAuthorization
from .secure_inputs import SecureInputs
from .dsh_plugin_registry import DSHPluginRegistry
from .dsh_chat import DshChat
from .dsh_chat_http import DshChatHTTPAdapter
from .dsh_profile import DshProfileAdmission
from .dsh_runtime_client import DshRuntimeClient, DshRuntimeError
from .dsh_web_assembly import DshWebConfig, assemble_dsh_web
from .resource_reads import ResourceReads
from .dsh_investigations import DshInvestigations
from .investigation_evidence import InvestigationEvidenceSink
from .investigation_automation_evidence import InvestigationAutomationEvidence
from .dsh_investigation_http import DshInvestigationHTTPAdapter
from .investigation_facts import InvestigationFacts
from .investigation_facts_http import InvestigationFactsHTTPAdapter
from .dsh_investigation_runtime import start_dsh_investigations
from .skill_registry import SkillRegistry
from .tool_access import ToolAccess, ToolLimits
from . import tool_fact_retention_runtime
from .tool_registry import ToolRegistry
from .tool_registry_http import ToolRegistryHTTPAdapter
from .tool_builtin_adapters import BUILTIN_ADAPTERS
from .governed_action_adapters import GOVERNED_ACTION_ADAPTERS
from .remediation_policies import RemediationPolicies
from .governed_actions import GovernedActions
from .governed_action_http import GovernedActionHTTPAdapter
from .remediation_policy_http import RemediationPolicyHTTPAdapter
from .tool_callback_http import enabled as tool_proxy_enabled, start_tool_callback

_DATABASE = GatewayDatabase(GatewayDatabase().db_path)
_CONNECTOR_ENROLLMENTS = ConnectorEnrollments(_DATABASE)
_CONNECTOR_COMMANDS = ConnectorCommands(
    _DATABASE,
    available_connector_in=_CONNECTOR_ENROLLMENTS.require_available_connector_in,
    lease_identity_matches_in=_CONNECTOR_ENROLLMENTS.lease_identity_matches_in,
)
_DSH_PROCESS_EPOCH = uuid.uuid4().hex

_REMEDIATION_POLICIES = RemediationPolicies(
    _DATABASE,
    matching_namespace_ids_in=KubernetesChangeAuthorities(
        _DATABASE, user_active_in=IdentityAdministration.user_active_in,
        enrollments=_CONNECTOR_ENROLLMENTS, catalog=ResourceCatalog(_DATABASE),
    ).matching_namespace_ids_in,
    cluster_environment_in=_CONNECTOR_ENROLLMENTS.cluster_environment_in,
    tool_get_in=ToolRegistry.get_in, type_get_in=ResourceTypes.get_in,
    evidence_readers=BUILTIN_ADAPTERS,
    audit=GatewayAudit(_DATABASE), clock=time.time,
    id_factory=lambda prefix: f"{prefix}-{uuid.uuid4().hex}",
)


def _login_identity(username: str, password: str) -> Actor:
    provider = IdentityProvider(IdentityConfig.load())
    try:
        return provider.login(username, password)
    finally:
        provider.store.close()


def _active_actor(username: str) -> Actor | None:
    store = SQLiteIdentityStore(IdentityConfig.load().store_path)
    try:
        return store.get_actor(username)
    finally:
        store.close()


def _gateway_sessions() -> GatewaySessions:
    return GatewaySessions(
        _DATABASE,
        clock=time.time,
        token_factory=lambda: secrets.token_urlsafe(32),
        active_actor_lookup=_active_actor,
    )


def _gateway_audit() -> GatewayAudit:
    return GatewayAudit(_DATABASE, clock=time.time)


def _identity_administration() -> IdentityAdministration:
    return IdentityAdministration(
        _DATABASE,
        audit_insert=_gateway_audit().insert_in,
        revoke_actor_in=GatewaySessions.revoke_actor_in,
        clock=time.time,
        id_factory=lambda prefix: f"{prefix}-{uuid.uuid4().hex}",
    )


def _identity_http() -> IdentityHTTPAdapter:
    return IdentityHTTPAdapter(
        _gateway_sessions(),
        _identity_administration(),
        _gateway_audit(),
        _login_identity,
        _request_id,
        _error_payload,
    )


def _incident_service():
    return incident_service(_DATABASE)


@lru_cache(maxsize=1)
def _alert_source_http() -> AlertSourceHTTPAdapter:
    audit = _gateway_audit()
    sources = AlertSources(
        _DATABASE,
        credentials=AlertSourceCredentials.from_file(os.getenv("AIOPS_ALERT_SOURCE_CREDENTIALS_FILE")),
        catalog=ResourceCatalog(_DATABASE), connector_identity=ConnectorIdentity(_DATABASE),
        clock=time.time, id_factory=lambda prefix: f"{prefix}-{uuid.uuid4().hex}", audit=audit,
    )
    return AlertSourceHTTPAdapter(
        sources, incident_service(_DATABASE, alert_sources=sources), _identity_http(), audit,
    )


def _change_requests(validation=None, *, planning_access=None, phase_approvals=None):
    access = planning_access or ChangePlanningAccess(
        _incident_service(), _kubernetes_change_authorities(), _secure_inputs(), clock=time.time,
    )
    approvals = phase_approvals or _kubernetes_phase_approvals()
    return ChangeRequests(
        _DATABASE, validation=validation or _kubernetes_change_validation(),
        planning_actions_in=partial(access.allowed_actions_in, expired_retry_eligible=approvals.expired_retry_eligible_in),
    )


def _dsh_change_planning(*, changes=None, access=None, approvals=None):
    access = access or ChangePlanningAccess(
        _incident_service(), _kubernetes_change_authorities(), _secure_inputs(), clock=time.time,
    )
    approvals = approvals or _kubernetes_phase_approvals()
    runtime = None
    try:
        runtime = DshRuntimeClient.from_config(
            base_url=os.getenv("AIOPS_DSH_RUNTIME_URL", ""), key_id=os.getenv("AIOPS_DSH_KEY_ID", ""),
            private_key_path=os.getenv("AIOPS_DSH_SIGNING_KEY_PATH", ""), ca_file=os.getenv("AIOPS_DSH_CA_PATH") or None,
        )
    except DshRuntimeError:
        pass
    return DshChangePlanning(
        _DATABASE, changes or _change_requests(planning_access=access, phase_approvals=approvals), access, runtime,
        DshProfileAdmission(os.getenv("AIOPS_DSH_PROFILE_MANIFEST_PATH", ""), DSHPluginRegistry(_DATABASE)),
        model_status=model_provider_http.read_status, process_epoch=_DSH_PROCESS_EPOCH,
        expired_retry_eligible=approvals.expired_retry_eligible_in,
    )


def _secure_inputs() -> SecureInputs:
    return SecureInputs(
        _DATABASE,
        key_path=os.getenv("AIOPS_CHANGE_ENCRYPTION_KEY_PATH", "/var/run/secrets/aiops-change/key"),
    )


def _kubernetes_change_validation() -> KubernetesChangeValidation:
    return KubernetesChangeValidation(
        commands=_CONNECTOR_COMMANDS, enrollments=_CONNECTOR_ENROLLMENTS,
        secure_inputs=_secure_inputs(),
        availability_recorder=ChangePlanPhases().record_secure_input_unavailable_in,
    )


def _kubernetes_phase_approvals(
    *,
    authorities: KubernetesChangeAuthorities | None = None,
    validation: KubernetesChangeValidation | None = None,
    catalog: ResourceCatalog | None = None,
) -> KubernetesPhaseApprovals:
    validation = validation or _kubernetes_change_validation()
    catalog = catalog or ResourceCatalog(_DATABASE)
    return KubernetesPhaseApprovals(
        _DATABASE,
        enrollments=_CONNECTOR_ENROLLMENTS,
        authorities=authorities or _kubernetes_change_authorities(catalog=catalog),
        phases=ChangePlanPhases(),
        validation=validation,
    )


def _kubernetes_change_authorities(
    *, catalog: ResourceCatalog | None = None,
) -> KubernetesChangeAuthorities:
    return KubernetesChangeAuthorities(
        _DATABASE, user_active_in=IdentityAdministration.user_active_in,
        enrollments=_CONNECTOR_ENROLLMENTS,
        catalog=catalog or ResourceCatalog(_DATABASE),
    )


def _kubernetes_change_executions(
    approvals: KubernetesPhaseApprovals | None = None,
    reconciliations: KubernetesReconciliations | None = None,
) -> KubernetesChangeExecutions:
    resolved_approvals = approvals or _kubernetes_phase_approvals()
    return KubernetesChangeExecutions(
        _DATABASE,
        approvals=resolved_approvals,
        enrollments=_CONNECTOR_ENROLLMENTS,
        commands=_CONNECTOR_COMMANDS,
        secure_inputs=_secure_inputs(),
        reconciliations=reconciliations,
    )


def _kubernetes_reconciliations(
    approvals: KubernetesPhaseApprovals,
) -> KubernetesReconciliations:
    return KubernetesReconciliations(
        _DATABASE, approvals=approvals, commands=_CONNECTOR_COMMANDS,
        secure_inputs=_secure_inputs(),
    )


def _chat_attachments() -> ChatAttachments:
    enabled, scanner = attachment_scanning(os.environ)
    return ChatAttachments(_DATABASE, scanning_enabled=enabled, scanner=scanner)


def _chat_http() -> chat_http.ChatHTTPAdapter:
    attachments = _chat_attachments()
    identity = _identity_http()
    sessions = _gateway_sessions()
    return chat_http.ChatHTTPAdapter(
        chats=ChatSessions(_DATABASE), attachments=attachments,
        handoffs=ChatHandoffs(_DATABASE, native_chat=_dsh_chat(), attachments=attachments),
        actor_view=sessions.actor_view, catalog=ResourceCatalog(_DATABASE), incidents=_incident_service(),
        connector_status=_CONNECTOR_ENROLLMENTS.public_status, request_session=identity.request_session, csrf_valid=identity.csrf_valid, request_id_for=_request_id, error_payload=_error_payload,
    )


def _dsh_chat_http() -> DshChatHTTPAdapter:
    identity = _identity_http()
    return DshChatHTTPAdapter(
        _dsh_chat(), identity.request_session, identity.csrf_valid, _request_id, _error_payload,
    )


@lru_cache(maxsize=1)
def _observability_runtime():
    return GatewayObservabilityRuntime.from_environ(_DATABASE, os.environ)


@lru_cache(maxsize=1)
def _dsh_tool_access():
    registry = DSHPluginRegistry(_DATABASE)
    runtime_health = lambda **budget: DshRuntimeClient.from_config(
        base_url=os.getenv("AIOPS_DSH_RUNTIME_URL", ""), key_id=os.getenv("AIOPS_DSH_KEY_ID", ""),
        private_key_path=os.getenv("AIOPS_DSH_SIGNING_KEY_PATH", ""), ca_file=os.getenv("AIOPS_DSH_CA_PATH") or None,
        timeout=2, **budget,
    ).health(require_ready=False, **budget)
    catalog = ResourceCatalog(_DATABASE)
    authorization = ResourceAuthorization(_DATABASE, catalog, _CONNECTOR_ENROLLMENTS)
    evidence_sink = InvestigationEvidenceSink(DshInvestigations.evidence_context_in)
    reads = ResourceReads(_DATABASE, authorization, _CONNECTOR_COMMANDS, acquisition_sink=evidence_sink)
    mcp = _observability_runtime().registry
    observations = ObservabilityReads(mcp, audit=GatewayAudit(_DATABASE), clock=time.time,
        monotonic=time.monotonic, fact_id=lambda: uuid.uuid4().hex)
    return ToolAccess(_DATABASE, reads,
        registry, DshProfileAdmission(os.getenv("AIOPS_DSH_PROFILE_MANIFEST_PATH", ""), registry).read_manifest,
        runtime_health,
        {"chat": partial(DshChat.check_tool_context_in, chats=ChatSessions(_DATABASE)),
         "investigation": DshInvestigations.check_tool_context_in}, authorization=authorization, chats=ChatSessions(_DATABASE), mcp=mcp, skills=SkillRegistry(_DATABASE), clock=time.time,
        observability_reads=observations, acquisition_sink=evidence_sink,
        monotonic=time.monotonic,
        handle_factory=lambda: secrets.token_urlsafe(32), id_factory=lambda: uuid.uuid4().hex, limits=ToolLimits())


def _dsh_chat() -> DshChat:
    catalog = ResourceCatalog(_DATABASE)
    authorization = ResourceAuthorization(_DATABASE, catalog, _CONNECTOR_ENROLLMENTS)
    reads = ResourceReads(_DATABASE, authorization, _CONNECTOR_COMMANDS,
        acquisition_sink=InvestigationEvidenceSink(DshInvestigations.evidence_context_in))
    runtime = None
    try:
        runtime = DshRuntimeClient.from_config(
            base_url=os.getenv("AIOPS_DSH_RUNTIME_URL", ""), key_id=os.getenv("AIOPS_DSH_KEY_ID", ""),
            private_key_path=os.getenv("AIOPS_DSH_SIGNING_KEY_PATH", ""), ca_file=os.getenv("AIOPS_DSH_CA_PATH") or None,
        )
    except DshRuntimeError:
        pass
    return DshChat(_DATABASE, ChatSessions(_DATABASE), reads,
                runtime, DshProfileAdmission(os.getenv("AIOPS_DSH_PROFILE_MANIFEST_PATH", ""), DSHPluginRegistry(_DATABASE)), authorization=authorization,
                process_epoch=_DSH_PROCESS_EPOCH, model_status=model_provider_http.read_status,
                attachments=_chat_attachments(),
                tool_access=_dsh_tool_access() if tool_proxy_enabled(os.environ) else None)


def _dsh_investigations(*, automatic_investigation_enabled=False) -> DshInvestigations:
    runtime = None
    try:
        runtime = DshRuntimeClient.from_config(
            base_url=os.getenv("AIOPS_DSH_RUNTIME_URL", ""), key_id=os.getenv("AIOPS_DSH_KEY_ID", ""),
            private_key_path=os.getenv("AIOPS_DSH_SIGNING_KEY_PATH", ""), ca_file=os.getenv("AIOPS_DSH_CA_PATH") or None,
        )
    except DshRuntimeError:
        pass
    catalog = ResourceCatalog(_DATABASE)
    authorization = ResourceAuthorization(_DATABASE, catalog, _CONNECTOR_ENROLLMENTS)
    reads = ResourceReads(_DATABASE, authorization, _CONNECTOR_COMMANDS,
        acquisition_sink=InvestigationEvidenceSink(DshInvestigations.evidence_context_in))
    return DshInvestigations(
        _DATABASE, reads,
        runtime, DshProfileAdmission(os.getenv("AIOPS_DSH_PROFILE_MANIFEST_PATH", ""), DSHPluginRegistry(_DATABASE)), authorization=authorization,
        process_epoch=_DSH_PROCESS_EPOCH, model_status=model_provider_http.read_status,
        automatic_investigation_enabled=automatic_investigation_enabled,
        tool_access=_dsh_tool_access() if tool_proxy_enabled(os.environ) else None,
    )


def _governed_actions() -> GovernedActions:
    catalog = ResourceCatalog(_DATABASE)
    authorization = ResourceAuthorization(_DATABASE, catalog, _CONNECTOR_ENROLLMENTS, clock=time.time)
    reads = ResourceReads(_DATABASE, authorization, _CONNECTOR_COMMANDS,
        clock=time.time,
        acquisition_sink=InvestigationEvidenceSink(DshInvestigations.evidence_context_in))
    investigations = _dsh_investigations()
    evidence = InvestigationAutomationEvidence(_DATABASE, investigations=investigations,
        reads=reads, tools=_dsh_tool_access(), authorization=authorization, clock=time.time,
        id_factory=lambda: f"automation-acquisition-{uuid.uuid4().hex}")
    return GovernedActions(_DATABASE,
        authorize_resource_read_in=authorization.authorize_resource_read_in,
        session_is_current_in=GatewaySessions.is_current_in,
        user_active_in=IdentityAdministration.user_active_in, clock=time.time,
        policies=_REMEDIATION_POLICIES, commands=_CONNECTOR_COMMANDS, enrollments=_CONNECTOR_ENROLLMENTS,
        authorities=_kubernetes_change_authorities(catalog=catalog),
        candidate_in=investigations.read_candidate_in, evidence_in=evidence.accepted_evidence_in,
        outcome_reader=reads.read_restart_outcome, id_factory=lambda prefix: f"{prefix}-{uuid.uuid4().hex}")


@lru_cache(maxsize=1)
def _dsh_web_entry():
    return assemble_dsh_web(
        DshWebConfig.from_environ(os.environ), database=_DATABASE,
        identity=_identity_http(), sessions=_gateway_sessions(),
        chat_factory=_dsh_chat, request_id_for=_request_id,
    )


def _request_http_adapters() -> tuple[Any, ...]:
    identity = _identity_http()
    sessions = _gateway_sessions()
    audit = _gateway_audit()
    registry = ToolRegistry(_DATABASE, adapters={**BUILTIN_ADAPTERS, **GOVERNED_ACTION_ADAPTERS}, mcp=MCPRegistry(_DATABASE))
    catalog = ResourceCatalog(_DATABASE)
    incidents = _incident_service()
    validation = _kubernetes_change_validation()
    authorities = _kubernetes_change_authorities(catalog=catalog)
    approvals = _kubernetes_phase_approvals(
        authorities=authorities, validation=validation, catalog=catalog,
    )
    planning_access = ChangePlanningAccess(incidents, authorities, _secure_inputs(), clock=time.time)
    changes = _change_requests(validation, planning_access=planning_access, phase_approvals=approvals)
    planning = _dsh_change_planning(changes=changes, access=planning_access, approvals=approvals)
    reconciliations = _kubernetes_reconciliations(approvals)
    executions = _kubernetes_change_executions(approvals, reconciliations)
    platform_status = PlatformStatus(
        PlatformSetupDecisions(_DATABASE),
        model_status=model_provider_http.read_status,
        notification_status=notification_admin_http.read_status,
        connector_status=_CONNECTOR_ENROLLMENTS.admin_state,
        observability_status=read_observability_status,
    )
    actions = _governed_actions()
    return (
        RemediationPolicyHTTPAdapter(_REMEDIATION_POLICIES, audit, identity.request_session,
            identity.csrf_valid, sessions.is_fresh, _request_id, _error_payload,
            identity.require_admin_session, registry.get),
        GovernedActionHTTPAdapter(actions, identity.request_session, _request_id, _error_payload,
            identity.csrf_valid, sessions.is_fresh, audit),
        identity,
        connector_enrollment_http.ConnectorEnrollmentHTTPAdapter(
            _DATABASE,
            _CONNECTOR_ENROLLMENTS,
            _CONNECTOR_COMMANDS,
            identity.authorize_admin,
            identity.require_fresh_auth,
            identity.request_session,
            audit.denial,
            audit.record,
            _request_id,
            _extract_bearer_token,
            _error_payload,
        ),
        _chat_http(),
        _dsh_chat_http(),
        ToolRegistryHTTPAdapter(registry,
                                audit, identity.require_admin_session, _request_id, _error_payload),
        DshInvestigationHTTPAdapter(_dsh_investigations(), identity.request_session, identity.csrf_valid, _request_id, _error_payload),
        InvestigationFactsHTTPAdapter(InvestigationFacts(_DATABASE, authorization=ResourceAuthorization(
            _DATABASE, catalog, _CONNECTOR_ENROLLMENTS), clock=time.time),
            identity.request_session, _request_id, _error_payload),
        skill_registry_http.SkillRegistryHTTPAdapter(SkillRegistry(_DATABASE), MCPRegistry(_DATABASE), identity.authorize_admin, identity.require_fresh_auth, _request_id, _error_payload, audit.record_failure),
        dsh_plugin_registry_http.DSHPluginRegistryHTTPAdapter(DSHPluginRegistry(_DATABASE), identity.authorize_admin, identity.require_fresh_auth, _request_id, _error_payload),
        mcp_registry_http.MCPRegistryHTTPAdapter(_observability_runtime().registry, identity.authorize_admin, identity.require_fresh_auth, _request_id, _error_payload, audit.record_failure),
        model_provider_http.ModelProviderHTTPAdapter(audit.record, identity.authorize_admin, identity.require_fresh_auth, identity.request_session, _request_id, _error_payload),
        notification_admin_http.NotificationAdminHTTPAdapter(audit.unresolved_request, audit.record, identity.authorize_admin, identity.require_fresh_auth, identity.request_session, _request_id, _error_payload, PlatformSetupDecisions(_DATABASE)),
        platform_status_http.PlatformStatusHTTPAdapter(platform_status, identity.authorize_admin, identity.require_fresh_auth, identity.request_session, _request_id, _error_payload),
        secure_input_http.SecureInputHTTPAdapter(sessions.actor_view, _secure_inputs(), identity.request_session, identity.csrf_valid, _request_id, _error_payload),
        resource_catalog_http.ResourceCatalogHTTPAdapter(sessions.actor_view, audit.record, catalog, ConnectorIdentity(_DATABASE), identity.request_session, incidents.team_ids_for_actor, _CONNECTOR_ENROLLMENTS.public_status, identity.authorize_admin, identity.require_fresh_auth, _request_id, _extract_bearer_token, _error_payload),
        ResourceTypesHTTPAdapter(
            ResourceTypes(_DATABASE), ResourceTargets(_DATABASE, catalog), catalog, sessions, audit,
            identity.request_session, identity.authorize_admin, identity.require_fresh_auth, _request_id, _error_payload,
        ),
        kubernetes_phase_approval_http.KubernetesPhaseApprovalHTTPAdapter(sessions.is_fresh, audit.record, changes, authorities, approvals, identity.authorize_admin, identity.require_fresh_auth, identity.request_session, identity.csrf_valid, _request_id, _error_payload),
        kubernetes_change_execution_http.KubernetesChangeExecutionHTTPAdapter(sessions.is_fresh, changes, approvals, executions, reconciliations, identity.request_session, identity.csrf_valid, _request_id, _error_payload),
        change_request_http.ChangeRequestHTTPAdapter(sessions.actor_view, incidents, changes, planning, approvals, identity.request_session, identity.csrf_valid, _request_id, _error_payload),
        change_center_http.ChangeCenterHTTPAdapter(sessions.actor_view, incidents, ChangeCenter(changes), approvals, identity.request_session, _request_id, _error_payload),
        incident_http.IncidentHTTPAdapter(sessions.actor_view, incidents, changes, approvals,
            identity.request_session, _request_id, _error_payload,
            user_incident_resolution(_DATABASE, authorities=authorities, executions=executions,
                governed_actions=actions, audit=audit, clock=time.time,
                id_factory=lambda prefix: f"{prefix}-{uuid.uuid4().hex}"), identity.csrf_valid, audit),
        incident_report_http.IncidentReportHTTPAdapter(sessions.actor_view, IncidentReports(_DATABASE), incidents, identity.request_session, identity.csrf_valid, _request_id, _error_payload),
    )


def _request_id(handler: JsonHandler) -> str:
    return handler.request_id()


def _error_payload(code: str, message: str, request_id: str) -> dict[str, Any]:
    return {
        "service": APP_NAME,
        "status": "failed",
        "request_id": request_id,
        "error": {"code": code, "message": message},
    }


def _extract_bearer_token(header: str | None) -> str | None:
    if not header:
        return None
    scheme, _, token = header.partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


class GatewayHandler(JsonHandler):
    """Gateway operational and V1 HTTP surface."""

    service_name = APP_NAME

    def _dispatch(self, route_path: str) -> bool:
        if _dsh_web_entry().dispatch(self, route_path):
            return True
        if route_path.startswith(("/api/v1/alert-sources/", "/webhooks/alertmanager/")):
            try:
                adapter = _alert_source_http()
            except AlertSourceError:
                self.write_json(HTTPStatus.SERVICE_UNAVAILABLE, _error_payload(
                    "credential_unavailable", "Alert source configuration unavailable", _request_id(self),
                ))
                return True
            return adapter.dispatch(self, route_path)
        for adapter in _request_http_adapters():
            if isinstance(adapter, mcp_registry_http.MCPRegistryHTTPAdapter):
                runtime = _observability_runtime()
                probes = {p.integration_id: partial(runtime.probe_health, p.integration_id)
                          for p, _client in getattr(runtime, 'routes', ())}
                handled = adapter.dispatch(self, route_path, verification_probes=probes)
            else:
                handled = adapter.dispatch(self, route_path)
            if handled:
                return True
        return False

    def do_GET(self) -> None:  # noqa: N802
        route_path = urlparse(self.path).path
        if self.is_metrics_request():
            self.write_metrics_body(gateway_metrics_body(_DATABASE, handler_type=type(self)))
            return
        if self._dispatch(route_path):
            return
        identity = _identity_http()
        if investigation_event_http.dispatch_get(self, route_path, _gateway_sessions().actor_view, _incident_service(), InvestigationEvents(_DATABASE), identity.request_session, _request_id, _error_payload):
            return
        if route_path == "/healthz":
            self.write_json(HTTPStatus.OK, {"service": APP_NAME, "status": "ok"})
            return
        if route_path == "/readyz":
            self.write_json(
                HTTPStatus.OK,
                {
                    "service": APP_NAME,
                    "status": "ok",
                    "registered_connectors": _CONNECTOR_ENROLLMENTS.online_verified_count(),
                },
            )
            return
        if route_path == "/connectivity/connector":
            connector_url = os.getenv("AIOPS_CONNECTOR_URL", "")
            if not connector_url:
                self.write_json(HTTPStatus.SERVICE_UNAVAILABLE, {"service": APP_NAME, "status": "unavailable", "peer": "connector", "error": "AIOPS_CONNECTOR_URL is not set"})
            else:
                self.write_json(*connectivity_payload(service=APP_NAME, peer_name="connector", peer_url=connector_url))
            return
        self.write_not_found()

    def do_POST(self) -> None:  # noqa: N802
        route_path = urlparse(self.path).path
        if self._dispatch(route_path):
            return
        identity = _identity_http()
        actions = _governed_actions()
        if connector_command_http.dispatch(
            self, route_path, _CONNECTOR_COMMANDS, ConnectorIdentity(_DATABASE),
            identity.authorize_admin, _request_id, _extract_bearer_token, _error_payload,
            _record_connector_command_result,
            _kubernetes_change_executions(),
            governed_dispatcher=actions.dispatch_next,
            governed_start_handler=actions.record_started_in,
            governed_result_handler=actions.record_result_in,
        ):
            return
        if investigation_event_http.dispatch_post(self, route_path, _gateway_sessions().actor_view, _incident_service(), InvestigationEvents(_DATABASE), identity.request_session, identity.csrf_valid, _request_id, _error_payload):
            return
        if route_path == "/webhooks/alertmanager":
            length = int(self.headers.get("Content-Length", "0") or "0")
            status, payload = handle_alertmanager_request(self.rfile.read(length) if length else b"", dict(self.headers), _incident_service())
            self.write_json(status, payload)
            return
        self.write_not_found()

    def do_PATCH(self) -> None:  # noqa: N802
        route_path = urlparse(self.path).path
        if self._dispatch(route_path):
            return
        self.write_not_found()

    def do_PUT(self) -> None:  # noqa: N802
        if not self._dispatch(urlparse(self.path).path):
            self.write_not_found()

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._dispatch(urlparse(self.path).path):
            self.write_not_found()


def _record_connector_command_result(
    conn: Any,
    command_id: str,
    result: dict[str, object],
    now: float,
) -> None:
    _CONNECTOR_ENROLLMENTS.record_verification_result_in(conn, command_id, result, now)
    _change_requests().record_validation_result_in(conn, command_id, result, now)
    _kubernetes_change_executions().record_result_in(conn, command_id, result, now)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AIOps Gateway service")
    parser.add_argument("--host", default=os.getenv("AIOPS_GATEWAY_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("AIOPS_GATEWAY_PORT", "8080")))
    return parser


def _investigation_worker_config():
    automatic = os.getenv("AIOPS_DSH_AUTOMATIC_INVESTIGATION_ENABLED", "false").strip().lower()
    if automatic not in {"true", "false"}:
        raise ValueError("AIOPS_DSH_AUTOMATIC_INVESTIGATION_ENABLED must be true or false")
    raw_ids = os.getenv("AIOPS_DSH_INVESTIGATION_IDS")
    ids = None
    if raw_ids is not None:
        values = json.loads(raw_ids)
        if not isinstance(values, list) or any(
                not isinstance(value, str) or not value or len(value) > 200
                or value != value.strip() or "/" in value for value in values):
            raise ValueError("AIOPS_DSH_INVESTIGATION_IDS must be a JSON array of exact IDs")
        ids = frozenset(values)
    raw_cutoff = os.getenv("AIOPS_DSH_INVESTIGATION_CREATED_AFTER")
    target = os.getenv("AIOPS_DSH_INVESTIGATION_TARGET_ID")
    cutoff = None if raw_cutoff is None else float(raw_cutoff)
    if (cutoff is None) != (target is None) or cutoff is not None and (
            not math.isfinite(cutoff) or not target or target != target.strip() or len(target) > 200):
        raise ValueError("Investigation boundary requires a finite cutoff and exact deployment target")
    return automatic == "true", ids, cutoff, target


def main() -> None:
    args = _build_parser().parse_args()
    _dsh_web_entry()
    automatic, investigation_ids, cutoff, target = _investigation_worker_config()
    start_incident_reconciler(_incident_service(), connector_commands=_CONNECTOR_COMMANDS)
    investigations = _dsh_investigations(automatic_investigation_enabled=True) if automatic else _dsh_investigations()
    start_dsh_investigations(investigations, investigation_ids=investigation_ids,
                             created_after=cutoff, deployment_target_id=target)
    if investigation_ids is None and cutoff is None:
        start_change_planning(_dsh_change_planning())
    notification_requests.start_notification_handoff(
        notification_requests.NotificationOutbox(_DATABASE),
        sender=notification_handoff_http.send_notification_request,
        change_reconciler=lambda: reconcile_change_notifications(_DATABASE),
    )
    retention_stop = threading.Event()
    retention = tool_fact_retention_runtime.start(_dsh_tool_access(), stop_event=retention_stop)
    callback = None
    try:
        _observability_runtime().start(_dsh_tool_access())
        callback = start_tool_callback(os.environ, _dsh_tool_access)
        serve(GatewayHandler, host=args.host, port=args.port)
    finally:
        try:
            retention_stop.set()
            retention.join(timeout=2)
            if callback is not None:
                callback.shutdown()
                callback.server_close()
        finally:
            _observability_runtime().close()


if __name__ == "__main__":
    main()
