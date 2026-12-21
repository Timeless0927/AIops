"""Deterministic local HTTP Provider; no infrastructure credentials or clients."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class SyntheticProvider:
    def __init__(self):
        self.mode = "normal"
        self.path = "/netdev_interfaces"
        self.serial = "synthetic-serial-a"
        self.health_requests = []
        self.calls = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def respond(self, status, value):
                raw = json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                owner.health_requests.append(self.path)
                self.respond(200, {"status": "ok", "capabilities": [
                    {"name": "netdev_interfaces", "version": "v1", "read_only": True,
                     "mutation": False, "path": owner.path},
                    {"name": "netdev_bounce_receipt", "version": "v1", "read_only": True,
                     "mutation": False, "path": "/netdev_bounce_receipt"}]})

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.calls.append({"path": self.path, "body": payload})
                if self.path not in {owner.path, "/netdev_bounce_receipt"}:
                    self.respond(404, {"error": "unknown path"})
                    return
                value = {"target_id": payload["target"]["target_id"],
                    "anchor": {"serial": owner.serial}, "observed_at": "2026-11-01T00:00:00Z",
                    "data": {"interfaces": [{"name": "eth0", "state": "down"}]}, "gaps": []}
                if owner.mode == "target":
                    value["target_id"] = "synthetic-foreign-target"
                elif owner.mode == "schema":
                    value["data"]["interfaces"][0]["state"] = 42
                elif owner.mode == "oversized":
                    value["data"]["interfaces"][0]["name"] = "x" * 5000
                elif owner.mode == "missing_anchor":
                    value.pop("anchor")
                elif owner.mode == "invalid_anchor":
                    value["anchor"]["serial"] = ""
                elif owner.mode == "illegal_gap":
                    value["gaps"] = ["bad-gap"]
                elif owner.mode == "legal_gap":
                    value["gaps"] = ["sample_missing"]
                self.respond(200, value)

        self.server = ThreadingHTTPServer(("0.0.0.0", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)
