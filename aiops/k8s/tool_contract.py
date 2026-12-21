"""Owned payload schemas and display declarations for builtin read tools.

These declarations do not register tools or dispatch Connector commands.
"""
from copy import deepcopy


def _text(maximum=200, **extra):
    return {"type": "string", "minLength": 1, "maxLength": maximum, **extra}


def _obj(properties, optional=()):
    return {"type": "object", "additionalProperties": False,
            "required": [key for key in properties if key not in optional], "properties": properties}


_DNS_NAME = _text(253, pattern=r"^[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?)*(?![\s\S])")
_LABEL_NAME = r"[A-Za-z0-9](?:[-_.A-Za-z0-9]{0,61}[A-Za-z0-9])?"
_DNS_LABEL = r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?"
_LABEL_KEY = _text(317, pattern=rf"^(?:(?=[^/]{{1,253}}/){_DNS_LABEL}(?:\.{_DNS_LABEL})*/)?{_LABEL_NAME}(?![\s\S])")
_LABEL_VALUE = {"type": "string", "maxLength": 63, "pattern": rf"^(?:{_LABEL_NAME})?(?![\s\S])"}
_COUNT = {"type": "integer", "minimum": 0}
_NULL_COUNT = {"type": ["integer", "null"], "minimum": 0}
_TIME = _text(64, format="date-time", type=["string", "null"])
_NULL_TEXT = _text(253, type=["string", "null"])
_CONDITION = _obj({
    "type": _text(256), "status": {"type": "string", "enum": ["True", "False", "Unknown"]},
    "reason": {"type": "string", "maxLength": 256}, "message": {"type": "string", "maxLength": 256},
    "last_transition_time": _TIME,
})
_STATE = _obj({
    "kind": {"type": "string", "enum": ["waiting", "running", "terminated"]},
    "reason": {"type": "string", "maxLength": 256}, "message": {"type": "string", "maxLength": 256},
    "exit_code": {"type": ["integer", "null"]}, "started_at": _TIME, "finished_at": _TIME,
})
_CONTAINER = _obj({
    "name": _text(253), "image": {"type": "string", "maxLength": 512},
    "ready": {"type": "boolean"}, "restart_count": _COUNT,
    "state": {"oneOf": [_STATE, {"type": "null"}]},
    "last_state": {"oneOf": [_STATE, {"type": "null"}]},
})
SCHEMAS = {
    "DshK8sPodsInput": _obj({
        "pod_name": _DNS_NAME, "only_unready": {"type": "boolean", "description": "默认 false"},
    }, ("pod_name", "only_unready")),
    "DshK8sEventsInput": _obj({
        "object": {"type": "string", "enum": ["deployment", "replicasets", "pods", "service", "all"], "description": "默认 all"},
        "pod_name": _DNS_NAME, "warning_only": {"type": "boolean", "description": "默认 true"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50, "description": "默认 30"},
    }, ("object", "pod_name", "warning_only", "limit")),
    "DshK8sServiceInput": _obj({}),
    "DshK8sPods": _obj({
        "replicasets": {"type": "array", "maxItems": 5, "items": _obj({
            "name": _text(253), "revision": _NULL_COUNT, "replicas": _NULL_COUNT,
            "ready_replicas": _NULL_COUNT, "created_at": _TIME,
        })},
        "pods": {"type": "array", "maxItems": 30, "items": _obj({
            "name": _text(253), "uid": _text(256), "phase": _NULL_TEXT, "ready": {"type": "boolean"},
            "restarts": _COUNT, "node_name": _NULL_TEXT, "started_at": _TIME, "replicaset": _NULL_TEXT,
            "conditions": {"type": "array", "maxItems": 10, "items": _CONDITION},
            "containers": {"type": "array", "maxItems": 100, "items": _CONTAINER},
        })}, "omitted_pods": _COUNT,
    }),
    "DshK8sEvents": _obj({
        "events": {"type": "array", "maxItems": 50, "items": _obj({
            "object_kind": {"type": "string", "enum": ["Deployment", "ReplicaSet", "Pod", "Service"]},
            "object_name": _text(253), "type": _text(32), "reason": {"type": "string", "maxLength": 256},
            "message": {"type": "string", "maxLength": 1024}, "count": _NULL_COUNT,
            "first_timestamp": _TIME, "last_timestamp": _TIME, "source": {"type": "string", "maxLength": 256},
        })}, "event_targets": {"type": "integer", "minimum": 0, "maximum": 8}, "omitted_events": _COUNT,
    }),
    "DshK8sService": _obj({
        "name": _text(253), "uid": _text(256), "type": _text(32), "cluster_ip": _NULL_TEXT,
        "ports": {"type": "array", "maxItems": 100, "items": _obj({
            "name": _NULL_TEXT, "port": {"type": "integer", "minimum": 1, "maximum": 65535},
            "target_port": {"oneOf": [{"type": "integer", "minimum": 1, "maximum": 65535}, _text(253)]},
            "protocol": {"type": "string", "enum": ["TCP", "UDP", "SCTP"]},
        })},
        "selector": {"type": "array", "minItems": 1, "maxItems": 100,
                     "description": "按 key 排序的完整 selector；超限失败，不截断；不用于授权",
                     "items": _obj({"key": _LABEL_KEY, "value": _LABEL_VALUE})},
        "session_affinity": _text(32), "matches_deployment": {"type": "boolean", "const": True},
    }),
}



