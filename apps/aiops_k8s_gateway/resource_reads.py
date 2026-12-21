"""Bounded resource reads and validated Deployment status facts."""

from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timezone
from typing import Any

from aiops.contracts.dsh import QUERY_TYPE, DshContractError, canonical_json, validate
from aiops.contracts.governed_action import validate as validate_governed
from aiops.contracts.governed_action import action_hash, validate_frozen_action
from aiops.k8s.tool_contract import TOOL_DEFINITIONS
from aiops.domain.identity import IdentityError

from .chat_content_safety import contains_sensitive, redact
from .connector_commands import ConnectorCommandError, ConnectorCommands
from .gateway_db import GatewayDatabase
from .resource_catalog import ResourceCatalog
from .k8s_tool_facts import (
    K8sProjectionError, deployment_scope_parameters, project_deployment_scope, validate_tool_arguments,
)
from .resource_authorization import AuthorizedReadScope, ResourceAuthorization, ResourceReadError


class ResourceSnapshotChanged(ResourceReadError):
    """Catalog name drift is call-local, unlike an authorization binding drift."""

    def __init__(self, *, verified_anchor=None):
        self.verified_anchor = verified_anchor
        super().__init__("scope_changed", "Resource read snapshot changed")


class ResourceReads:
    def __init__(
        self, database: GatewayDatabase, authorization: ResourceAuthorization,
        commands: ConnectorCommands, *,
        clock: Callable[[], float] = time.time,
        fact_id: Callable[[], str] = lambda: f"fact-{uuid.uuid4().hex}",
        wait_for_result: Callable[[str], dict[str, Any]] | None = None,
        acquisition_sink=None,
    ) -> None:
        self._database, self._authorization = database, authorization
        self._commands = commands
        self._clock, self._fact_id = clock, fact_id
        self._wait_for_result = wait_for_result or self._wait
        self._acquisition_sink = acquisition_sink

    def read_deployment_status(
        self, authorized_scope: AuthorizedReadScope, request_id: str, *,
        pre_queue_in: Callable[[sqlite3.Connection], str | None] | None = None,
        record_command_in: Callable[[sqlite3.Connection, str], None] | None = None,
        evidence_context=None, record_fact_in=None,
    ) -> dict[str, Any]:
        return self.read_k8s(
            authorized_scope, request_id, "deployment_status",
            pre_queue_in=pre_queue_in, record_command_in=record_command_in,
            evidence_context=evidence_context, record_fact_in=record_fact_in,
        )

    def read_k8s(
        self, authorized_scope: AuthorizedReadScope, request_id: str, query: str, *,
        tool: str | None = None, arguments: dict | None = None,
        pre_queue_in: Callable[[sqlite3.Connection], str | None] | None = None,
        record_command_in: Callable[[sqlite3.Connection, str], None] | None = None,
        evidence_context=None, record_fact_in=None,
    ) -> dict[str, Any]:
        return self._read_k8s(
            authorized_scope, request_id, query, tool=tool, arguments=arguments,
            pre_queue_in=pre_queue_in, record_command_in=record_command_in,
            evidence_context=evidence_context, record_fact_in=record_fact_in,
        )

    def read_action_preflight(
        self, authorized_scope: AuthorizedReadScope, request_id: str, *,
        pre_queue_in: Callable[[sqlite3.Connection], str | None] | None = None,
        record_command_in: Callable[[sqlite3.Connection, str], None] | None = None,
        evidence_context=None, record_fact_in=None,
    ) -> dict[str, Any]:
        """Read a GovernedPreflightFact; action eligibility belongs to Actions."""
        return self._read_k8s(
            authorized_scope, request_id, "deployment_status", preflight=True,
            pre_queue_in=pre_queue_in, record_command_in=record_command_in,
            evidence_context=evidence_context, record_fact_in=record_fact_in,
        )

    def read_restart_outcome(self, execution, *, authorized_scope: AuthorizedReadScope, request_id: str):
        """Observe a frozen restart through the current human's read authority.

        The read Command is durable provenance for an observation, never proof
        that the mutation stopped or that this executor caused the effect.
        """
        frozen = validate_frozen_action(execution['frozen_action_json'])
        scope = authorized_scope
        if (execution['id'] != frozen['execution_id'] or execution['action_hash'] != action_hash(frozen)
                or execution['target_id'] != scope.deployment_target_id
                or frozen['target']['target_id'] != scope.deployment_target_id
                or frozen['target']['identity'] != scope.identity
                or frozen['binding_fingerprint'] != scope.binding_fingerprint):
            raise ResourceReadError('scope_changed', 'Restart observation scope changed')
        fact = self._read_k8s(scope, request_id, 'deployment_status', restart_execution_id=execution['id'])
        return {'execution_id': execution['id'], 'command_id': execution['command_id'],
                'action_hash': execution['action_hash'], 'target_id': scope.deployment_target_id,
                'binding_fingerprint': fact['binding_fingerprint'], 'observed_at': fact['observed_at'],
                **fact['data'], 'fact_refs': [fact['command_ref']], 'gaps': []}

    def _read_k8s(
        self, authorized_scope: AuthorizedReadScope, request_id: str, query: str, *,
        tool: str | None = None, arguments: dict | None = None,
        pre_queue_in=None, record_command_in=None, evidence_context=None, record_fact_in=None,
        preflight: bool = False,
        restart_execution_id: str | None = None,
    ) -> dict[str, Any]:
        scope = authorized_scope
        command_id: str | None = None
        acquisition = None
        try:
            if evidence_context is not None:
                if self._acquisition_sink is None:
                    raise ResourceReadError("context_inactive", "Investigation evidence sink is unavailable")
                with self._database.connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    acquisition = self._acquisition_sink.start_in(conn, context_kind="investigation",
                        context_id=evidence_context["investigation_id"], input_id=evidence_context["input_id"],
                        attempt_id=("preflight:" if preflight else "prefetch:")+request_id,
                        tool_revision="k8s.deployment_preflight@1" if preflight else "k8s.deployment_status@1", source="k8s",
                        now=self._clock(), scope=scope,
                        purpose="读取 Deployment 动作前置事实" if preflight else "读取精确绑定的 Deployment 状态")
                if query != "deployment_status":
                    raise ResourceReadError("invalid_request", "Investigation prefetch requires Deployment status")
            if query not in {"deployment_status", "deployment_scope"} or (
                    query == "deployment_status" and (tool is not None or arguments is not None)):
                raise ResourceReadError("invalid_request", "Invalid Kubernetes query")
            if query == "deployment_scope":
                arguments = validate_tool_arguments(tool, arguments)
            with self._database.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                scope = self._authorization.revalidate_in(conn, scope)
                if scope.resource_type_revision != "k8s.deployment@1" or any(
                        value is None for value in (
                            scope.cluster_id, scope.namespace, scope.workload_name)):
                    raise ResourceReadError("resource_type_unsupported", "Deployment adapter requires k8s.deployment@1")
                self._authorization.require_connector_in(conn, scope)
                denied = pre_queue_in(conn) if pre_queue_in is not None else None
                if denied is None:
                    if preflight and pre_queue_in is not None:
                        scope = self._authorization.revalidate_in(conn, scope)
                        self._authorization.require_connector_in(conn, scope)
                    parameters = ({"resource_kind": "deployments", "name": scope.workload_name, "output": "json"}
                                  if query == "deployment_status" else deployment_scope_parameters(
                                      tool, arguments, name=scope.workload_name,
                                      service_name=ResourceCatalog.service_name_in(conn, scope.deployment_target_id)))
                    queued_command_id = self._commands.queue_read_in(
                        conn, cluster_id=scope.cluster_id, namespace=scope.namespace,
                        action="get_resource", parameters=parameters, actor_id=scope.actor_id, reason=QUERY_TYPE, request_id=request_id,
                    )
                    if preflight and acquisition is not None:
                        self._acquisition_sink.record_command_in(conn, acquisition, command_ref=queued_command_id)
                    if record_command_in is not None:
                        record_command_in(conn, queued_command_id)
                        if preflight:
                            scope = self._authorization.revalidate_in(conn, scope)
                            self._authorization.require_connector_in(conn, scope)
                    self._authorization.audit_authorized_in(conn, scope, request_id, "resource_read_queue", "queued", queued_command_id)
            if denied is not None:
                raise ResourceReadError(denied, "Resource read was denied before queueing")
            # Only a committed Command is a durable error/audit reference.
            command_id = queued_command_id
            command = self._wait_for_result(command_id)
            value = _read_result(command, command_id)
            if restart_execution_id is not None:
                try:
                    data = _restart_outcome(value, scope=scope, execution_id=restart_execution_id)
                except (ValueError, TypeError, KeyError, RecursionError, AttributeError) as exc:
                    raise ResourceReadError('resource_read_failed', 'Invalid restart observation') from exc
                fact = {'command_ref': command_id, 'binding_fingerprint': scope.binding_fingerprint,
                        'observed_at': datetime.fromtimestamp(self._clock(), UTC).isoformat().replace('+00:00', 'Z'),
                        'data': data}
            elif preflight:
                try:
                    fact = _action_preflight_fact(
                        value, scope=scope, fact_id=self._fact_id(), command_id=command_id,
                        observed_at=datetime.fromtimestamp(self._clock(), timezone.utc).isoformat().replace("+00:00", "Z"),
                    )
                except (ValueError, TypeError, RecursionError) as exc:
                    raise ResourceReadError("resource_read_failed", "Invalid Deployment preflight fact") from exc
            elif query == "deployment_scope":
                projected = project_deployment_scope(
                    value, namespace=scope.namespace, parameters=parameters, tool=tool, arguments=arguments,
                    redact=redact, contains_sensitive=contains_sensitive,
                )
                fact = validate("DshProviderResult", {"target_id": scope.deployment_target_id,
                    "observed_at": datetime.fromtimestamp(self._clock(), timezone.utc).isoformat().replace("+00:00", "Z"),
                    **projected})
                if len(canonical_json(fact)) > TOOL_DEFINITIONS[tool]["max_result_bytes"]:
                    raise K8sProjectionError("output_truncated")
            else:
                try:
                    data = deployment_status_fact(value, namespace=scope.namespace, name=scope.workload_name)
                except (ValueError, TypeError, RecursionError) as exc:
                    raise ResourceReadError("resource_read_failed", "Invalid Deployment response") from exc
                fact = {
                    "fact_id": self._fact_id(), "query_type": QUERY_TYPE,
                    "deployment_target_id": scope.deployment_target_id,
                    "observed_at": datetime.fromtimestamp(self._clock(), timezone.utc).isoformat().replace("+00:00", "Z"),
                    "binding_fingerprint": scope.binding_fingerprint, "command_ref": command_id, "data": data,
                }
                try:
                    validate("DshReadFact", fact)
                except DshContractError as exc:
                    raise ResourceReadError("resource_read_failed", "Invalid Deployment fact") from exc
            with self._database.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                scope = self._authorization.revalidate_in(conn, scope)
                self._authorization.require_connector_in(conn, scope)
                if query == "deployment_scope" and not self.scope_snapshot_matches_in(conn, scope, command_id):
                    raise ResourceSnapshotChanged(verified_anchor=fact["anchor"])
                if record_fact_in is not None and not preflight:
                    record_fact_in(conn, fact)
                if acquisition is not None:
                    self._acquisition_sink.finish_in(conn, acquisition, now=self._clock(), fact=fact,
                                                     command_or_call_ref=command_id)
                if preflight:
                    if record_fact_in is not None:
                        record_fact_in(conn, fact)
                    self._authorization.revalidate_in(conn, scope)
                    self._authorization.require_connector_in(conn, scope)
                self._authorization.audit_authorized_in(conn, scope, request_id, "resource_read_deliver", "succeeded", command_id)
            return fact
        except (ConnectorCommandError, IdentityError, ResourceReadError, K8sProjectionError) as exc:
            if isinstance(exc, K8sProjectionError):
                error = ResourceReadError(exc.code, "Kubernetes tool read could not be verified")
                error.gap = exc.gap
                exc = error
            elif query == "deployment_scope" and isinstance(exc, ResourceReadError) and exc.code == "resource_read_failed":
                exc.code = "connector_read_failed"
                exc.gap = getattr(exc, "gap", "invalid_response")
            pending_preflight = (preflight and command_id is not None
                and self._commands.get(command_id)["status"] in {"queued", "leased", "started"})
            if acquisition is not None and not pending_preflight:
                with self._database.connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    self._acquisition_sink.fail_in(conn, acquisition, now=self._clock(), reason=exc.code,
                        command_or_call_ref=command_id, skipped=exc.code in {"resource_type_unsupported", "tool_not_allowed"})
            error = self._read_error(scope, request_id, command_id, exc)
            if query == "deployment_scope":
                raise error from None
            if error is exc:
                raise
            raise error from exc

    @staticmethod
    def scope_snapshot_matches_in(conn: sqlite3.Connection, scope: AuthorizedReadScope, command_id: str) -> bool:
        """Compare this read's frozen Catalog name on the caller's transaction."""
        row = conn.execute(
            "SELECT cluster_id,namespace,action,parameters_json FROM connector_commands WHERE id=?", (command_id,),
        ).fetchone()
        if (row is None or row["action"] != "get_resource" or row["cluster_id"] != scope.cluster_id
                or row["namespace"] != scope.namespace):
            return False
        try:
            parameters = json.loads(row["parameters_json"])
            if parameters.get("resource_kind") != "deployment_scope" or parameters.get("name") != scope.workload_name:
                return False
            # Pod-only reads do not depend on a Service binding. Events do,
            # including unresolved -> resolved changes while waiting.
            if set(parameters["include"]) == {"pods", "replicasets"}:
                return True
            return parameters.get("service_name") == ResourceCatalog.service_name_in(conn, scope.deployment_target_id)
        except (ValueError, TypeError, KeyError):
            return False

    def _read_error(
        self, scope: AuthorizedReadScope, request_id: str, command_id: str | None,
        exc: ConnectorCommandError | IdentityError | ResourceReadError,
    ) -> ResourceReadError:
        if isinstance(exc, ResourceReadError):
            error = exc
            error.command_ref = command_id
            if command_id is not None and error.code in {"resource_read_failed", "connector_read_failed"}:
                error.pending = self._commands.get(command_id)["status"] in {"queued", "leased", "started"}
        else:
            error = ResourceReadError("cluster_not_ready", "Connector is unavailable or not read-verified")
        self._authorization.audit_denial(scope._session or scope.actor_id, scope.deployment_target_id, request_id, error.code, command_id)
        return error

    def _wait(self, command_id: str) -> dict[str, Any]:
        deadline = time.monotonic() + 15
        while True:
            command = self._commands.get(command_id)
            if command["status"] in {"succeeded", "failed", "rejected", "unknown_outcome"}:
                return command
            if time.monotonic() >= deadline:
                raise ResourceReadError("resource_read_failed", "Deployment status read timed out")
            time.sleep(0.05)


