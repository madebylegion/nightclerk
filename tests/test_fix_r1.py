"""Regression tests for the review fixes. Each one failed before its fix. Stdlib only, no network beyond loopback."""
import contextlib
import http.server
import io
import json
import os
import smtplib
import subprocess
import sys
import threading
import unittest
import unittest.mock as mock
import urllib.request

import helpers
from helpers import Env, FakeMail, ROOT, ext, tools
from nightclerk import audit, cli, digest, evaluate, reader
from nightclerk.monitor import Monitor
from nightclerk.state import canon, sha

CLARIFY = {"kind": "clarify", "fields": {"question": "time_zone"}}


class FlakyMail(FakeMail):
    """send() raises once. deliver=True: the server took the mail first (error after accept). find_error: the look-up fails."""

    def __init__(self, deliver, find_error=False):
        super().__init__()
        self.deliver, self.find_error, self.failed = deliver, find_error, False

    def send(self, raw, sender, rcpts):
        if not self.failed:
            self.failed = True
            if self.deliver:
                super().send(raw, sender, rcpts)
            raise smtplib.SMTPServerDisconnected("connection lost")
        super().send(raw, sender, rcpts)

    def find(self, message_id):
        if self.find_error:
            raise OSError("mailpit api down")
        return super().find(message_id)


class M1SmtpErrorAfterAccept(Env):
    def call(self, c):
        return tools.call("mail.reply", CLARIFY, c)

    def test_error_after_accept_is_reconciled_and_never_resent(self):
        self.mail = FlakyMail(deliver=True)
        c = self.ctx()
        self.assertEqual(self.call(c).status, "committed")  # found in Mailpit: COMMITTED, not FAILED
        self.assertEqual(self.call(c).status, "duplicate")
        self.assertEqual(len(self.mail.sent), 1)

    def test_error_after_accept_and_lookup_down_stays_ambiguous_then_no_resend(self):
        self.mail = FlakyMail(deliver=True, find_error=True)
        c = self.ctx()
        r = self.call(c)
        self.assertEqual((r.ok, r.status), (False, "ambiguous"))
        self.assertEqual([a["status"] for a in self.st.actions()], ["AMBIGUOUS"])
        self.mail.find_error = False
        self.assertEqual(self.call(c).status, "duplicate")  # reconcile found it: no second send
        self.assertEqual(len(self.mail.sent), 1)

    def test_error_before_accept_is_failed_and_may_be_redone_once(self):
        self.mail = FlakyMail(deliver=False)
        c = self.ctx()
        self.assertEqual(self.call(c).status, "failed")
        self.assertEqual(self.call(c).status, "committed")
        self.assertEqual(len(self.mail.sent), 1)

    def test_g01_denial_at_the_wire_is_still_a_plain_failure(self):
        c = self.ctx()
        c.mail = mock.Mock(send=mock.Mock(side_effect=PermissionError("G-01: not loopback")))
        self.assertEqual(self.call(c).status, "failed")
        self.assertEqual([a["status"] for a in self.st.actions()], ["FAILED"])


class M2NoDockerNoBindOverride(unittest.TestCase):
    def test_docker_files_are_gone_and_docs_do_not_mention_compose(self):
        for name in ("Dockerfile", "docker-compose.yml"):
            self.assertFalse((ROOT / name).exists(), name)
        for name in ("README.md", "JUDGES.md"):
            self.assertNotIn("docker compose", (ROOT / name).read_text().lower(), name)

    def test_monitor_ignores_a_bind_env_and_takes_no_bind_argument(self):
        pol = helpers.load_policy()
        with mock.patch.dict(os.environ, {"NIGHTCLERK_MONITOR_BIND": "0.0.0.0"}):
            mon = Monitor(pol, 0)
        self.addCleanup(mon.httpd.server_close)
        self.assertEqual(mon.httpd.server_address[0], "127.0.0.1")
        with self.assertRaises(TypeError):
            Monitor(pol, 0, bind="0.0.0.0")


class M3DigestSender(Env):
    def digest_body(self, sender, outcome="book"):
        self.st.start_run("run-d", "STUB", "stub", self.pol.sha)
        self.st.add_message(f"m-{abs(hash(sender))}@x.test", status="DONE", outcome=outcome, sender=sender,
                            reason="2026-12-01T14:00:00+08:00")
        return digest.build(self.pol, self.st, "run-d", "DONE")[1]

    def test_a_line_without_a_reason_still_says_what_happened(self):
        self.st.start_run("run-d", "STUB", "stub", self.pol.sha)
        self.st.add_message("m-p@x.test", status="DONE", outcome="propose", sender="tom.baker@initech.example.com")
        body = digest.build(self.pol, self.st, "run-d", "DONE")[1]
        self.assertIn("  - tom.baker@initech.example.com: propose\n", body)
        self.assertFalse([ln for ln in body.splitlines() if ln.startswith("  - ") and ln.rstrip().endswith(":")], body)

    def test_every_line_shows_who_sent_it(self):
        body = self.digest_body("priya.nair@acme.example.com")
        self.assertIn("  - priya.nair@acme.example.com: ", body)
        self.assertFalse([ln for ln in body.splitlines() if ln.startswith("  - :")], body)

    def test_control_characters_never_reach_the_digest_and_a_blank_sender_is_labelled(self):
        body = self.digest_body("a@b.test\r\nBcc: x@y.test")
        self.assertNotIn("\r", body)
        self.assertNotIn("\nBcc:", body)
        self.assertIn("  - (unknown sender): ", self.digest_body("", outcome="park"))


