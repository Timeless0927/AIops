"""Synthetic Kubernetes objects for shared scope and Connector read tests."""


def resource(kind, name, *, owner=None, revision=None, ready=False, started="2026-10-30T00:00:00Z"):
    value = {
        "apiVersion": "apps/v1" if kind in {"Deployment", "ReplicaSet"} else "v1",
        "kind": kind,
        "metadata": {"name": name, "namespace": "shop", "uid": f"uid-{name}", "labels": {"app": "checkout"}},
    }
    if owner:
        value["metadata"]["ownerReferences"] = [{"uid": f"uid-{owner}", "controller": True}]
    if revision is not None:
        value["metadata"]["annotations"] = {"deployment.kubernetes.io/revision": str(revision)}
    if kind == "Deployment":
        value["spec"] = {"selector": {"matchLabels": {"app": "checkout"}},
                         "template": {"metadata": {"labels": {"app": "checkout", "tier": "api"}}}}
    elif kind == "Service":
        value["spec"] = {"selector": {"app": "checkout"}}
    elif kind == "Pod":
        value["status"] = {"startTime": started, "conditions": [{"type": "Ready", "status": "True" if ready else "False"}]}
    return value


def workload():
    return (
        resource("Deployment", "checkout"),
        [resource("ReplicaSet", "checkout-rs", owner="checkout", revision=2)],
        [resource("Pod", "checkout-pod", owner="checkout-rs")],
        resource("Service", "checkout-service"),
    )
