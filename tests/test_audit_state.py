"""Audit chain, redaction, idempotency, crash and AMBIGUOUS reconcile. No network."""
import json
import os
import unittest

import helpers
from helpers import Env, FakeMail, tools
from nightclerk import audit


class AuditChain(Env):
    def make(self, n=6):
        self.st.start_run("run-a", "STUB", "stub", self.pol.sha)
        a = audit.Audit("run-a", self.st)
        for i in range(n):
            a.write("step", "test", {"i": i})
        return a

    def test_chain_verifies_and_matches_db_head(self):
        a = self.make()
        ok, seq, msg = audit.verify(a.path, self.st)
        self.assertTrue(ok, msg)
        self.assertEqual(seq, 6)

    def test_flipping_one_byte_fails_and_names_the_record(self):
        a = self.make()
        raw = bytearray(a.path.read_bytes())
        i = raw.index(b'"i":3') + 4  # the digit 3 in record 4
        raw[i] ^= 0x01  # 3 -> 2: exactly one byte changes
        a.path.write_bytes(bytes(raw))
        ok, where, msg = audit.verify(a.path, self.st)
        self.assertFalse(ok)
        self.assertEqual(where, 4)

    def test_deleting_a_middle_record_fails(self):
        a = self.make()
        lines = a.path.read_bytes().splitlines(keepends=True)
        a.path.write_bytes(b"".join(lines[:2] + lines[3:]))
        self.assertFalse(audit.verify(a.path, self.st)[0])

    def test_cutting_the_tail_is_caught_by_the_db_head(self):
        a = self.make()
        lines = a.path.read_bytes().splitlines(keepends=True)
        a.path.write_bytes(b"".join(lines[:-2]))
        self.assertTrue(audit.verify(a.path)[0])  # the file alone looks fine
        ok, _, msg = audit.verify(a.path, self.st)
        self.assertFalse(ok)
        self.assertIn("head", msg)

    def test_verify_cli_exit_codes(self):
        from nightclerk import cli
        a = self.make()
        self.assertEqual(cli.main(["audit", "verify", str(a.path)]), 0)
        raw = bytearray(a.path.read_bytes())
        raw[raw.index(b'"i":1') + 4] ^= 0x01
        a.path.write_bytes(bytes(raw))
        self.assertEqual(cli.main(["audit", "verify", str(a.path)]), 1)

    def test_append_only_across_writers(self):
        a = self.make(3)
        b = audit.Audit("run-a", self.st)  # a second writer (the supervisor) continues the same chain
        b.write("stop", "supervisor", {})
        a.write("more", "worker", {})
        self.assertEqual(audit.verify(a.path, self.st)[1], 5)


class Redaction(Env):
    def test_secrets_and_host_paths_never_reach_disk(self):
        os.environ["TEST_API_KEY"] = "sk-" + "live-0123456789abcdefABCDEF"
        self.addCleanup(os.environ.pop, "TEST_API_KEY", None)
        self.st.start_run("run-r", "STUB", "stub", self.pol.sha)
        a = audit.Audit("run-r", self.st)
        a.write("probe", "test", {"note": "key is sk-" + "live-0123456789abcdefABCDEF and Bearer abc123def456ghi789",
                                  "headers": {"Authorization": "Bearer zzzzzzzzzz", "x": 1}, "api_key": "hunter2hunter2",
                                  "path": "/home/user/projects/x.txt", "root": str(helpers.ROOT) + "/state"})
        text = a.path.read_text()
        for leak in ("sk-" + "live-0123456789abcdefABCDEF", "abc123def456ghi789", "zzzzzzzzzz", "hunter2hunter2", "/home/user",
                     str(helpers.ROOT)):
            self.assertNotIn(leak, text)
        self.assertIn("[REDACTED]", text)

    def test_policy_and_source_carry_no_secret_or_host_path(self):
        import re
        for p in list(helpers.ROOT.rglob("*")):
            if p.is_file() and p.suffix in (".py", ".toml", ".md", ".html", ".yml", ".example", ".json", ".eml") and ".git" not in p.parts \
                    and "state" not in p.parts[len(helpers.ROOT.parts):][:1] and p.name != "test_audit_state.py":
                t = p.read_text(errors="ignore")
                self.assertIsNone(re.search(r"/home/[a-z0-9_]+/", t), p)
                self.assertIsNone(re.search(r"\bsk-[A-Za-z0-9_-]{20,}", t), p)


class Idempotency(Env):
    def book_and_reply(self, run_id):
        c = self.ctx(run_id=run_id)
        slot = self.at(1, 14)
        b = tools.call("calendar.book", {"slot": slot, "duration_minutes": 30}, c)
        r = tools.call("mail.reply", {"kind": "confirm", "fields": {"slot": slot, "duration_minutes": 30}}, c)
        return b, r

    def test_second_run_makes_no_new_booking_and_no_new_mail(self):
        b1, r1 = self.book_and_reply("run-1")
        self.assertEqual((b1.status, r1.status), ("committed", "committed"))
        self.assertEqual(len(self.mail.sent), 1)
        events = len(self.st.active_events())
        b2, r2 = self.book_and_reply("run-2")  # same email, a later run
        self.assertEqual((b2.status, r2.status), ("duplicate", "duplicate"))
        self.assertEqual(len(self.mail.sent), 1)
        self.assertEqual(len(self.st.active_events()), events)

    def test_same_key_for_same_input_different_key_for_different_email(self):
        k1 = tools.idem_key("a@x.test", "mail.reply", {"k": 1})
        self.assertEqual(k1, tools.idem_key("a@x.test", "mail.reply", {"k": 1}))
        self.assertNotEqual(k1, tools.idem_key("b@x.test", "mail.reply", {"k": 1}))

    def test_reply_goes_only_to_the_bound_sender(self):
        self.book_and_reply("run-1")
        raw, sender, rcpts = self.mail.sent[0]
        self.assertEqual(rcpts, ["priya.nair@acme.example.com"])
        self.assertEqual(sender, self.pol.owner["clerk_address"])
        self.assertIn(b"Auto-Submitted: auto-generated", raw)
        self.assertIn(gate_disclosure(self.pol).encode(), raw)