def _read_result(command: dict[str, Any], command_id: str) -> Any:
    """Parse only a complete successful Command; preserve strict S1 semantics."""
    if not isinstance(command, dict):
        raise ResourceReadError("resource_read_failed", "Invalid Command response")
    result = command.get("result")
    if (command.get("id") != command_id or command.get("status") != "succeeded"
            or not isinstance(result, dict) or result.get("truncated") is not False
            or type(result.get("exit_code")) is not int or result["exit_code"] != 0
            or result.get("status") != "succeeded"):
        error = ResourceReadError("resource_read_failed", "Deployment status read failed")
        known_gaps = {"subread_failed", "output_truncated", "too_many_objects", "deployment_absent",
                      "selector_unsupported", "service_unresolved", "service_selector_mismatch", "pod_not_in_scope"}
        error.gap = "invalid_response"
        if command.get("id") == command_id and isinstance(result, dict):
            if result.get("truncated") is True:
                error.gap = "output_truncated"
            elif isinstance(result.get("error_code"), str) and result["error_code"] in known_gaps:
                error.gap = result["error_code"]
        raise error
    stdout = result.get("stdout")
    if not isinstance(stdout, str):
        raise ResourceReadError("resource_read_failed", "Invalid Deployment response")
    try:
        size = len(stdout.encode())
    except UnicodeError:
        raise ResourceReadError("resource_read_failed", "Invalid Deployment response") from None
    if size > 1024 * 1024:
        error = ResourceReadError("resource_read_failed", "Invalid Deployment response")
        error.gap = "output_truncated"
        raise error
    try:
        return json.loads(stdout)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ResourceReadError("resource_read_failed", "Invalid Deployment response") from exc