def _registered_shape(schema):
    """Expose the accepted rc2 subset; bounded payloads stay with the Provider."""
    node = deepcopy(schema)
    if isinstance(node.get("type"), list):
        return {"oneOf": [_registered_shape({**node, "type": kind}) for kind in node["type"]]}
    shape = {key: node[key] for key in ("type", "enum", "const", "required",
             "additionalProperties", "description") if key in node}
    if "properties" in node:
        shape["properties"] = {name: _registered_shape(child) for name, child in node["properties"].items()}
    if "items" in node:
        shape["items"] = _registered_shape(node["items"])
    if "oneOf" in node:
        shape["oneOf"] = [_registered_shape(child) for child in node["oneOf"]]
    return shape


def _field(path, label, format="text"):
    return {"path": path, "label": label, "format": format}


def _table(rows, title, columns, maximum, severity=()):
    return {"type": "table", "title": title, "rows": "data." + rows + "[]",
            "columns": columns, "max_rows": maximum, **({"severity": list(severity)} if severity else {})}


TOOL_DEFINITIONS = {
    "k8s_pods": {
        "input_schema": _registered_shape(SCHEMAS["DshK8sPodsInput"]),
        "input_limits": {"properties": {"pod_name": {key: _DNS_NAME[key] for key in ("pattern", "minLength", "maxLength")}}},
        "output_schema": _registered_shape(SCHEMAS["DshK8sPods"]),
        "max_result_bytes": 24 * 1024,
        "display": {"title": "Pod 与 ReplicaSet", "sections": [
            _table("replicasets", "ReplicaSet", [_field("name", "名称", "mono"),
                _field("revision", "版本", "number"), _field("replicas", "副本", "number"),
                _field("ready_replicas", "就绪副本", "number"), _field("created_at", "创建时间", "timestamp")], 5),
            _table("pods", "Pod", [_field("name", "名称", "mono"), _field("phase", "阶段", "badge"),
                _field("ready", "就绪", "boolean"), _field("restarts", "重启次数", "number"),
                _field("node_name", "节点", "mono"), _field("replicaset", "ReplicaSet", "mono"),
                _field("started_at", "启动时间", "timestamp")], 30,
                [{"when": {"path": "ready", "op": "eq", "value": False}, "level": "warning"}]),
            {"type": "kv", "fields": [_field("data.omitted_pods", "未显示 Pod 数", "number")]},
        ]},
    },
    "k8s_events": {
        "input_schema": _registered_shape(SCHEMAS["DshK8sEventsInput"]),
        "input_limits": {"properties": {
            "pod_name": {key: _DNS_NAME[key] for key in ("pattern", "minLength", "maxLength")},
            "limit": {"minimum": 1, "maximum": 50}}},
        "output_schema": _registered_shape(SCHEMAS["DshK8sEvents"]),
        "max_result_bytes": 16 * 1024,
        "display": {"title": "Kubernetes Event", "sections": [
            _table("events", "Event", [_field("object_kind", "对象类型", "badge"),
                _field("object_name", "对象", "mono"), _field("type", "类型", "badge"),
                _field("reason", "原因"), _field("message", "消息"), _field("count", "次数", "number"),
                _field("last_timestamp", "最后发生时间", "timestamp"), _field("source", "来源")], 50,
                [{"when": {"path": "type", "op": "eq", "value": "Warning"}, "level": "warning"}]),
            {"type": "kv", "fields": [_field("data.event_targets", "查询对象数", "number"),
                _field("data.omitted_events", "未显示 Event 数", "number")]},
        ]},
    },
    "k8s_service": {
        "input_schema": _registered_shape(SCHEMAS["DshK8sServiceInput"]), "input_limits": None,
        "output_schema": _registered_shape(SCHEMAS["DshK8sService"]),
        "max_result_bytes": 8 * 1024,
        "display": {"title": "Service {data.name}", "sections": [
            {"type": "kv", "fields": [_field("data.name", "名称", "mono"),
                _field("data.type", "类型", "badge"), _field("data.cluster_ip", "Cluster IP", "mono"),
                _field("data.session_affinity", "会话亲和性"),
                _field("data.matches_deployment", "匹配 Deployment", "boolean")]},
            _table("ports", "端口", [_field("name", "名称", "mono"), _field("port", "端口", "number"),
                _field("target_port", "目标端口", "text"), _field("protocol", "协议", "badge")], 100),
            _table("selector", "Selector", [_field("key", "键", "mono"), _field("value", "值", "mono")], 100),
        ]},
    },
}


def validate_payload_semantics(name, value):
    """Keep the complete selector deterministic without changing authorization."""
    if name == "DshK8sService":
        keys = [row["key"] for row in value["selector"]]
        if keys != sorted(set(keys)):
            raise ValueError("Selector keys must be unique and sorted")
