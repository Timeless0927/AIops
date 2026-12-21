"""Tool Access's transaction-local registration and frozen Provider policy."""
import json
import re

from aiops.contracts.dsh import canonical_json, validate
from aiops.contracts.dsh_tool_proxy import ERRORS, TOOL_ERROR_GAPS, MAX_GRANT_RESULT_BYTES
from .tool_registry import ToolRegistry, ToolRegistryError

WRITER_GATED_TOOLS = frozenset({"get_service_topology@1"})
OBSERVABILITY_TOOLS = frozenset({"query_metrics@1", "query_logs@1", "query_logs@2"})


def observation_source(tool_revision):
    """Return the source kind only for an explicitly supported tool revision."""
    if tool_revision not in OBSERVABILITY_TOOLS:
        return None
    return "prometheus" if tool_revision == "query_metrics@1" else "loki"


class ToolAccessError(ValueError):
    def __init__(self, code: str, *, gap=None, reason=None, diagnostic=None):
        self.gap = gap if gap in TOOL_ERROR_GAPS else None
        self.diagnostic = diagnostic
        self.reason = reason
        self.code = code
        self.status, self.message = ERRORS[code]
        super().__init__(self.message)


class ToolProviderPolicy:
    def __init__(self, *, adapters, mcp):
        self._builtin_adapters, self._mcp = adapters, mcp

    @staticmethod
    def normalize(name, version=None):
        if not isinstance(name, str):
            raise ToolAccessError("tool_not_allowed")
        match = re.fullmatch(r"([a-z][a-z0-9_]{0,63})(?:@([1-9][0-9]*))?", name)
        if match is None or (version is not None and (type(version) is not int or version <= 0)):
            raise ToolAccessError("tool_not_allowed")
        try:
            embedded = int(match[2]) if match[2] else None
        except ValueError:
            raise ToolAccessError("tool_not_allowed") from None
        if version is not None and embedded is not None and version != embedded:
            raise ToolAccessError("tool_not_allowed")
        resolved = version if version is not None else embedded
        # A retained bare Topology key still identifies a closed writer capability.
        if match[1] == "get_service_topology" and resolved is None:
            resolved = 1
        if resolved is None:
            raise ToolAccessError("tool_not_allowed")
        key = f"{match[1]}@{resolved}"
        if key in WRITER_GATED_TOOLS:
            raise ToolAccessError("tool_not_allowed", reason="writer_not_ready")
        if (match[1] in {"query_metrics", "query_logs"} and observation_source(key) is None
                or match[1] == "get_service_topology" and resolved != 1):
            raise ToolAccessError("tool_not_allowed")
        return key

    @classmethod
    def manifest(cls, values):
        if not isinstance(values, (list, tuple)) or not values:
            raise ToolAccessError("tool_not_allowed")
        result = [cls.normalize(value) for value in values]
        if len(set(result)) != len(result):
            raise ToolAccessError("tool_not_allowed")
        return result

    @classmethod
    def call_gate(cls, call, grant):
        key = cls.normalize(call["tool"], call["tool_version"])
        if grant is not None:
            try:
                cls.manifest(json.loads(grant["tool_revisions_json"]))
            except (ValueError, TypeError) as exc:
                if isinstance(exc, ToolAccessError):
                    raise
                raise ToolAccessError("tool_not_allowed") from None
        return key

    @staticmethod
    def is_observation(registration):
        return registration["tool_revision"] in OBSERVABILITY_TOOLS

    @staticmethod
    def grant_bytes(registrations, generic_limit):
        if any(item["tool_revision"] in OBSERVABILITY_TOOLS for item in registrations):
            return 160 * 1024 if generic_limit == MAX_GRANT_RESULT_BYTES else min(160 * 1024, generic_limit)
        return generic_limit

    @staticmethod
    def registration_in(conn, revision):
        try:
            row = ToolRegistry.get_in(conn, revision)
        except ToolRegistryError:
            raise ToolAccessError("tool_not_allowed") from None
        if row["state"] != "enabled":
            raise ToolAccessError("tool_not_allowed")
        if revision in OBSERVABILITY_TOOLS and (row["provider_kind"] != "mcp" or row["risk"] != "read"
                or row["provider_ref"].get("capability") != row["tool_id"]):
            raise ToolAccessError("tool_not_allowed")
        return row

    @staticmethod
    def registration_scope(registration, scope):
        if registration["risk"] != "read" or scope.resource_type_revision not in registration["resource_types"]:
            raise ToolAccessError("tool_not_allowed")

    def adapter(self, registration):
        ref = registration["provider_ref"]
        if (not isinstance(ref, dict) or set(ref) != {"adapter", "adapter_version"}
                or not isinstance(ref["adapter"], str) or type(ref["adapter_version"]) is not int):
            raise ToolAccessError("tool_not_allowed")
        adapter = self._builtin_adapters.get((ref["adapter"], ref["adapter_version"]))
        if adapter is None or registration["risk"] != adapter.risk:
            raise ToolAccessError("tool_not_allowed")
        return adapter

    @staticmethod
    def target(scope):
        return {"resource_type": scope.resource_type_revision, "identity": scope.identity}

    def binding_in(self, conn, stage, registration, scope, *, frozen=None, source_check=None,
                   purpose="read", request_id=None, context_digest=None, now=None, actor_id="system:tool-access"):
        if registration["provider_kind"] == "builtin":
            package = self.adapter(registration).provider_package
            if package != "platform" and not any(package == item["name"] + "@" + item["version"]
                                                 for item in stage.admission_snapshot["plugins"]):
                raise ToolAccessError("admission_revoked")
            return None
        ref = registration["provider_ref"]
        options = {}
        if ref["capability"] in {"query_metrics", "query_logs"}:
            options = dict(source_check=source_check, purpose=purpose, request_id=request_id,
                           context_digest=context_digest, now=now, actor_id=actor_id)
        binding = (self._mcp.provider_bindings_in(conn, target=self.target(scope), **(
                       {**options, "source_check": {ref["capability"]: source_check}} if options else {})).get(ref["capability"])
                   if frozen is None else frozen.get(registration["tool_revision"]))
        if (binding is None or binding.get("capability") != ref["capability"]
                or binding.get("capability_version") != ref["capability_version"]):
            raise ToolAccessError("integration_unavailable")
        denial = self._mcp.binding_denial_in(conn, binding, target=self.target(scope), **options)
        if denial:
            if ref['capability'] in {'query_metrics','query_logs'}:
                raise ToolAccessError('integration_unavailable' if denial == 'verification_changed' else denial,
                                      gap='integration_scope_unverified')
            raise ToolAccessError(denial)
        return binding

    def observation_bindings_in(self, conn, scope, registration, *, frozen=None, source_check=None,
                                purpose="read", request_id=None, context_digest=None, now=None,
                                actor_id="system:tool-access", local_identity=False):
        """Freeze/revalidate the ownership dependency together with the requested source."""
        if not self.is_observation(registration):
            return {}
        if local_identity:
            from .mcp_registry import MCPRegistryError
            try:
                bindings, _ = self._mcp.observation_material_in(conn, frozen,
                    capability=registration['tool_id'], target=self.target(scope), now=now)
            except MCPRegistryError as exc:
                raise ToolAccessError(exc.code, gap='integration_scope_unverified') from None
            return {registration['tool_revision']: bindings[registration['tool_id']]}
        binding = self.binding_in(conn, None, registration, scope, frozen=frozen, source_check=source_check,
            purpose=purpose, request_id=request_id, context_digest=context_digest, now=now, actor_id=actor_id)
        return {registration["tool_revision"]: binding}

    @staticmethod
    def observation_result(scope, registration, fact, bindings):
        try:
            validate("DshObservabilityToolFact", fact)
        except (ValueError, TypeError, RecursionError):
            raise ToolAccessError("integration_unavailable", gap="invalid_response") from None
        maximum = (12 if registration["tool_id"] == "query_metrics" else 24) * 1024
        if len(canonical_json(fact)) > min(maximum, registration["max_result_bytes"]):
            raise ToolAccessError("integration_unavailable", gap="output_truncated")
        binding = bindings[registration["tool_revision"]]
        if fact["source"] != {key: binding[key] for key in (
                "integration_id", "integration_revision", "capability_version")}:
            raise ToolAccessError("integration_changed")
        expected = "prometheus.metric.v1" if registration["tool_id"] == "query_metrics" else "loki.logs.v1"
        if (fact["query_type"] != expected or fact["deployment_target_id"] != scope.deployment_target_id
                or fact["binding_fingerprint"] != scope.binding_fingerprint or any(
                    fact["scope"][key] != value for key, value in {
                        "cluster_id": scope.cluster_id, "namespace": scope.namespace,
                        "deployment": scope.workload_name}.items())):
            raise ToolAccessError("scope_changed")
