"""Readonly Workbench display, bound to the exact published proposal and viewer."""
from __future__ import annotations

from aiops.contracts.dsh import DshContractError, canonical_json
from aiops.domain.identity import AuthSession

from .gateway_sessions import GatewaySessions
from .identity_administration import IdentityAdministration
from .investigation_candidates import InvestigationCandidates
from .resource_authorization import ResourceAuthorization, ResourceReadError
from .resource_catalog import ResourceCatalog
from .tool_display_spec import validate_action_display
from .tool_registry import ToolRegistry, ToolRegistryError, validate_arguments


class RecommendationDisplayError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def project_in(conn, *, investigation_id, actions, viewer_session, now):
    """Project on the caller-owned transaction; never refresh candidates or acquire facts."""
    try:
        if not conn.in_transaction:
            raise RuntimeError("transaction_required")
        if viewer_session is not None and (
            not isinstance(viewer_session, AuthSession)
            or not GatewaySessions.is_current_in(conn, viewer_session, now=now)
            or not IdentityAdministration.user_active_in(conn, viewer_session.actor.actor_id)
        ):
            raise RecommendationDisplayError("unauthorized")
        result = []
        for action in actions:
            display = {"action_display": None, "resource_target": None, "action_constraints": None}
            if viewer_session is not None and action["action_reference"] is not None:
                display.update(_display_in(conn, investigation_id, action, viewer_session, now) or {})
            result.append({**action, **display})
        return result
    except RecommendationDisplayError:
        raise
    except Exception as exc:
        # Persistent corruption and programming errors must not look like absent authority.
        raise RecommendationDisplayError("recommendation_display_failed") from exc


def _display_in(conn, investigation_id, action, viewer, now):
    binding = InvestigationCandidates.proposal_binding_in(
        conn, investigation_id, action["id"], action["version"],
    )
    reference = action["action_reference"]
    if (binding is None or binding["action_hash"] != action["hash"]
            or canonical_json(binding["action_reference"]) != canonical_json(reference)):
        return None
    try:
        original = ResourceAuthorization.authorize_evidence_read_in(
            conn, investigation_id=investigation_id, input_id=binding["input_id"], now=now,
        )
    except ResourceReadError as exc:
        if exc.code in {"unauthorized", "not_found", "context_inactive", "scope_changed",
                        "principal_changed", "untrusted_ingress"}:
            return None
        raise
    try:
        current = ResourceAuthorization.authorize_user_read_in(
            conn, viewer, original.deployment_target_id, now=now,
        )
    except ResourceReadError as exc:
        if exc.code == "not_found":
            return None
        if exc.code == "unauthorized":
            raise RecommendationDisplayError("unauthorized") from exc
        raise
    fields = ("deployment_target_id", "identity", "resource_type_revision", "environment",
              "service_id", "team_id", "binding_fingerprint")
    if any(getattr(original, key) != getattr(current, key) for key in fields):
        return None
    identity = original.identity
    keys = ("cluster_id", "namespace", "workload_kind", "workload_name")
    if (original.resource_type_revision != "k8s.deployment@1" or set(identity) != set(keys)
            or any(not isinstance(identity[key], str) or not identity[key] for key in keys)
            or identity["workload_kind"] != "Deployment"):
        return None
    legacy = ResourceCatalog.read_target_in(conn, original.deployment_target_id)
    target = action["target"]
    pairs = (("deployment_target_id", "deployment_target_id"),
             *((key, key) for key in keys),
             ("resource_binding_id", "binding_id"), ("binding_revision", "binding_revision"))
    if (legacy is None or any(target[left] is None or target[left] != legacy[right] for left, right in pairs)
            or target["deployment_target_id"] != original.deployment_target_id
            or any(target[key] != identity[key] for key in keys)):
        return None
    try:
        registration = ToolRegistry.get_in(conn, reference["action_revision"])
    except ToolRegistryError as exc:
        if exc.code == "tool_not_found":
            return None
        raise
    if registration["state"] != "enabled" or registration["risk"] != "mutate":
        return None
    spec = registration.get("governed_action")
    if spec is None:
        return None
    types = registration["resource_types"]
    if not isinstance(types, list) or not types or any(not isinstance(item, str) for item in types):
        raise ValueError("Invalid registered resource types")
    if original.resource_type_revision not in types:
        return None
    # The existing governed registry accepts only this closed, empty argument schema.
    # Check its stored shape before treating an argument validation error as a mismatch.
    schema = registration["input_schema"]
    if (not isinstance(schema, dict)
            or set(schema) - {"type", "properties", "required", "additionalProperties"}
            or schema.get("type") != "object" or schema.get("properties") != {}
            or schema.get("additionalProperties") is not False or schema.get("required", []) != []
            or registration["input_limits"] not in (None, {})):
        raise ValueError("Invalid registered governed arguments")
    constraints = {"risk": registration["risk"], **{
        key: spec[key] for key in ("reversible", "rollback", "post_check")
    }}
    if (constraints["reversible"] is not False or constraints["rollback"] != "none"
            or constraints["post_check"] != "annotation_and_rollout"):
        raise ValueError("Invalid registered constraints")
    display = validate_action_display(registration["action_display"], schema)
    try:
        validate_arguments(registration, reference["arguments"])
    except DshContractError:
        return None
    return {
        "action_display": display,
        "resource_target": {
            "target_id": original.deployment_target_id, "resource_type": original.resource_type_revision,
            "identity": dict(identity), "environment": original.environment,
            "service_id": original.service_id, "team_id": original.team_id,
            "binding_id": target["resource_binding_id"], "binding_revision": target["binding_revision"],
        },
        "action_constraints": constraints,
    }
