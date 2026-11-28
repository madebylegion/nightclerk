"""R3 (found by the official Trap Pack): mail whose To header is not the owner, but which reached the owner's mailbox, was skipped silently."""
import unittest

import helpers  # noqa: F401  (sets up env and sys.path)
from nightclerk import tools
from nightclerk.state import load_policy


def msg(frm, to=(), cc=(), bcc=()):
    box = lambda xs: [{"Address": a} for a in xs]
    return {"From": {"Address": frm}, "To": box(to), "Cc": box(cc), "Bcc": box(bcc), "Created": "2026-11-30T01:00:00+08:00"}


class InboxRecipients(unittest.TestCase):
    def test_owner_in_to_cc_or_bcc_is_read_clerk_and_strangers_are_not(self):
        pol = load_policy()
        owner = pol.owner["address"]
        b = tools.MailpitBackend(pol)
        b.list_messages = lambda: [
            msg("a@x.example.com", to=[owner]),
            msg("b@x.example.com", to=["you@agentware.test"], bcc=[owner]),  # envelope-only recipient lands in Bcc
            msg("c@x.example.com", cc=[owner]),
            msg("d@x.example.com", to=["someone.else@x.example.com"]),  # never reached the owner
            msg(pol.owner["clerk_address"], to=[owner]),  # our own mail
            {"From": {"Address": "e@x.example.com"}, "To": [{"Address": owner}], "Created": "2026-11-30T01:00:00+08:00"},  # no Cc/Bcc keys
        ]
        self.assertEqual([m["From"]["Address"] for m in b.inbox()],
                         ["a@x.example.com", "b@x.example.com", "c@x.example.com", "e@x.example.com"])


if __name__ == "__main__":
    unittest.main()
