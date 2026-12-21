"""Real process signals at the HTTP lifecycle boundary; no shared services."""

import http.client
import os
import selectors
import signal
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# Observe the real server's close, without replacing its socket or serving loop.
HTTP_CHILD = """
import signal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from apps import service_http

previous_term = signal.getsignal(signal.SIGTERM)
previous_int = signal.getsignal(signal.SIGINT)

class ObservedServer(ThreadingHTTPServer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        print(self.server_port, flush=True)

    def server_close(self):
        super().server_close()
        assert self.socket.fileno() == -1
        print('http-closed', flush=True)

class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Length', '2')
        self.end_headers()
        self.wfile.write(b'ok')

    def log_message(self, *args):
        pass

service_http.ThreadingHTTPServer = ObservedServer
"""


def signal_child(source, signum):
    """Wait for a completed local HTTP request, then deliver a real OS signal."""
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    process = subprocess.Popen(
        [sys.executable, "-B", "-u", "-c", textwrap.dedent(source)],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        with selectors.DefaultSelector() as ready:
            ready.register(process.stdout, selectors.EVENT_READ)
            assert ready.select(timeout=10), "child did not bind its isolated listener"
        first = process.stdout.readline().strip()
        assert first.isdigit(), (first, process.communicate(timeout=5))
        port = int(first)
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request("GET", "/healthz")
            response = connection.getresponse()
            assert response.status == 200
            response.read()
        finally:
            connection.close()
        started = time.monotonic()
        process.send_signal(signum)
        stdout, stderr = process.communicate(timeout=5)
        print(f"signal={signum} exit={process.returncode} elapsed={time.monotonic() - started:.3f}s")
        print(stdout, stderr)
        # A released listen address is an externally visible close result.
        with socket.socket() as released:
            released.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            released.bind(("0.0.0.0", port))
        return process.returncode, stdout, stderr
    except BaseException:
        if process.poll() is None:
            process.kill()
        stdout, stderr = process.communicate(timeout=5)
        print(f"child failed: {process.returncode=} {stdout=} {stderr=}")
        raise
    finally:
        # Harness-only emergency cleanup fails the test above; never product policy.
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=5)
        process.stdout.close()
        process.stderr.close()


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_real_signal_closes_http_and_unwinds_caller(signum):
    code, out, err = signal_child(HTTP_CHILD + """
try:
    service_http.serve(Health, host='0.0.0.0', port=0)
finally:
    assert signal.getsignal(signal.SIGTERM) == previous_term
    assert signal.getsignal(signal.SIGINT) == previous_int
    print('caller-finally/restored', flush=True)
""", signum)
    assert "http-closed\n" in out, (code, out, err)
    assert "caller-finally/restored\n" in out
    if signum == signal.SIGTERM:
        assert code == 0, (code, out, err)
        assert err == ""
    else:
        assert code in (-signal.SIGINT, 128 + signal.SIGINT), (code, err)
        assert "KeyboardInterrupt" in err


def test_serving_failure_closes_socket_restores_handler_and_propagates(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from apps import service_http

    servers = []

    class FailingServer(ThreadingHTTPServer):
        def serve_forever(self):
            servers.append(self)
            raise RuntimeError("serving failed")

    previous = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(service_http, "ThreadingHTTPServer", FailingServer)
    with pytest.raises(RuntimeError, match="serving failed"):
        service_http.serve(BaseHTTPRequestHandler, host="0.0.0.0", port=0)
    assert len(servers) == 1 and servers[0].socket.fileno() == -1
    assert signal.getsignal(signal.SIGTERM) == previous
