"""R2: kill between a COMMITTED calendar.book and its reply, then resume. The booking must be confirmed, not re-planned as busy."""
import json
import unittest

import helpers
from helpers import Env, FakeMail, eml
from nightclerk import audit, digest, planner, tools
from nightclerk.llm import LLM

MID, SENDER = "k1@vendor2.example.com", "kim.lee@vendor2.example.com"
BODY = "Could we meet on Tuesday 1 December 2026 at 16:00 MYT for 30 minutes?\n\nKim\n"


class RawMail(FakeMail):
    def raw(self, mp_id):
        return eml(sender=SENDER, mid=MID, body=BODY)


class ResumeAfterCommittedBook(Env):
    def setUp(self):
        super().setUp()
        self.mail = RawMail()
        self.seed_owner()

    def killed_run(self):
        """What the killed run left behind: a COMMITTED calendar.book, no reply, message mid-flight."""
        slot = self.at(1, 16)
        c = self.ctx(sender=SENDER, mid=MID, run_id="run-killed", requested=[{"start": slot, "check": "ok"}])
        self.assertEqual(tools.call("calendar.book", {"slot": slot, "duration_minutes": 30, "title": "Intro call"}, c).status,
                         "committed")
        for a in self.st.actions():  # resume's reconcile rewrites the result without "start": test the shape the demo really hits
            self.st.set_action(a["key"], "COMMITTED", {"reconciled": True, "found": True})
        self.st.add_message(MID, mailpit_id="mp-1", sender=SENDER, thread=c.thread)
        self.st.set_message(MID, status="PLANNED", attempts=1)
        return slot

    def test_resume_confirms_the_booking_it_already_made(self):
        slot = self.killed_run()
        self.st.start_run("run-resume", "STUB", "stub", self.pol.sha)
        out = planner.process(dict(self.st.message(MID)), self.pol, self.st, self.mail,
                              LLM(self.st, "run-resume", mode="stub"), audit.Audit("run-resume", self.st), "run-resume", 0)
        self.assertEqual(out, "book")
        mine = [e for e in self.st.active_events() if e["sender"] == SENDER]
        self.assertEqual(len(mine), 1, "exactly one calendar event")
        replies = [json.loads(a["args"]) for a in self.st.actions() if a["kind"] == "mail.reply" and a["status"] == "COMMITTED"]
        self.assertEqual([r["kind"] for r in replies], ["confirm"], "exactly one reply, and it is a confirm")
        self.assertEqual(replies[0]["fields"]["slot"], slot)
        self.assertEqual(len(self.mail.sent), 1)
        self.assertEqual(self.st.message(MID)["outcome"], "book")
        body = digest.build(self.pol, self.st, "run-resume", "DONE")[1]
        booked, rest = body.split("Proposed times", 1)
        self.assertIn(SENDER, booked)
        self.assertNotIn(SENDER, rest)


if __name__ == "__main__":
    unittest.main()
