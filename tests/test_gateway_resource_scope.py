"""Pure contract tests for generic resource scope matching."""

from __future__ import annotations

import itertools

from apps.aiops_k8s_gateway.resource_scope import entries_cover_scope, entries_cover_target


# Frozen pre-G1-6 valid legacy coverage oracle. Production legacy matchers are deleted.
def legacy_skill_covers(allowed, requested):
    return all(any(entry["cluster_id"] == resource["cluster_id"] and
                   (entry["namespace"] is None or entry["namespace"] == resource["namespace"])
                   for entry in allowed) for resource in requested)


legacy_mcp_covers = legacy_skill_covers


TYPE_KEYS = {"workload.example@1": {"cluster_id", "namespace", "workload_kind", "workload_name"}}
TARGET = {
    "resource_type": "workload.example@1",
    "identity": {
        "cluster_id": "cluster-a",
        "namespace": "payments",
        "workload_kind": "Service",
        "workload_name": "checkout",
    },
}


def entry(**match):
    return {"resource_type": "workload.example@1", "match": match}


def test_entries_cover_target_uses_or_and_explicit_wildcards():
    network_entry = {"resource_type": "network.example@1", "match": {"site": "east", "name": None}}
    keys = {**TYPE_KEYS, "network.example@1": {"site", "name"}}
    assert entries_cover_target(
        [network_entry, entry(cluster_id="cluster-z", namespace=None, workload_kind=None, workload_name=None),
         entry(cluster_id="cluster-a", namespace="payments", workload_kind="Service", workload_name="checkout")],
        TARGET,
        identity_keys=keys,
    )
    assert entries_cover_target(
        [entry(cluster_id="cluster-z", namespace=None, workload_kind=None, workload_name=None), network_entry],
        {"resource_type": "network.example@1", "identity": {"site": "east", "name": "router-1"}},
        identity_keys=keys,
    )
    assert entries_cover_target(
        [entry(cluster_id="cluster-a", namespace=None, workload_kind=None, workload_name=None)],
        TARGET,
        identity_keys=TYPE_KEYS,
    )


def test_entries_cover_target_rejects_missing_unknown_and_invalid_shapes():
    missing_target = {"resource_type": TARGET["resource_type"], "identity": {"cluster_id": "cluster-a"}}
    assert not entries_cover_target([entry(cluster_id="cluster-a", namespace=None, workload_kind=None, workload_name=None)], missing_target,
                                   identity_keys=TYPE_KEYS)
    assert not entries_cover_target([{"resource_type": TARGET["resource_type"], "match": {}}], TARGET, identity_keys=TYPE_KEYS)
    assert not entries_cover_target([entry(cluster_id="cluster-a", namespace=None, workload_kind=None, extra=None)], TARGET,
                                   identity_keys=TYPE_KEYS)
    assert not entries_cover_target([{"resource_type": "workload.example@99", "match": {
        "cluster_id": None, "namespace": None, "workload_kind": None, "workload_name": None,
    }}], TARGET, identity_keys=TYPE_KEYS)
    assert not entries_cover_target([entry(cluster_id="", namespace=None, workload_kind=None, workload_name=None)], TARGET,
                                   identity_keys=TYPE_KEYS)
    assert not entries_cover_target([entry(cluster_id=True, namespace=None, workload_kind=None, workload_name=None)], TARGET,
                                   identity_keys=TYPE_KEYS)


def test_entries_cover_scope_allows_wide_entries_but_never_narrow_entries_for_wide_selectors():
    wide_selector = [entry(cluster_id="cluster-a", namespace=None, workload_kind=None, workload_name=None)]
    narrow_entry = [entry(cluster_id="cluster-a", namespace="payments", workload_kind=None, workload_name=None)]
    wide_entry = [entry(cluster_id="cluster-a", namespace=None, workload_kind=None, workload_name=None)]
    assert not entries_cover_scope(narrow_entry, wide_selector, identity_keys=TYPE_KEYS)
    assert entries_cover_scope(wide_entry, wide_selector, identity_keys=TYPE_KEYS)
    assert entries_cover_scope(narrow_entry, [entry(cluster_id="cluster-a", namespace="payments", workload_kind=None, workload_name=None)],
                              identity_keys=TYPE_KEYS)


def test_entries_cover_scope_rejects_unknown_type_and_selector_fields():
    selectors = [entry(cluster_id="cluster-a", namespace="payments", workload_kind=None, workload_name=None)]
    assert not entries_cover_scope([{"resource_type": "unknown.example@1", "match": {
        "cluster_id": "cluster-a", "namespace": "payments", "workload_kind": None, "workload_name": None,
    }}], selectors, identity_keys=TYPE_KEYS)
    assert not entries_cover_scope([entry(cluster_id="cluster-a", namespace="payments", workload_kind=None, workload_name=None)],
                                  [{"resource_type": "workload.example@1", "match": {"cluster_id": "cluster-a"}}],
                                  identity_keys=TYPE_KEYS)
    assert not entries_cover_scope([], selectors, identity_keys=TYPE_KEYS)


def test_revision_must_be_registered_even_when_identity_keys_match():
    unknown_target = {**TARGET, "resource_type": "unknown.example@99"}
    unknown_entry = {"resource_type": "unknown.example@99", "match": {key: None for key in TARGET["identity"]}}
    assert not entries_cover_target([unknown_entry], unknown_target, identity_keys=TYPE_KEYS)
    assert not entries_cover_scope([unknown_entry], [unknown_entry], identity_keys=TYPE_KEYS)
    assert not entries_cover_target([unknown_entry], unknown_target, identity_keys=set(TARGET["identity"]))
    assert not entries_cover_scope([unknown_entry], [unknown_entry], identity_keys=set(TARGET["identity"]))


def test_legacy_two_key_scope_has_the_same_coverage_set():
    clusters = ("cluster-a", "cluster-b")
    namespaces = (None, "payments", "platform")

    scopes = [[{"cluster_id": cluster, "namespace": namespace} for cluster, namespace in values]
             for values in itertools.combinations_with_replacement(itertools.product(clusters, namespaces), 2)]
    for allowed, requested in itertools.product(scopes, scopes):
        new_allowed = [entry(**item, workload_kind=None, workload_name=None) for item in allowed]
        new_requested = [entry(**item, workload_kind=None, workload_name=None) for item in requested]
        assert (entries_cover_scope(new_allowed, new_requested, identity_keys=TYPE_KEYS)
                == legacy_skill_covers(allowed, requested) == legacy_mcp_covers(allowed, requested))