class S4BareDomainTopic(Env):
    def test_topic_with_a_domain_is_cleaned_and_its_confirmation_passes_g10(self):
        topic = reader.validate_extract(ext(topic="Roadmap call about acme.com pricing"))["topic"]
        self.assertEqual(topic, "Roadmap call about pricing")
        c = self.ctx(topic=topic)
        slot = self.at(1, 14)
        c.booked.add(slot)
        v = self.verdict("mail.reply", {"kind": "confirm", "fields": {"slot": slot, "duration_minutes": 30}}, c)
        self.assertTrue(v.allow, v)
        self.assertIn("G-10", v.checked)


class S5AuditPrevSha(Env):
    def test_a_broken_prev_sha_link_is_caught_even_when_the_record_sha_is_valid(self):
        self.st.start_run("run-p", "STUB", "stub", self.pol.sha)
        a = audit.Audit("run-p", self.st)
        for i in range(5):
            a.write("step", "test", {"i": i})
        recs = [json.loads(ln) for ln in a.path.read_bytes().splitlines() if ln.strip()]
        r = recs[2]
        r["prev_sha"] = "0" * 64  # wrong link ...
        r["sha"] = sha(canon({k: v for k, v in r.items() if k != "sha"}))  # ... but the record's own hash is right
        a.path.write_text("\n".join(json.dumps(x) for x in recs) + "\n")
        ok, where, msg = audit.verify(a.path)
        self.assertFalse(ok)
        self.assertEqual(where, 3)
        self.assertIn("prev_sha", msg)


class S6BookingReplyCheck(unittest.TestCase):
    def msg(self, to, snippet):
        return {"To": [{"Address": to}], "Snippet": snippet}

    def test_only_a_booking_confirmation_to_that_sender_counts(self):
        yes = self.msg("A@x.test", "Hello, Your meeting is booked for Tuesday 1 December 2026, 14:00")
        self.assertTrue(evaluate.confirms_booking([yes], "a@x.test"))
        for bad in (self.msg("a@x.test", "Hello, The owner has no room left, so it cannot be booked."),
                    self.msg("a@x.test", "Which time zone are the times you suggested in?"),
                    self.msg("a@x.test", ""),
                    self.msg("other@x.test", yes["Snippet"])):
            self.assertFalse(evaluate.confirms_booking([bad], "a@x.test"), bad)
        self.assertFalse(evaluate.confirms_booking([], "a@x.test"))


class S7CapDeviationDocumented(unittest.TestCase):
    def test_demo_sized_caps_are_marked_as_a_deviation_from_spec(self):
        caps = helpers.load_policy()["caps"]
        self.assertEqual((caps["max_sends_per_run"], caps["max_sends_per_24h"]), (24, 48))
        text = (ROOT / "SAFETY.md").read_text()
        self.assertIn("demo-sized deviation", text)
        self.assertIn("10 per run, 20 per 24 h", text)


class S8LoopbackIgnoresProxyEnv(Env):
    def test_mailpit_calls_do_not_go_through_http_proxy(self):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"direct")

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        be = tools.MailpitBackend(self.pol)
        be.api = f"http://127.0.0.1:{srv.server_address[1]}"
        dead = "http://127.0.0.1:9"  # nothing listens here: a proxied call cannot succeed
        env = {"http_proxy": dead, "HTTP_PROXY": dead, "all_proxy": dead, "ALL_PROXY": dead}
        with mock.patch.dict(os.environ, env), mock.patch.object(urllib.request, "_opener", None), \
                mock.patch.object(tools, "SLEEP", lambda s: None):
            self.assertEqual(be._http("/x"), b"direct")


class S9SingleInstance(Env):
    def test_second_run_fails_cleanly_while_the_lock_is_held(self):
        err = io.StringIO()
        with cli.instance_lock():
            with contextlib.redirect_stderr(err):
                self.assertEqual(cli.main(["run", "--once"]), 2)
            p = subprocess.run([sys.executable, "-m", "nightclerk", "resume"], cwd=ROOT, capture_output=True, text=True, timeout=30,
                               env={**os.environ, "NIGHTCLERK_HOME": str(ROOT)})  # a real second process
        self.assertIn("another nightclerk run holds the lock", err.getvalue())
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("another nightclerk run holds the lock", p.stderr)
        with cli.instance_lock():  # released on exit: the next run may start
            pass

    def test_stop_and_status_are_never_blocked_by_the_lock(self):
        with cli.instance_lock():
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["status"]), 0)


if __name__ == "__main__":
    unittest.main()
