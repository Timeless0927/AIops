"""Tool Access's registration selection and bounded grant projection."""
import re
from copy import deepcopy

from aiops.contracts.dsh import DshContractError, MAX_MESSAGE_INPUT_BYTES, canonical_json, validate
from aiops.contracts.dsh_tool_proxy import (
    MAX_GRANT_TOOLS, MAX_GRANT_SKILLS, MAX_SKILL_CONTENT_BYTES,
    MAX_SKILL_DESCRIPTION_BYTES, MAX_TOOL_DESCRIPTION_BYTES,
)
from .tool_registry import ToolRegistry
from .tool_provider_policy import ToolProviderPolicy


class ManifestError(ValueError):
    pass


def _snapshot_binding(candidate, capability):
    binding = {key: candidate[key] for key in ("integration_id", "integration_revision",
                                               "verification_id", "verification_digest")}
    binding.update(capability=capability, capability_version=candidate["version"])
    for key in ("mcp_endpoint_digest", "mcp_method", "mcp_path", "ownership_source"):
        if key in candidate:
            binding[key] = deepcopy(candidate[key])
    return binding


def select_in(conn, *, scope, snapshot):
    registrations, bindings = [], {}
    for item in ToolRegistry.list_in(conn):
        if (item["state"] != "enabled" or item["risk"] != "read"
                or scope.resource_type_revision not in item["resource_types"]):
            continue
        # Global writer/revision gates precede local unavailable-source pruning.
        ToolProviderPolicy.normalize(item["tool_revision"])
        if item["provider_kind"] == "mcp":
            ref = item["provider_ref"]
            candidate = snapshot.get(ref["capability"]) if isinstance(snapshot, dict) else None
            if candidate is None or candidate.get("version") != ref["capability_version"]:
                continue
            bindings[item["tool_revision"]] = _snapshot_binding(candidate, ref["capability"])
        registrations.append(item)
    # Logs freezes its own ownership_source; no top-level replacement is resolved
    # and no hidden dependency becomes another tool/Skill authorization.
    return registrations, bindings


def bounded_grant(value, *, runtime_input=None):
    tool_names = [item["name"] for item in value["tools"]]
    if len(set(tool_names)) != len(tool_names):
        raise ManifestError("tool_name_collision")
    if len(value["tools"]) > MAX_GRANT_TOOLS:
        raise ManifestError("tool_count_exceeded")
    if len(value["skills"]) > MAX_GRANT_SKILLS:
        raise ManifestError("skill_count_exceeded")
    for item in value["tools"]:
        if len(item["description"].encode("utf-8")) > MAX_TOOL_DESCRIPTION_BYTES:
            raise ManifestError("tool_description_bytes_exceeded")
    skill_names = [item["name"] for item in value["skills"]]
    if len(set(skill_names)) != len(skill_names):
        raise ManifestError("skill_name_collision")
    for item in value["skills"]:
        if len(item["name"]) > 100:
            raise ManifestError("skill_name_length_exceeded")
        if not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", item["name"]):
            raise ManifestError("skill_name_invalid")
        if len(item["description"].encode("utf-8")) > MAX_SKILL_DESCRIPTION_BYTES:
            raise ManifestError("skill_description_bytes_exceeded")
        if len(item["content"].encode("utf-8")) > MAX_SKILL_CONTENT_BYTES:
            raise ManifestError("skill_content_bytes_exceeded")
    if runtime_input is not None and len(canonical_json({**runtime_input, "tool_grant": value})) > MAX_MESSAGE_INPUT_BYTES:
        raise ManifestError("grant_transport_bytes_exceeded")
    try:
        return validate("DshToolGrant", value)
    except DshContractError as exc:
        raise ManifestError("grant_dto_invalid: " + str(exc)) from exc
