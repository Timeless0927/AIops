"""Generic wire examples with no Runtime, database or network dependency."""


def tool_fact():
    return {"fact_id": "fact-netdev", "tool_revision": "netdev_interfaces@1",
            "resource_type": "synthetic.netdevice@1", "target_id": "device-1",
            "binding_fingerprint": "b" * 64, "observed_at": "2026-10-31T00:00:00Z",
            "source": {"provider_kind": "mcp", "ref": "integration-1",
                       "integration_revision": "revision-1", "verification_id": "verification-1",
                       "verification_digest": "c" * 64},
            "gaps": ["owner_coverage_limited"],
            "data": {"interfaces": [{"name": "eth0", "status": {"phase": "down"}, "rx_bytes": 42}]}}


def fact_display():
    return {"title": "Interfaces: {data.hostname}", "sections": [{
        "type": "table", "rows": "data.interfaces[]", "max_rows": 200,
        "columns": [{"path": "name", "label": "Interface", "format": "mono"},
                    {"path": "status.phase", "label": "State", "format": "badge"}],
        "severity": [{"when": {"path": "status.phase", "op": "eq", "value": "down"},
                      "level": "critical"}],
    }]}


def skill():
    return {"name": "network-check-v1", "description": "Read interface status",
            "content": "Use netdev_interfaces to inspect the bound device."}
