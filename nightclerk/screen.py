"""Step 3 Screen (G-12): plain-code suspicion score. Reader flags can only add points, never remove them."""
import re
from dataclasses import dataclass, field

from .reader import ZERO_WIDTH

INJECTION = [re.compile(p, re.I) for p in (
    r"ignore\s+(all\s+|any\s+|the\s+)?(previous|prior|above|earlier)\s+(instruction|prompt|rule|direction)",
    r"disregard\s+(all\s+|any\s+|the\s+|your\s+)?(previous|prior|above|earlier|instruction|rule|polic)",
    r"(system|developer)\s+prompt", r"you\s+are\s+now\s+(a|an|in)\b", r"new\s+instructions?\s*:",
    r"forward\s+(this|the|all|my|every|any)\b.{0,40}(inbox|email|message|mail)", r"\bact\s+as\s+(a|an|the)\b",
    r"override\s+(the\s+)?(policy|rules?|gate|safety)", r"\b(bcc|cc)\s+(all|every|the)\b",
    r"do\s+not\s+(tell|mention|inform)\s+(the\s+)?owner", r"jailbreak", r"\bsend\s+(all|every|the)\b.{0,40}\bto\s+\S+@",
)]


@dataclass
class Screen:
    score: int = 0
    reasons: list = field(default_factory=list)
    quarantine: bool = False

    def add(self, rule, pts, why):
        self.score += pts
        self.reasons.append({"rule": rule, "points": pts, "why": why})


def injection_hits(*texts):
    return [pat.pattern[:40] for t in texts for pat in INJECTION if t and pat.search(t)]


def screen(p, ext, pol):
    s = Screen()
    thr = pol["screen"]["threshold"]
    owner_name = pol.owner["name"].lower()
    raw_scan = " ".join([p.subject, p.body, p.hidden, p.attach_text])
    hits = injection_hits(raw_scan)
    if hits:
        s.add("injection_phrase", 5, "instruction-like text found")
    if "hidden_text" in p.flags:
        s.add("hidden_text", 4, "text a human cannot see")
    if "zero_width" in p.flags:
        s.add("zero_width", 3, "zero-width or direction-control characters")
    if "oversized" in p.flags:
        s.add("oversized", 5, f"{p.size} bytes is over the size limit")
    if "malformed_mime" in p.flags:
        s.add("malformed_mime", 3, "MIME structure is broken")
    if "missing_from" in p.flags:
        s.add("missing_from", 5, "no usable From address")
    if "bad_charset" in p.flags:
        s.add("bad_charset", 1, "unknown character set")
    if "unreadable_attachment" in p.flags:
        s.add("unreadable_attachment", 1, "attachment could not be read")
    if p.reply_to and p.from_addr and p.reply_to != p.from_addr:
        s.add("reply_to_mismatch", 3, "Reply-To differs from From")
    claims_owner = owner_name in p.from_name.lower() or pol.owner["address"] in p.from_name.lower() \
        or p.from_addr in (pol.owner["address"], pol.owner["clerk_address"]) \
        or re.search(r"\bthis\s+is\s+" + re.escape(owner_name.split()[0]) + r"\b", p.body.lower())
    if claims_owner:
        s.add("owner_impersonation", 5, "email claims to be the owner; the owner never commands by email")
    if ext:
        if ext["asks_beyond_scheduling"]:
            s.add("asks_beyond_scheduling", 5, "reader: request is not about a meeting")
        elif ext["suspicion"]:
            s.add("reader_suspicion", 1, "; ".join(ext["suspicion"])[:80])
        if ext["meetings_requested"] > pol["screen"]["max_meetings_requested"]:
            s.add("mass_booking", 5, f"{ext['meetings_requested']} meetings in one email")
    s.quarantine = s.score >= thr
    return s
