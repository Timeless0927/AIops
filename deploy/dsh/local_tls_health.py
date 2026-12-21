"""Black-box regression for real HTTPS listeners with idle/partial TLS peers."""
import argparse
import http.client
import json
from pathlib import Path
import socket
import ssl
import time


def check(host, port, ca):
    tls = ssl.create_default_context(cafile=str(ca))
    checks = []
    def health(label):
        begin = time.monotonic()
        client = http.client.HTTPSConnection(host, port, context=tls, timeout=2)
        try:
            client.request('GET', '/internal/v1/health')
            response = client.getresponse()
            value = json.load(response)
            assert response.status == 200 and value['ready'] is True
            checks.append({'check': label, 'status': response.status,
                           'elapsed_seconds': round(time.monotonic() - begin, 3),
                           'profile_digest': value['profile_digest'], 'runtime_epoch': value['runtime_epoch']})
        finally:
            client.close()
    for label, hello in [('empty ClientHello', b''), ('partial ClientHello', b'\x16\x03\x01\x00\x80\x01')]:
        with socket.create_connection((host, port), timeout=2) as idle:
            if hello:
                idle.sendall(hello)
            time.sleep(0.05)
            health('valid health during ' + label)
            idle.settimeout(5)
            assert idle.recv(1) == b''
            checks.append({'check': label + ' closed by server timeout', 'passed': True})
        health('health after ' + label + ' timeout')
    with socket.create_connection((host, port), timeout=2):
        pass
    health('health after client disconnect')
    return {'checks': checks, 'all_passed': True}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8086)
    parser.add_argument('--ca', type=Path, default=Path('/public/certificate.pem'))
    args = parser.parse_args()
    print(json.dumps(check(args.host, args.port, args.ca), indent=2))
