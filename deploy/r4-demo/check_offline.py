"""Validate only the R4 artifacts; no product imports, sockets, DB or file writes."""

import contextlib
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch


def guard(event, args):
    if event.startswith("socket.") or event == "sqlite3.connect":
        raise RuntimeError("offline check forbids network/DB")
    if event == "open":
        mode, flags = args[1:3]
        if (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
            isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)
        ):
            raise RuntimeError("offline check forbids file writes")


sys.addaudithook(guard)
root = Path(__file__).resolve().parent
assert sys.argv[1:] in ([], ["--stdlib"]), "use --stdlib for only changed client checks"


def yaml_documents(path):
    # macOS bundled Ruby/Psych parses local YAML; no dependency installation.
    result = subprocess.run(
        ["/usr/bin/ruby", "-ryaml", "-rjson", "-e",
         "puts JSON.generate(YAML.load_stream(File.read(ARGV.fetch(0))))", str(path)],
        capture_output=True, text=True, check=True, timeout=10,
    )
    return json.loads(result.stdout)


namespace = yaml_documents(root / "namespace.yaml")
install = yaml_documents(root / "install.yaml")
job = yaml_documents(root / "inject-once.yaml")[0]
assert len(namespace) == 1 and namespace[0]["metadata"]["name"] == "aiops-r4-demo"
assert len(install) == 7 and job["kind"] == "Job"
assert all(o["metadata"]["namespace"] == "aiops-r4-demo" for o in [*install, job])
by_kind = {o["kind"]: o for o in install if o["kind"] != "NetworkPolicy"}
deployment = by_kind["Deployment"]
assert deployment["metadata"]["name"] == "verification-api"
assert deployment["spec"]["replicas"] == 1
assert deployment["spec"]["strategy"]["rollingUpdate"] == {"maxSurge": 1, "maxUnavailable": 0}
service = by_kind["Service"]["spec"]
assert service["type"] == "ClusterIP" and service["publishNotReadyAddresses"] is True
assert not any(k in service for k in ("externalIPs", "loadBalancerIP"))
assert service["selector"] == deployment["spec"]["selector"]["matchLabels"]
assert by_kind["ServiceAccount"]["automountServiceAccountToken"] is False
assert job["spec"]["backoffLimit"] == 0 and job["spec"]["activeDeadlineSeconds"] == 60
assert job["spec"]["completions"] == job["spec"]["parallelism"] == 1
assert job["spec"]["template"]["spec"]["restartPolicy"] == "Never"
app_spec = deployment["spec"]["template"]["spec"]
job_spec = job["spec"]["template"]["spec"]
app_container = app_spec["containers"][0]
job_container = job_spec["containers"][0]
source = yaml_documents(root.parents[1] / "verification/base/workload.yaml")
original = next(o for o in source if o["kind"] == "Deployment")
original_image = original["spec"]["template"]["spec"]["containers"][0]["image"]
assert app_container["image"] == job_container["image"] == original_image
assert "@sha256:" in original_image
for spec in (app_spec, job_spec):
    assert spec["automountServiceAccountToken"] is False
    assert spec["serviceAccountName"] == "verification-api"
    assert not any(spec.get(k) for k in ("volumes", "hostNetwork", "hostPID", "hostIPC"))
    for container in spec["containers"]:
        assert container["resources"] == {
            "requests": {"cpu": "50m", "memory": "64Mi"},
            "limits": {"cpu": "200m", "memory": "128Mi"},
        }
        assert container["securityContext"] == {
            "allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        }
quota = by_kind["ResourceQuota"]["spec"]["hard"]
assert quota == {
    "pods": "3", "count/deployments.apps": "1", "count/jobs.batch": "1",
    "persistentvolumeclaims": "0", "requests.cpu": "150m", "requests.memory": "192Mi",
    "limits.cpu": "600m", "limits.memory": "384Mi",
}
policies = {o["metadata"]["name"]: o["spec"] for o in install if o["kind"] == "NetworkPolicy"}
assert policies["r4-demo-default-deny"] == {
    "podSelector": {}, "policyTypes": ["Ingress", "Egress"], "ingress": [], "egress": [],
}
assert len(policies) == 3
assert job_container["command"] == ["python3", "-I", "-S", "-B", "-c"]
code = compile(job_container["args"][0], "inject-once.yaml:args", "exec")

# Run the actual inline client against transport replies. The reused server/image
# is deliberately not imported or executed. Lost ACK must never send another POST.
run_id = "11111111-1111-4111-8111-111111111111"
metric = lambda value: (200, f'aiops_verification_fault_active{{service="verification-api",run_id=""}} {value}\n'.encode())
ack = (200, json.dumps({"run_id": run_id, "outcome": "activated"}).encode())
normal = [(200, b"live\n"), (200, b"ready\n"), metric(0), ack, (503, b"fault_active\n"), metric(1)]


def scenario(name, replies, expected_calls, expected_posts, succeeds=False, uid=run_id):
    calls = []
    remaining = list(replies)

    class Response:
        def __init__(self, status, body):
            self.status, self.body = status, body

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read(self, size):
            return self.body[:size]

    class Connection:
        def __init__(self, host, port, timeout):
            assert host == "10.0.0.42" and port in (8080, 8081, 9090) and timeout == 3
            self.port = port

        def close(self):
            pass

        def request(self, method, path, body=None, headers=None):
            calls.append((self.port, method, path))
            if method == "POST":
                assert self.port == 8081 and path == "/trigger"
                assert json.loads(body) == {"run_id": run_id}

        def getresponse(self):
            reply = remaining.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return Response(*reply)

    failure = None
    with patch.dict(os.environ, {"VERIFICATION_API_SERVICE_HOST": "10.0.0.42", "RUN_ID": uid}, clear=True):
        with patch.object(http.client, "HTTPConnection", Connection), contextlib.redirect_stdout(io.StringIO()):
            try:
                exec(code, {"__name__": "__main__"})
            except (Exception, SystemExit) as error:
                failure = error
    assert (failure is None) == succeeds, (name, failure)
    assert len(calls) == expected_calls, (name, calls)
    assert sum(method == "POST" for _, method, _ in calls) == expected_posts, (name, calls)
    return name


passed = [] if sys.argv[1:] == ["--stdlib"] else [
    scenario("normal_fault_observed", normal, 6, 1, succeeds=True),
    scenario("baseline_not_ready_no_post", [normal[0], (503, b"fault_active\n")], 2, 0),
    scenario("baseline_metric_active_no_post", normal[:2] + [metric(1)], 3, 0),
    scenario("lost_ack_no_retry", normal[:3] + [TimeoutError("ACK lost")], 4, 1),
    scenario("replayed_ack_rejected", normal[:3] + [(200, json.dumps({"run_id": run_id, "outcome": "replayed"}).encode())], 4, 1),
    scenario("server_error_no_retry", normal[:3] + [(503, b"unavailable")], 4, 1),
    scenario("fault_not_observed_no_retry", normal[:4] + [(200, b"ready\n")], 5, 1),
    scenario("oversized_ack_no_retry", normal[:3] + [(200, b"x" * 1025)], 4, 1),
    scenario("oversized_baseline_no_post", normal[:2] + [(200, b"x" * 1025)], 3, 0),
    scenario("invalid_run_id_no_io", [], 0, 0, uid="../not-a-job-uid"),
]


def stdlib_scenario(name, replies, expected_requests, expected_posts, error_type=None):
    # Keep real HTTPConnection/request/getresponse/close and real HTTPResponse.
    # Only connect's socket transport is replaced; no invented client protocol.
    sockets = []

    class MemorySocket:
        def __init__(self, reply):
            self.reply, self.sent, self.closed = reply, bytearray(), False

        def sendall(self, data):
            self.sent.extend(data)

        def makefile(self, mode):
            assert mode == "rb"
            if isinstance(self.reply, Exception):
                raise self.reply
            status, body = self.reply
            header = f"HTTP/1.1 {status} fixture\r\nContent-Length: {len(body)}\r\nConnection: keep-alive\r\n\r\n"
            return io.BytesIO(header.encode() + body)

        def close(self):
            self.closed = True

    def connect(connection):
        assert connection.host == "10.0.0.42" and connection.timeout == 3
        transport = MemorySocket(replies[len(sockets)])
        sockets.append(transport)
        connection.sock = transport

    failure = None
    with patch.dict(os.environ, {"VERIFICATION_API_SERVICE_HOST": "10.0.0.42", "RUN_ID": run_id}, clear=True):
        with patch.object(http.client.HTTPConnection, "connect", connect), contextlib.redirect_stdout(io.StringIO()):
            try:
                exec(code, {"__name__": "__main__"})
            except (Exception, SystemExit) as error:
                failure = error
    assert (failure is None if error_type is None else isinstance(failure, error_type)), (name, failure)
    assert len(sockets) == expected_requests, (name, len(sockets))
    requests = [bytes(s.sent).split(b"\r\n", 1)[0] for s in sockets]
    assert sum(line.startswith(b"POST ") for line in requests) == expected_posts, (name, requests)
    assert all(s.closed for s in sockets), (name, "connection not closed")
    return name


stdlib_passed = [
    stdlib_scenario("stdlib_normal_closes_all_connections", normal, 6, 1),
    stdlib_scenario("stdlib_lost_ack_closes_without_retry", normal[:3] + [TimeoutError("ACK lost")], 4, 1, TimeoutError),
    stdlib_scenario("stdlib_baseline_reject_closes_without_post", [normal[0], (503, b"fault_active\n")], 2, 0, SystemExit),
]
print(json.dumps({
    "result": "passed", "manifest_objects": 9, "injector_scenarios": passed,
    "stdlib_scenarios": stdlib_passed, "stdlib_python": sys.version.split()[0],
    "actual_network_db_product_imports": 0,
    "sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
               for p in sorted(root.iterdir()) if p.is_file() and p.suffix in (".yaml", ".py")},
}, indent=2))
