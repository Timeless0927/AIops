"""Approved ResourceTypes must fit generic Provider wire boundaries."""

import copy

import jsonschema
import pytest

from aiops.contracts.dsh import DshContractError, SCHEMAS, validate
from apps.aiops_k8s_gateway.resource_types import ResourceTypeError, ResourceTypes
from dsh_gateway_fixtures import gateway_state
from dsh_tool_contract_fixtures import tool_fact
from test_gateway_resource_type_registration import enable, specification


def provider_request(registration, identity):
    return {"request_id": "1" * 32, "tool": "netdev_interfaces", "tool_version": 1,
            "target": {"target_id": "device-1", "resource_type": registration["type_revision"],
                       "identity": identity}, "arguments": {},
            "limits": {"max_result_bytes": 65536, "deadline": "2026-10-31T00:00:12Z"}}


@pytest.mark.parametrize("type_id,version,device,explicit_maximum", [
    ("synthetic.net-device", 1, "switch", False),
    ("Synthetic.netdevice", 1, "switch", False),
    ("S" + "x" * 199, 2147483647, "switch", False),
    ("synthetic.longidentity", 1, "x" * 201, False),
    ("synthetic.longidentity", 1, "设" * 4096, False),
    ("synthetic.longidentity", 1, "设" * 4096, True),
], ids=["hyphen", "uppercase", "max-type-id-and-version", "identity-201",
        "identity-default-4096", "identity-declared-4096"])
def test_enabled_resource_revision_and_identity_cross_provider_boundary(
        tmp_path, type_id, version, device, explicit_maximum):
    registry = ResourceTypes(gateway_state(tmp_path).database)
    spec = specification()
    spec.update(type_id=type_id, version=version)
    if explicit_maximum:
        spec["identity_schema"]["properties"]["device"]["maxLength"] = 4096
    registration = enable(registry, spec)  # public register -> approved -> enabled
    assert registration["state"] == "enabled"
    identity = registry.validate_identity(registration, {"device": device, "site": "east"})
    request = provider_request(registration, identity)
    fact = {**tool_fact(), "resource_type": registration["type_revision"]}
    for name, value in (("DshToolFact", fact), ("DshProviderRequest", request)):
        assert validate(name, value) == value
        jsonschema.Draft202012Validator(SCHEMAS[name]).validate(value)
    assert request["target"]["identity"] == {"device": device, "site": "east"}
    assert request["target"]["resource_type"] == f"{type_id}@{version}"


@pytest.mark.parametrize("type_id,version", [
    ("s" * 201, 1), ("1device", 1), ("synthetic/device", 1), ("device@other", 1),
    ("device", 0), ("device", 2147483648),
])
def test_invalid_resource_revision_is_rejected_by_owner_and_wire(tmp_path, type_id, version):
    registry = ResourceTypes(gateway_state(tmp_path).database)
    spec = specification()
    spec.update(type_id=type_id, version=version)
    with pytest.raises(ResourceTypeError):
        enable(registry, spec)
    revision = f"{type_id}@{version}"
    request = provider_request({"type_revision": revision}, {"device": "switch", "site": "east"})
    for name, value in (("DshProviderRequest", request),
                        ("DshToolFact", {**tool_fact(), "resource_type": revision})):
        with pytest.raises(DshContractError):
            validate(name, value)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.Draft202012Validator(SCHEMAS[name]).validate(value)


@pytest.mark.parametrize("device", ["x" * 4097, "", None, 1])
def test_out_of_bounds_or_non_string_identity_is_rejected_by_owner_and_wire(tmp_path, device):
    registry = ResourceTypes(gateway_state(tmp_path).database)
    registration = enable(registry)
    identity = {"device": device, "site": "east"}
    with pytest.raises(ResourceTypeError):
        registry.validate_identity(registration, identity)
    value = provider_request(registration, identity)
    with pytest.raises(DshContractError):
        validate("DshProviderRequest", value)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.Draft202012Validator(SCHEMAS["DshProviderRequest"]).validate(value)


def test_resource_revision_fix_keeps_tool_name_rules():
    request = provider_request({"type_revision": "synthetic.netdevice@1"}, {"device": "switch"})
    for tool in ("Synthetic_tool", "synthetic-tool", "s" * 65):
        with pytest.raises(DshContractError):
            validate("DshProviderRequest", {**request, "tool": tool})
    for revision in ("Synthetic_tool@1", "synthetic-tool@1"):
        fact = copy.deepcopy(tool_fact())
        fact["tool_revision"] = revision
        with pytest.raises(DshContractError):
            validate("DshToolFact", fact)