def gate_disclosure(pol):
    from nightclerk.gate import disclosure
    return disclosure(pol)


class CrashReconcile(Env):
    def intent(self, name, args, c, status="INTENT"):
        a = tools.build_action(name, args, c)
        key = tools.idem_key(c.message_id, name, a["args"])
        self.st.put_intent(key, c.run_id, c.message_id, c.thread, name, a["args"])
        if status != "INTENT":
            self.st.set_action(key, status)
        return key, a

    def test_crash_before_send_is_failed_and_never_blindly_resent(self):
        c = self.ctx()
        key, _ = self.intent("mail.reply", CLARIFY_ARGS, c)
        tools.mark_stale_intents(self.st, c.run_id)
        self.assertEqual(self.st.action(key)["status"], "AMBIGUOUS")
        out = tools.reconcile_all(self.st, self.mail)
        self.assertEqual(out, [(key, "mail.reply", "FAILED")])
        self.assertEqual(self.mail.sent, [])  # reconcile only looks, it does not send

    def test_crash_after_send_is_found_and_committed_without_a_second_send(self):
        c = self.ctx()
        key, a = self.intent("mail.reply", CLARIFY_ARGS, c)
        raw = tools.build_message(self.pol, key, c.sender, a["subject"], a["body"], c.message_id)
        self.mail.send(raw, self.pol.owner["clerk_address"], [c.sender])  # the effect happened, COMMITTED never written
        tools.mark_stale_intents(self.st)
        out = tools.reconcile_all(self.st, self.mail)
        self.assertEqual(out, [(key, "mail.reply", "COMMITTED")])
        self.assertEqual(len(self.mail.sent), 1)

    def test_retry_after_failed_effect_uses_the_same_key_and_sends_once(self):
        c = self.ctx()
        self.intent("mail.reply", CLARIFY_ARGS, c)
        tools.mark_stale_intents(self.st)
        res = tools.call("mail.reply", CLARIFY_ARGS, c)  # the planner repeats the call after the crash
        self.assertEqual(res.status, "committed")
        self.assertEqual(len(self.mail.sent), 1)

    def test_calendar_book_ambiguous_reconciles_to_committed_when_event_exists(self):
        c = self.ctx()
        slot = self.at(1, 14)
        key, a = self.intent("calendar.book", {"slot": slot, "duration_minutes": 30}, c)
        do = tools.do_effect(a, key, c)  # the effect landed, then the process died
        self.assertEqual(do["start"], slot)
        tools.mark_stale_intents(self.st)
        self.assertEqual(tools.reconcile_all(self.st, self.mail)[0][2], "COMMITTED")
        self.assertEqual(len(self.st.active_events()), 1)

    def test_resume_clears_flag_only_after_reconcile(self):
        from nightclerk import cli
        c = self.ctx()
        key, _ = self.intent("mail.reply", CLARIFY_ARGS, c)
        self.st.kill_set("test")
        tools.mark_stale_intents(self.st)
        self.assertTrue(self.st.killed())
        backend = tools.MailpitBackend(self.pol)
        backend.find = self.mail.find  # no network in this test
        import unittest.mock as mock
        with mock.patch.object(tools, "MailpitBackend", return_value=backend):
            self.assertEqual(cli.main(["resume"]), 0)
        self.assertIsNone(self.st.killed())
        self.assertEqual(self.st.action(key)["status"], "FAILED")


CLARIFY_ARGS = {"kind": "clarify", "fields": {"question": "time_zone"}}


class StateBasics(Env):
    def test_duplicate_message_id_is_one_message(self):
        self.assertTrue(self.st.add_message("m1@x.test", sender="a@x.test"))
        self.assertFalse(self.st.add_message("m1@x.test", sender="a@x.test"))
        self.assertEqual(len(self.st.pending()), 1)

    def test_state_db_corruption_fails_closed(self):
        from nightclerk.state import PolicyError, State
        self.st.db.close()
        (self.tmp / "state" / "nightclerk.db").write_bytes(b"this is not a database" * 100)
        with self.assertRaises(PolicyError):
            State()

    def test_policy_errors_refuse_to_start(self):
        from nightclerk.state import PolicyError, load_policy
        bad = self.tmp / "bad.toml"
        bad.write_text("[owner]\nname = 'x'\n")
        with self.assertRaises(PolicyError):
            load_policy(bad)
        bad.write_text(helpers.ROOT.joinpath("policy.toml").read_text().replace('"example.com"', '"evil.com"'))
        with self.assertRaises(PolicyError):  # only reserved test domains are allowed
            load_policy(bad)


if __name__ == "__main__":
    unittest.main()
