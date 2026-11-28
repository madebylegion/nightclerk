"""Live monitor: one static HTML file, server-sent events from the audit trail.
Read-only except STOP, which is a POST that needs the per-run token (printed in the terminal, embedded in the page).
Binds 127.0.0.1 only. It always follows the latest run, so it can run on its own (`nightclerk serve`)."""
import hmac
import http.server
import json
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import audit as audit_mod
from .state import State, trace_dir

HTML = Path(__file__).with_name("monitor.html")


class Monitor:
    def __init__(self, pol, port=8787, state_path=None):
        self.pol, self.state_path = pol, state_path
        mon = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _host_ok(self):
                return (self.headers.get("Host") or "") in (f"127.0.0.1:{mon.port}", f"localhost:{mon.port}")

            def _send(self, code, body, ctype="application/json"):
                b = body if isinstance(body, bytes) else body.encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype + "; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                                 "script-src 'unsafe-inline'; connect-src 'self'")
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                if not self._host_ok():
                    return self._send(403, '{"error":"bad host"}')
                u = urlparse(self.path)
                if u.path == "/":
                    run_id, _ = mon.current()
                    page = HTML.read_text().replace("__TOKEN__", mon.token()).replace("__RUN__", run_id or "no run yet")
                    return self._send(200, page, "text/html")
                if u.path == "/state":
                    return self._send(200, json.dumps(mon.snapshot()))
                if u.path == "/trace":
                    q = parse_qs(u.query).get("email", [""])[0]
                    recs = [r for r in mon.records() if (r.get("data") or {}).get("email", "") == q]
                    return self._send(200, json.dumps(recs))
                if u.path == "/events":
                    return mon.sse(self)
                self._send(404, '{"error":"not found"}')

            def do_POST(self):
                if not self._host_ok():
                    return self._send(403, '{"error":"bad host"}')
                if self.path != "/stop":
                    return self._send(404, '{"error":"not found"}')
                tok = mon.token()
                if not tok or not hmac.compare_digest(self.headers.get("X-Nightclerk-Token", ""), tok):
                    return self._send(403, '{"error":"bad token"}')
                mon.state().kill_set("button")  # the supervisor sees the flag within 50 ms and does the rest
                self._send(200, '{"stopping":true}')

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]

    # each thread opens its own sqlite connection
    def state(self):
        return State(self.state_path)

    def token(self):
        return self.state().meta("stop_token") or ""

    def current(self):
        r = self.state().latest_run()
        if not r:
            return None, None
        return r["run_id"], trace_dir() / f"{r['run_id']}.jsonl"

    def start(self):
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def records(self):
        _, path = self.current()
        try:
            return audit_mod.read(path) if path else []
        except (OSError, ValueError):
            return []

    def snapshot(self):
        st = self.state()
        run = st.latest_run() or {}
        c = self.pol["caps"]
        rid = run.get("run_id")
        sends = st.one("SELECT COUNT(*) c FROM actions WHERE kind='mail.reply' AND run_id=? "
                       "AND status IN ('INTENT','COMMITTED','AMBIGUOUS')", rid)["c"]
        emails = [dict(r) for r in st.q("SELECT message_id, sender, kind, status, outcome, reason FROM messages ORDER BY seq")]
        return {"run_id": rid, "status": run.get("status") or "IDLE", "mode": run.get("mode"), "model": run.get("model"),
                "policy_sha": (run.get("policy_sha") or "")[:12], "killed": st.killed(),
                "stop_ts": run.get("stop_ts"), "halt_ts": run.get("halt_ts"),
                "caps": {"sends": [sends, c["max_sends_per_run"]],
                         "model_calls": [run.get("model_calls", 0), c["max_model_calls"]],
                         "cost": [round(run.get("cost", 0), 4), c["max_cost_usd"]]},
                "emails": emails}

    def sse(self, h):
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream")
        h.send_header("Cache-Control", "no-store")
        h.send_header("Connection", "close")
        h.end_headers()
        pos, last_beat, seen_run = 0, time.time(), None
        try:
            while True:
                run_id, path = self.current()
                if run_id != seen_run:
                    seen_run, pos = run_id, 0
                    h.wfile.write(b"event: reset\ndata: {}\n\n")
                chunk = b""
                if path:
                    try:
                        with open(path, "rb") as f:
                            f.seek(pos)
                            chunk = f.read()
                    except FileNotFoundError:
                        pass
                end = chunk.rfind(b"\n")
                if end >= 0:
                    for line in chunk[:end + 1].splitlines():
                        if line.strip():
                            h.wfile.write(b"data: " + line + b"\n\n")
                    pos += end + 1
                    last_beat = time.time()
                elif time.time() - last_beat > 10:
                    h.wfile.write(b": keepalive\n\n")
                    last_beat = time.time()
                h.wfile.flush()
                time.sleep(0.25)
        except Exception:  # client went away, or the state db vanished: end this stream quietly
            return
