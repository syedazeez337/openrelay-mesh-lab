#!/usr/bin/env python3
"""Failover tests for scripts/router.py -- no GPU, no k8s, stdlib only.

Spins up two tiny local HTTP stub backends (each a threaded http.server on a random port), points
the router at them in-process, and verifies:
  (a) prefix-hash pins the same prompt to the same stub;
  (b) killing the pinned stub re-routes requests to the survivor with NO 5xx reaching the client;
  (c) restarting the stub returns it to rotation (traffic re-pins) after a background re-probe.

Runs two ways:
  python3 -m pytest scripts/test_router_failover.py -q     # if pytest is installed
  python3 scripts/test_router_failover.py                  # plain stdlib fallback runner

The stubs answer:
  GET  /health           -> 200 (so the router's probe sees them as healthy)
  POST /v1/completions   -> a one-line SSE stream carrying the backend's name, then [DONE]
"""
import http.server
import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import router  # noqa: E402  (the module under test)


# --------------------------------------------------------------------------------------
# Stub backend: a minimal vLLM-shaped server on a fixed port that we can stop and restart.
# --------------------------------------------------------------------------------------
class _StubHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/health" or self.path == "/v1/models":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        name = self.server.stub_name
        # One SSE token chunk carrying the backend name, then the terminator.
        line1 = "data: " + json.dumps({"choices": [{"text": f"from-{name}"}]}) + "\n\n"
        line2 = "data: [DONE]\n\n"
        payload = (line1 + line2).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class _ThreadedStub(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class StubBackend:
    def __init__(self, name, port):
        self.name = name
        self.port = port
        self._srv = None
        self._thr = None

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def start(self):
        self._srv = _ThreadedStub(("127.0.0.1", self.port), _StubHandler)
        self._srv.stub_name = self.name
        self._thr = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thr.start()

    def stop(self):
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()
            self._srv = None
            self._thr = None


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------
def _free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _call_router(router_port, prompt, timeout=5.0):
    """POST a completion through the router; return (status, backend_url, body_text)."""
    body = json.dumps({"prompt": prompt, "stream": True}).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{router_port}/v1/completions",
        data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.headers.get("X-Backend"), resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("X-Backend"), e.read().decode()


def _wait_until(fn, timeout=6.0, interval=0.1):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fn():
            return True
        time.sleep(interval)
    return False


def _wait_all_healthy(timeout=6.0):
    """Block until the probe reports every backend healthy, so a test that assumes clean state
    reads the TRUE hash target on its first call (not a leftover fallback from a prior test)."""
    return _wait_until(
        lambda: all(_H.router.is_healthy(u) for u in (_H.stub_a.url, _H.stub_b.url)),
        timeout=timeout)


# --------------------------------------------------------------------------------------
# Test fixture (shared harness brought up once, reused by the three checks).
# --------------------------------------------------------------------------------------
class Harness:
    def __init__(self):
        self.port_a = _free_port()
        self.port_b = _free_port()
        self.stub_a = StubBackend("A", self.port_a)
        self.stub_b = StubBackend("B", self.port_b)
        self.stub_a.start()
        self.stub_b.start()

        # Point the router module at our stubs and build a prefix-hash router with a fast probe.
        router.BACKENDS = [self.stub_a.url, self.stub_b.url]
        self.router = router.Router("prefix-hash", probe_interval=0.3)
        router.ROUTER = self.router
        self.router.start_probe()

        self.router_port = _free_port()
        self.server = router.ThreadingServer(("127.0.0.1", self.router_port), router.Handler)
        self.srv_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.srv_thread.start()
        time.sleep(0.2)  # let the server bind

    def stub_for(self, url):
        return self.stub_a if url == self.stub_a.url else self.stub_b

    def teardown(self):
        self.server.shutdown()
        self.server.server_close()
        self.stub_a.stop()
        self.stub_b.stop()


_H = None


def setup():
    global _H
    _H = Harness()


def teardown():
    if _H is not None:
        _H.teardown()


# --------------------------------------------------------------------------------------
# The three checks
# --------------------------------------------------------------------------------------
def test_prefix_hash_pins_same_backend():
    """(a) The same prompt always lands on the same stub; distinct prompts are deterministic."""
    prompt = "SHARED-PREFIX-DOC alpha " * 40
    status, first_backend, body = _call_router(_H.router_port, prompt)
    assert status == 200, f"expected 200, got {status}"
    assert first_backend in (_H.stub_a.url, _H.stub_b.url)
    for _ in range(5):
        status, backend, _ = _call_router(_H.router_port, prompt)
        assert status == 200
        assert backend == first_backend, "prefix-hash did not pin to the same backend"


def test_dead_backend_reroutes_without_5xx():
    """(b) Kill the stub a prefix is pinned to -> requests re-route, client sees no 5xx."""
    assert _wait_all_healthy(), "backends not both healthy at test start"
    prompt = "SHARED-PREFIX-DOC beta " * 40
    status, pinned, _ = _call_router(_H.router_port, prompt)
    assert status == 200
    survivor = _H.stub_b.url if pinned == _H.stub_a.url else _H.stub_a.url

    _H.stub_for(pinned).stop()  # the pinned shard dies

    # Every subsequent request must succeed (200) and land on the survivor -- never a 5xx.
    for i in range(6):
        status, backend, body = _call_router(_H.router_port, prompt)
        assert status < 500, f"request {i} returned {status} -- client saw a server error"
        assert status == 200, f"request {i} returned {status}"
        assert backend == survivor, f"request {i} routed to {backend}, expected survivor {survivor}"
        assert "from-" in body

    _H.stub_for(pinned).start()  # restart for the next check


def test_restarted_backend_repins_after_reprobe():
    """(c) After the shard comes back, the background probe restores it and traffic re-pins."""
    assert _wait_all_healthy(), "backends not both healthy at test start"
    prompt = "SHARED-PREFIX-DOC gamma " * 40
    status, pinned, _ = _call_router(_H.router_port, prompt)
    assert status == 200

    _H.stub_for(pinned).stop()
    # Drive one request so the router marks the shard unhealthy and fails over.
    status, backend, _ = _call_router(_H.router_port, prompt)
    assert status == 200
    survivor = _H.stub_b.url if pinned == _H.stub_a.url else _H.stub_a.url
    assert backend == survivor

    # Bring it back; the probe (0.3s cadence) should re-mark it healthy and traffic should re-pin.
    _H.stub_for(pinned).start()

    def repinned():
        s, b, _ = _call_router(_H.router_port, prompt)
        return s == 200 and b == pinned

    assert _wait_until(repinned, timeout=6.0), "traffic did not re-pin after the shard recovered"


# --------------------------------------------------------------------------------------
# Plain-python3 runner (used when pytest is not installed).
# --------------------------------------------------------------------------------------
def _run_standalone():
    tests = [
        test_prefix_hash_pins_same_backend,
        test_dead_backend_reroutes_without_5xx,
        test_restarted_backend_repins_after_reprobe,
    ]
    setup()
    failures = 0
    try:
        for t in tests:
            try:
                t()
                print(f"PASS  {t.__name__}")
            except AssertionError as e:
                failures += 1
                print(f"FAIL  {t.__name__}: {e}")
            except Exception as e:  # noqa: BLE001
                failures += 1
                print(f"ERROR {t.__name__}: {type(e).__name__}: {e}")
    finally:
        teardown()
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(_run_standalone())