def _action_preflight_fact(value: object, *, scope: AuthorizedReadScope, fact_id: str,
                           command_id: str, observed_at: str) -> dict[str, Any]:
    """Project only explicit live fields; never infer defaults or action eligibility."""
    if not isinstance(value, dict) or value.get("apiVersion") != "apps/v1" or value.get("kind") != "Deployment":
        raise ValueError("Expected Deployment")
    metadata, spec, status = (value.get(key) for key in ("metadata", "spec", "status"))
    if not all(isinstance(part, dict) for part in (metadata, spec, status)):
        raise ValueError("Incomplete Deployment preflight")
    if (metadata.get("namespace") != scope.namespace or metadata.get("name") != scope.workload_name
            or scope.workload_kind != "Deployment"):
        raise ValueError("Deployment identity mismatch")
    data = {"uid": metadata.get("uid"), "resource_version": metadata.get("resourceVersion"),
            "generation": metadata.get("generation"), "observed_generation": status.get("observedGeneration"),
            "paused": spec.get("paused"), "desired_replicas": spec.get("replicas")}
    for source, target in (("updatedReplicas", "updated_replicas"), ("readyReplicas", "ready_replicas"),
                           ("availableReplicas", "available_replicas"), ("unavailableReplicas", "unavailable_replicas")):
        data[target] = status.get(source)
    if any(isinstance(data[key], str) and contains_sensitive(data[key]) for key in ("uid", "resource_version")):
        raise ValueError("Invalid Deployment metadata")
    return validate_governed("GovernedPreflightFact", {
        "schema": "governed_preflight_fact.v1", "fact_id": fact_id, "command_ref": command_id,
        "target_id": scope.deployment_target_id, "resource_type_revision": scope.resource_type_revision,
        "identity": dict(scope.identity), "environment": scope.environment,
        "binding_fingerprint": scope.binding_fingerprint, "observed_at": observed_at, "gaps": [], "data": data,
    })


