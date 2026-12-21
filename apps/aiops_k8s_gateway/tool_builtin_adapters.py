"""Gateway-owned builtin read adapters and their concrete dispatch table."""

from aiops.contracts.dsh import validate
from .resource_authorization import ResourceReadError
from .resource_reads import ResourceSnapshotChanged
from .tool_provider_results import normalized_anchor
from . import tool_builtin_schema  # noqa: F401 - builtin owner seed migration


class DeploymentStatusAdapter:
    """Adapt frozen tool arguments and transaction hooks to ResourceReads."""

    risk = "read"
    provider_package = "platform"

    def __init__(self, reads):
        self._reads = reads

    def dispatch(self, target, arguments, *, request_id, pre_dispatch_in, record_in):
        if arguments != {}:
            raise ResourceReadError("invalid_request", "Deployment status takes no arguments")
        command_ref = None
        def record_command(conn, command_id):
            nonlocal command_ref
            command_ref = command_id
            record_in(conn, command_id)
        fact = self._reads.read_deployment_status(
            target, request_id, pre_queue_in=pre_dispatch_in, record_command_in=record_command,
        )

        try:
            validate("DshReadFact", fact)
        except (ValueError, TypeError):
            raise ResourceReadError("connector_read_failed", "Invalid builtin result") from None
        if (fact["deployment_target_id"] != target.deployment_target_id
                or fact["binding_fingerprint"] != target.binding_fingerprint
                or fact["command_ref"] != command_ref):
            raise ResourceReadError("scope_changed", "Resource scope changed")
        data = dict(fact["data"])
        metadata = {"uid": data["uid"]}
        if "created_at" in data:
            metadata["creationTimestamp"] = data.pop("created_at")
        return {"target_id": fact["deployment_target_id"], "observed_at": fact["observed_at"],
                "anchor": {"metadata": metadata}, "data": data, "gaps": []}


BUILTIN_ADAPTERS = {("k8s.deployment_status", 1): DeploymentStatusAdapter}


def builtin_adapters(reads):
    """Return only the builtin implementations owned by this Gateway build."""
    return {key: adapter(reads) for key, adapter in BUILTIN_ADAPTERS.items()}


class DeploymentScopeAdapter:
    """Fixed K8s tool: dispatch cannot bypass original-bundle verification."""

    risk = "read"
    provider_package = "platform"

    def __init__(self, reads):
        self._reads = reads

    def dispatch(self, target, arguments, *, request_id, pre_dispatch_in, record_in):
        try:
            return self._reads.read_k8s(
                target, request_id, "deployment_scope", tool=self.tool, arguments=arguments,
                pre_queue_in=pre_dispatch_in, record_command_in=record_in,
            )
        except ResourceSnapshotChanged as exc:
            raise ResourceSnapshotChanged(verified_anchor=normalized_anchor(
                exc.verified_anchor, "metadata.uid")) from None

    def revalidate_delivery_in(self, conn, target, command_ref):
        """Recheck the read snapshot on Tool Access's final delivery transaction."""
        if not self._reads.scope_snapshot_matches_in(conn, target, command_ref):
            raise ResourceSnapshotChanged()


class PodsAdapter(DeploymentScopeAdapter):
    tool = "k8s_pods"


class EventsAdapter(DeploymentScopeAdapter):
    tool = "k8s_events"


class ServiceAdapter(DeploymentScopeAdapter):
    tool = "k8s_service"


BUILTIN_ADAPTERS.update({
    ("k8s.pods", 1): PodsAdapter,
    ("k8s.events", 1): EventsAdapter,
    ("k8s.service", 1): ServiceAdapter,
})
