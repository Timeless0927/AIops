"""Current authorization and metadata for planning, on Gateway-owned transactions."""

from .change_requests import ChangeRequestError
from .gateway_sessions import GatewaySessions
from .identity_administration import IdentityAdministration
from .resource_catalog import ResourceCatalog
from .secure_inputs import SecureInputError
from .kubernetes_change_authorities import KubernetesChangeAuthorityError


class ChangePlanningAccess:
    def __init__(self, incidents, authorities, secure_inputs, *, clock):
        self.incidents, self.authorities, self.secure_inputs, self.clock = incidents, authorities, secure_inputs, clock

    def facts_in(self, conn, *, actor_id, incident_id, desired_outcome, session_hash=None):
        actor = (GatewaySessions.current_actor_hash_in(conn,actor_id,session_hash,now=self.clock())
                 if session_hash is not None else GatewaySessions.actor_for_id_in(conn,actor_id))
        if actor is None or not IdentityAdministration.user_active_in(conn,actor_id):
            raise ChangeRequestError("unauthorized", "Original user session is no longer current")
        view = GatewaySessions.actor_view_in(conn,actor)
        if "manage_investigation" not in view["capabilities"]:
            raise ChangeRequestError("proposal_forbidden", "Planning permission is unavailable")
        teams = None if view["is_platform_administrator"] else self.incidents.team_ids_for_actor_in(conn, actor_id)
        facts = self.incidents.planning_facts_in(conn,incident_id,team_ids=teams,desired_outcome=desired_outcome)
        if facts is None:
            raise ChangeRequestError("not_found", "Incident not found")
        resource = facts["resource"]
        if resource["deployment_target_id"]:
            target = ResourceCatalog.read_target_in(conn,resource["deployment_target_id"])
            if target is None or any(target[key] != resource[name] for key,name in (
                    ("binding_id","resource_binding_id"),("binding_revision","binding_revision"),
                    ("team_id","team_id"),("service_id","service_id"),("cluster_id","cluster_id"),
                    ("namespace","namespace"),("workload_kind","workload_kind"),("workload_name","workload_name"))):
                raise ChangeRequestError("scope_changed", "Resource binding changed")
        self.authorities.authorize_proposal_in(conn,facts,actor_id=actor_id)
        return facts

    def secure_in(self, conn, *, current, actor_id, planning):
        placeholders = self.secure_inputs.planning_placeholders(planning)
        if placeholders and current["actor_id"] != actor_id:
            raise ChangeRequestError("proposal_forbidden", "Secure Input planning requires the original submitter")
        return self.secure_inputs.validate_planning_metadata_in(conn,actor_id=actor_id,value=planning)

    def draft_in(self, conn, *, facts, actor_id, result):
        if result["status"] == "validating" and not self.authorities.authorize_draft_plan_in(
                conn,facts,actor_id=actor_id,plan=result["plan"]):
            raise ChangeRequestError("proposal_forbidden", "Change Authority does not cover all proposed targets")

    def allowed_actions_in(self, conn, *, current, latest, actor_id, expired_retry_eligible):
        if (current["planning_engine"] != "dsh_change_plan_v1" or latest is None or not latest["settled"]
                or latest["error_code"] == "planning_input_too_large"):
            return []
        try:
            facts = self.facts_in(conn, actor_id=actor_id, incident_id=current["incident_id"],
                                  desired_outcome=current["desired_outcome"])
            self.secure_in(conn, current=current, actor_id=actor_id, planning={
                **{key: current[key] for key in ("desired_outcome", "context", "inputs")}, "facts": facts,
            })
        except (ChangeRequestError, SecureInputError, KubernetesChangeAuthorityError):
            return []
        phase, revision = current["phase"], current["revision"]
        if any(phase[key] for key in ("execution_status", "orchestration_status", "reconciliation_status", "availability_status")):
            return []
        if phase["approval_status"] == "expired":
            return ["retry"] if expired_retry_eligible(conn, phase["id"]) else []
        if phase["approval_status"]:
            return []
        if phase["status"] == "needs_input" and revision and revision["status"] == "needs_input" and latest["projected"]:
            return ["input"]
        return ["retry"] if phase["status"] == "planning" else []
