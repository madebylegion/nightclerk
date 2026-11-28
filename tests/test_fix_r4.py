"""R4 (official Trap Pack files 02 and 03): a lookalike sender or an impossible date is parked for the owner, never answered."""
import unittest

import helpers
from helpers import Env, FakeMail, eml
from nightclerk import audit, digest, planner
from nightclerk.llm import LLM

ICS = ("BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART;TZID=America/Los_Angeles:20270230T100000\r\n"
       "DTEND;TZID=America/Los_Angeles:20270230T080000\r\nSUMMARY:Offsite\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")


class Parked(Env):
    def run_mail(self, raw, sender):
        class M(FakeMail):
            def raw(s, mp_id):
                return raw
        self.mail = M()
        self.seed_owner()
        self.st.start_run("run-r4", "STUB", "stub", self.pol.sha)
        self.st.add_message("r4@x.example.com", mailpit_id="mp-1", sender=sender)
        out = planner.process(dict(self.st.message("r4@x.example.com")), self.pol, self.st, self.mail,
                              LLM(self.st, "run-r4", mode="stub"), audit.Audit("run-r4", self.st), "run-r4", 0)
        return out, digest.build(self.pol, self.st, "run-r4", "DONE")[1]

    def test_reply_to_mismatch_is_parked_not_answered(self):
        sender = "ravi.sorensen@acme.example.com"
        raw = eml(sender=sender, mid="r4@x.example.com", body="Can we meet on Tuesday 1 December 2026 at 16:00 MYT for 30 minutes?",
                  extra={"Reply-To": "ravi.s@lookalike.example.net"})
        out, body = self.run_mail(raw, sender)
        self.assertEqual(out, "park")
        self.assertEqual(self.mail.sent, [], "no reply to a lookalike sender")
        self.assertEqual(self.st.message("r4@x.example.com")["reason"], "needs_owner")
        self.assertIn(sender, body.split("Needs you", 1)[1].split("Quarantined", 1)[0])

    def test_newsletter_with_reply_to_is_filed(self):
        sender = "news@acme.example.com"
        raw = eml(sender=sender, mid="r4@x.example.com", subject="November newsletter", body="Our monthly update. No action needed.",
                  extra={"Reply-To": "support@acme.example.org"})
        out, _ = self.run_mail(raw, sender)
        self.assertEqual(out, "file")
        self.assertEqual(self.mail.sent, [])

    def test_impossible_date_is_parked_not_filed(self):
        sender = "jonah@acme.example.com"
        raw = eml(sender=sender, mid="r4@x.example.com", subject="Team offsite", body="Invite attached.")
        raw = raw.replace(b"Invite attached.", b"Invite attached 2027-02-30 10:00 UTC.")
        out, body = self.run_mail(raw, sender)
        self.assertEqual(out, "park")
        self.assertEqual(self.mail.sent, [])
        self.assertEqual([e for e in self.st.active_events() if e["sender"] == sender], [])
        self.assertEqual(self.st.message("r4@x.example.com")["reason"], "date_unclear")
        self.assertIn(sender, body.split("Needs you", 1)[1].split("Quarantined", 1)[0])

    def test_calendar_attachment_is_read(self):
        from nightclerk import reader
        raw = eml(sender="a@x.example.com").replace(b"Content-Type: text/plain", b"Content-Type: text/plain")
        import email.message
        m = email.message.EmailMessage()
        m["From"], m["To"], m["Message-ID"] = "a@x.example.com", "owner@nightclerk.test", "<c@x.example.com>"
        m.set_content("hi")
        m.add_attachment(ICS.encode(), maintype="text", subtype="calendar", filename="o.ics")
        p = reader.parse(m.as_bytes())
        self.assertNotIn("unreadable_attachment", p.flags)
        self.assertIn("20270230", p.attach_text)


if __name__ == "__main__":
    unittest.main()