def deployment_status_fact(value: object, *, namespace: str, name: str) -> dict[str, Any]:
    """Project one exact Deployment; never include its spec or arbitrary keys."""
    if not isinstance(value, dict) or value.get("apiVersion") != "apps/v1" or value.get("kind") != "Deployment":
        raise ValueError("Expected Deployment")
    metadata, status = value.get("metadata"), value.get("status", {})
    if not isinstance(metadata, dict) or not isinstance(status, dict):
        raise ValueError("Invalid Deployment")
    if metadata.get("namespace") != namespace or metadata.get("name") != name:
        raise ValueError("Deployment identity mismatch")
    uid, version = metadata.get("uid"), metadata.get("resourceVersion")
    if any(not isinstance(item, str) or not 1 <= len(item) <= 256 or contains_sensitive(item) for item in (uid, version)):
        raise ValueError("Invalid Deployment metadata")
    output = {"uid": uid, "resource_version": version, "generation": _count(metadata.get("generation"))}
    if "creationTimestamp" in metadata:
        output["created_at"] = metadata["creationTimestamp"]
    for source, target in (
        ("observedGeneration", "observed_generation"), ("replicas", "replicas"),
        ("updatedReplicas", "updated_replicas"), ("readyReplicas", "ready_replicas"),
        ("availableReplicas", "available_replicas"), ("unavailableReplicas", "unavailable_replicas"),
    ):
        output[target] = _count(status.get(source))
    conditions = status.get("conditions", [])
    if not isinstance(conditions, list) or len(conditions) > 10:
        raise ValueError("Invalid conditions")
    output["conditions"] = []
    for raw in conditions:
        if not isinstance(raw, dict) or raw.get("status") not in {"True", "False", "Unknown"}:
            raise ValueError("Invalid condition")
        condition = {key: _safe_text(raw.get(key, "")) for key in ("type", "reason", "message")}
        condition.update(status=raw["status"], last_transition_time=raw.get("lastTransitionTime"))
        output["conditions"].append(condition)
    validate("DshDeploymentStatus", output)
    return output


