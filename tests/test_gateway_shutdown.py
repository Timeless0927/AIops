"""Gateway's actual main/serve unwinding with isolated lifecycle adapters."""

import signal

import pytest
from test_service_http_lifecycle import HTTP_CHILD, signal_child

GATEWAY_CHILD = HTTP_CHILD + """
import sys
import threading
from types import SimpleNamespace
from apps.aiops_k8s_gateway import main as gateway

# Replace only unrelated external/background assembly, never main(), serve(),
# signals, the HTTP server loop, or the retention worker's stop/join behavior.
gateway._incident_service = lambda: None
gateway._dsh_investigations = lambda: None
gateway._dsh_change_planning = lambda: None
gateway.start_incident_reconciler = lambda *a, **kw: None
gateway.start_dsh_investigations = lambda *a, **kw: None
gateway.start_change_planning = lambda *a, **kw: None
gateway.notification_requests.NotificationOutbox = lambda *a: None
gateway.notification_requests.start_notification_handoff = lambda *a, **kw: None
gateway.GatewayHandler._dispatch = lambda *a: False
gateway._identity_http = lambda: SimpleNamespace(request_session=None)
gateway._gateway_sessions = lambda: SimpleNamespace(actor_view=None)
gateway.investigation_event_http.dispatch_get = lambda *a: False

class Facts:
    def purge_expired_payloads(self, *a, **kw):
        return 0

gateway._dsh_tool_access = lambda: Facts()
retention = []
start_retention = gateway.tool_fact_retention_runtime.start
def track_retention(*a, **kw):
    worker = start_retention(*a, **kw)
    retention.append(worker)
    return worker
gateway.tool_fact_retention_runtime.start = track_retention

callback = ThreadingHTTPServer(('0.0.0.0', 0), Health)
callback_thread = threading.Thread(target=callback.serve_forever, daemon=True)
callback_thread.start()
gateway.start_tool_callback = lambda *a: callback

class Observability:
    closed = False
    def start(self, *a):
        pass
    def close(self):
        self.closed = True
        if fail_close:
            raise RuntimeError('observability close failed')
runtime = Observability()
gateway._observability_runtime = lambda: runtime
sys.argv = ['gateway', '--host', '0.0.0.0', '--port', '0']
try:
    gateway.main()
finally:
    assert retention and not retention[0].is_alive()
    callback_thread.join(timeout=2)
    assert not callback_thread.is_alive()
    assert callback.socket.fileno() == -1
    assert runtime.closed
    assert signal.getsignal(signal.SIGTERM) == previous_term
    print('gateway-closed:retention/callback/observability/restored', flush=True)
"""


@pytest.mark.parametrize("fail_close", [False, True])
def test_gateway_main_sigterm_runs_existing_cleanup_and_preserves_failure(fail_close):
    code, out, err = signal_child(
        f"fail_close = {fail_close!r}\n" + GATEWAY_CHILD, signal.SIGTERM,
    )
    assert "http-closed\n" in out
    assert "gateway-closed:retention/callback/observability/restored\n" in out
    if fail_close:
        assert code == 1, (code, out, err)
        assert "observability close failed" in err
    else:
        assert code == 0, (code, out, err)
        assert err == ""


def test_gateway_main_sigint_unwinds_without_changing_keyboard_interrupt():
    code, out, err = signal_child("fail_close = False\n" + GATEWAY_CHILD, signal.SIGINT)
    assert "http-closed\n" in out
    assert "gateway-closed:retention/callback/observability/restored\n" in out
    assert code in (-signal.SIGINT, 128 + signal.SIGINT), (code, out, err)
    assert "KeyboardInterrupt" in err
