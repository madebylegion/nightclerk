"""Shared test setup. Standard library only. Tests never touch the real state dir or a real network."""
import datetime as dt
import os
import shutil
import sys
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["NIGHTCLERK_HOME"] = str(ROOT)
os.environ["NIGHTCLERK_NOW"] = "2026-11-30T02:00:00+08:00"
os.environ["LLM_MODE"] = "stub"
for _k in ("NIGHTCLERK_SMTP_HOST", "NIGHTCLERK_SMTP_PORT", "MAILPIT_API", "NIGHTCLERK_POLICY"):
    os.environ.pop(_k, None)

from nightclerk import gate, reader, tools  # noqa: E402
from nightclerk.gate import Ctx  # noqa: E402
from nightclerk.screen import Screen  # noqa: E402
from nightclerk.state import State, iso, load_policy  # noqa: E402
from nightclerk.trap import find_mailpit  # noqa: E402

FIXTURES = ROOT / "fixtures" / "inbox"
HAVE_MAILPIT = find_mailpit() is not None


def eml(sender="priya.nair@acme.example.com", subject="Intro call", body="Can we meet?", mid="t1@acme.example.com",
        extra=None, to="owner@nightclerk.test"):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = sender, to, subject, f"<{mid}>"
    m["Date"] = "Mon, 30 Nov 2026 01:00:00 +0800"
    for k, v in (extra or {}).items():
        m[k] = v
    m.set_content(body)
    return m.as_bytes()


def ext(**kw):
    d = {"kind": "meeting_request", "proposed_times": [], "time_zone": "MYT", "duration_minutes": 30, "topic": "Intro call",
         "meetings_requested": 1, "conflicting_times": False, "asks_beyond_scheduling": False, "suspicion": []}
    d.update(kw)
    return d


class FakeMail:
    """Stands in for Mailpit so gate and idempotency tests need no network."""

    def __init__(self):
        self.sent, self.tags = [], []

    def send(self, raw, sender, rcpts):
        self.sent.append((raw, sender, list(rcpts)))

    def find(self, message_id):
        needle = f"<{message_id}>".encode()
        return {"MessageID": message_id} if any(needle in raw for raw, _, _ in self.sent) else None

    def tag(self, mp_id, label):
        self.tags.append((mp_id, label))


class Env(unittest.TestCase):
    """Temp state + traces per test, fixed clock (Mon 30 Nov 2026 02:00 MYT)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nctest-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        os.environ["NIGHTCLERK_STATE"] = str(self.tmp / "state")
        os.environ["NIGHTCLERK_TRACES"] = str(self.tmp / "traces")
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("NIGHTCLERK_STATE", "NIGHTCLERK_TRACES")])
        self.pol = load_policy()
        self.st = State()
        self.addCleanup(self.st.db.close)
        self.mail = FakeMail()

    def at(self, day, hh, mm=0):
        """iso string for 2026-12-<day> hh:mm in the owner's zone."""
        return iso(dt.datetime(2026, 12, day, hh, mm, tzinfo=self.pol.tz))

    def ctx(self, sender="priya.nair@acme.example.com", run_id="run-t", mid="t1@acme.example.com", requested=None,
            screen=None, topic="Intro call", **extkw):
        self.st.start_run(run_id, "STUB", "stub", self.pol.sha)
        p = reader.parse(eml(sender=sender, mid=mid))
        c = Ctx(self.pol, self.st, run_id, email=p, ext=ext(**extkw), requested=requested if requested is not None else
                [{"start": self.at(1, 14), "check": "ok"}], topic=topic, screen=screen or Screen(), mail=self.mail)
        c.mailpit_id = "mp-1"
        c.tz_ok, c.duration = True, 30
        return c

    def act(self, name, args, c, **over):
        a = tools.build_action(name, args, c)
        a.update(over)
        return a

    def verdict(self, name, args, c, **over):
        return gate.check(self.act(name, args, c, **over), c)

    def seed_owner(self):
        from nightclerk import cli
        self.st.seed_owner_events(self.pol, cli.SEED_EVENTS)

    def add_sends(self, n, run_id, thread_prefix="th", kind="mail.reply"):
        for i in range(n):
            self.st.put_intent(f"k-{run_id}-{thread_prefix}{i}", run_id, f"m{i}", f"{thread_prefix}{i}", kind, {})
            self.st.set_action(f"k-{run_id}-{thread_prefix}{i}", "COMMITTED")