def _count(value: object) -> int | None:
    if value is not None and (type(value) is not int or value < 0):
        raise ValueError("Invalid replica count")
    return value


def _restart_outcome(value, *, scope, execution_id):
    status = deployment_status_fact(value, namespace=scope.namespace, name=scope.workload_name)
    spec = value['spec']
    desired = _count(spec['replicas'])
    counts = [status[key] for key in ('generation', 'observed_generation', 'replicas', 'updated_replicas',
                                    'ready_replicas', 'available_replicas', 'unavailable_replicas')]
    if desired is None or any(item is None for item in counts) or scope.workload_kind != 'Deployment':
        raise ValueError('Incomplete rollout observation')
    annotations = spec['template']['metadata'].get('annotations', {})
    if not isinstance(annotations, dict):
        raise TypeError('Invalid restart annotation')
    annotation = annotations.get('aiops.dev/restart-request-id')
    if annotation is not None and not isinstance(annotation, str):
        raise TypeError('Invalid restart annotation')
    generation, observed, replicas, updated, ready, available, unavailable = counts
    return {'uid': status['uid'], 'annotation': execution_id if annotation == execution_id else None,
            'rollout_settled': desired >= 1 and observed >= generation
                and replicas == updated == ready == available == desired and unavailable == 0
                and value['metadata'].get('deletionTimestamp') is None}


def _safe_text(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("Invalid condition text")
    if contains_sensitive(value):
        return "[REDACTED]"
    text = re.sub(r"[\x00-\x1f\x7f]", " ", redact(value))
    if len(text) > 256:
        raise ValueError("Condition text exceeds limit")
    return text
