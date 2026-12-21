"""Task-only TLS byte relay into a fixed network-none acceptance container.

No HTTP parsing, credential injection or arbitrary upstream selection. The
inside bridge connects only to the runtime listener in its own net namespace.
"""
from __future__ import annotations

import argparse
import socket
import socketserver
import subprocess
import sys
import threading


def inside():
    with socket.create_connection(('127.0.0.1', 8086), timeout=30) as upstream:
        upstream.settimeout(None)
        def upload():
            try:
                while data := sys.stdin.buffer.read1(65536):
                    upstream.sendall(data)
            except OSError:
                pass
            finally:
                try:
                    upstream.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
        threading.Thread(target=upload, daemon=True).start()
        while data := upstream.recv(65536):
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()


def relay(container_command, port, container_name):
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            child = subprocess.Popen([container_command, 'exec', '-i', container_name,
                'python', '-u', '/fixture/local_bridge.py', '--inside'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            def upload():
                try:
                    while data := self.request.recv(65536):
                        child.stdin.write(data)
                        child.stdin.flush()
                except (OSError, ValueError):
                    pass
                finally:
                    try:
                        child.stdin.close()
                    except OSError:
                        pass
            threading.Thread(target=upload, daemon=True).start()
            try:
                while data := child.stdout.read1(65536):
                    self.request.sendall(data)
            except OSError:
                pass
            finally:
                try:
                    self.request.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                child.stdout.close()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.terminate()
    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True
    with Server(('0.0.0.0', port), Handler) as server:
        server.serve_forever()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--inside', action='store_true')
    parser.add_argument('--container-command', default='/tmp/aiops-dsh-local-validation-env/container')
    parser.add_argument('--port', type=int, default=18443)
    parser.add_argument('--container-name', choices=['aiops-dsh-integration', 'aiops-dsh-plugin'],
                        default='aiops-dsh-integration')
    args = parser.parse_args()
    inside() if args.inside else relay(args.container_command, args.port, args.container_name)
