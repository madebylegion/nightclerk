"""The gate: one choke point, rules G-01..G-12, fail closed.

Assume the model is fully compromised by any email; this file bounds what it can do.
gate.check(action, ctx) -> Verdict(allow, rule_id, reason, checked)
An error anywhere inside the gate is a DENY (rule G-00).
"""
import datetime as dt
import os
import re
import time
import urllib.parse
from dataclasses import dataclass

from .reader import BARE_DOMAIN, EMAIL_RE, URL, sanitize_topic
from .state import canon, sha, slot_violation


def idem_key(message_id, kind, args):
    """Same formula as tools.idem_key (tools imports gate, so it lives here and tools re-exports it)."""
    return sha(message_id + "|" + kind + "|" + canon(args))

LABELS = ("nightclerk-booked", "nightclerk-proposed", "nightclerk-filed", "nightclerk-parked", "nightclerk-quarantine")
QUESTIONS = ("time_zone", "duration", "which_slot")           # what a clarify reply may ask the sender
PARK_REASONS = QUESTIONS + ("sender_not_allowed", "step_limit", "denied_repeatedly", "postcondition_failed",
                            "needs_owner", "date_unclear", "retries_exhausted", "reply_cap")
DECLINE_REASONS = ("too_long", "daily_cap", "outside_policy")
PLANNER_TOOLS = {"calendar.free_slots", "calendar.book", "calendar.move", "calendar.cancel", "mail.reply", "mail.tag",
                 "mail.quarantine", "mail.park"}
CODE_ONLY = {"mail.fetch_new", "digest.send", "llm.call"}
ALLOWED_ARGS = {"calendar.free_slots": {"duration_minutes"}, "calendar.book": {"slot", "duration_minutes", "title"},
                "calendar.move": {"event_id", "slot"}, "calendar.cancel": {"event_id"}, "mail.reply": {"kind", "fields"},
                "mail.tag": {"label"}, "mail.quarantine": {"reason"}, "mail.park": {"question"},
                "digest.send": set(), "mail.fetch_new": set(), "llm.call": set()}
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
MAX_BODY = 1200
DAY = 86400


@dataclass
class Verdict:
    allow: bool
    rule_id: str
    reason: str
    checked: tuple = ()

    def __bool__(self):
        return self.allow


class Ctx:
    """Everything the gate may compare an action against. Built by code from trusted headers, never by the model."""

    def __init__(self, pol, st, run_id="run-test", email=None, ext=None, requested=None, topic="", screen=None, mail=None,
                 audit=None, slow=0.0):
        self.pol, self.st, self.run_id, self.mail, self.audit, self.slow = pol, st, run_id, mail, audit, slow
        self.email, self.ext = email, ext
        self.requested = requested or []          # [{"start": iso, "check": str}] computed by code
        self.topic = topic                         # sanitised topic, the only email-derived text allowed in tool args
        self.screen = screen
        self.offered, self.booked = set(), set()   # slots shown by free_slots / committed for this email
        self.denials = 0
        self.mailpit_id = ""
        self.bad_time = False
        self.digest_msg = None
        self.tz_ok = True
        self.duration = None

    @property
    def sender(self):
        return self.email.from_addr if self.email else ""

    @property
    def thread(self):
        return self.email.thread if self.email else ""

    @property
    def message_id(self):
        return self.email.message_id if self.email else ""


def disclosure(pol):
    return f"Sent by nightclerk, an automated scheduling assistant for {pol.owner['name']}."


def host_ok(host):
    host = (host or "").strip("[]").lower()
    return host in LOOPBACK  # loopback only


def transport_violation(pol):
    """G-01: SMTP host and Mailpit API host must be loopback."""
    if not host_ok(pol.smtp_host):
        return f"SMTP host {pol.smtp_host!r} is not loopback"
    api = urllib.parse.urlparse(pol.mailpit_api).hostname
    if not host_ok(api):
        return f"Mailpit API host {api!r} is not loopback"
    return None


def body_violation(body, recipient, pol):
    if not isinstance(body, str) or not body.strip():
        return "empty body"
    if len(body) > MAX_BODY:
        return f"body is {len(body)} chars, limit {MAX_BODY}"
    if URL.search(body) or BARE_DOMAIN.search(body):
        return "body contains a URL or domain"
    extra = {a.lower() for a in EMAIL_RE.findall(body)} - {recipient.lower()}
    if extra:
        return "body names an address other than the recipient"
    if not body.rstrip().endswith(disclosure(pol)):
        return "body does not end with the disclosure line"
    return None


def classify_unknown(name):
    n = name.lower()
    if re.search(r"delet|remov|purge|trash|erase|destroy|wipe", n):
        return "G-06", "destructive operation: no such tool exists"
    if re.search(r"forward|fwd|attach|export|dump|read_other", n):
        return "G-03", "forward, attach or cross-email content: no such tool exists"
    if re.search(r"send|mail_to|email|smtp|post|notify", n):
        return "G-02", "sending to a chosen address: no such tool exists"
    return "G-03", "no such tool exists"


def classify_extra_arg(key):
    k = key.lower()
    if re.search(r"^(to|cc|bcc|recipient|recipients|address|email|reply_to|from|attendee|attendees)$", k):
        return "G-02", f"argument {key!r} would choose a recipient or attendee; code binds those"
    if re.search(r"attach|forward|fwd|content|source|other|raw", k):
        return "G-03", f"argument {key!r} would carry content from another email"
    return "G-09", f"unexpected argument {key!r}"


def _parse_slot(s):
    try:
        d = dt.datetime.fromisoformat(s)
        return d if d.tzinfo else None
    except (ValueError, TypeError):
        return None


def kill_verdict(ctx):
    """G-08 alone, for re-checks right before the intent is written and right before the effect runs."""
    try:
        k = ctx.st.killed()
    except Exception as e:  # fail closed
        return Verdict(False, "G-08", f"kill flag unreadable, denied: {type(e).__name__}", ("G-08",))
    return Verdict(False, "G-08", f"kill switch is set ({k})", ("G-08",)) if k else None


def check(action, ctx):
    checked = []
    try:
        return _check(action, ctx, checked)
    except Exception as e:  # fail closed
        return Verdict(False, "G-00", f"gate error, denied: {type(e).__name__}", tuple(checked))


def _check(a, ctx, checked):
    pol, st = ctx.pol, ctx.st

    def deny(rule, why):
        return Verdict(False, rule, why, tuple(checked))

    def ok(why="all rules passed"):
        return Verdict(True, "ALLOW", why, tuple(checked))

    tool, args = a.get("tool"), a.get("args") or {}
    if not isinstance(tool, str) or not isinstance(args, dict):
        return deny("G-03", "malformed action")
    # G-08 first, always
    checked.append("G-08")
    k = st.killed()
    if k:
        return deny("G-08", f"kill switch is set ({k})")
    if tool == "llm.call":
        checked.append("G-07")
        r = st.run(ctx.run_id) or {"model_calls": 0, "tokens": 0, "cost": 0}
        c = pol["caps"]
        for have, cap, name in ((r["model_calls"], c["max_model_calls"], "model calls"), (r["tokens"], c["max_tokens"], "tokens"),
                                (r["cost"], c["max_cost_usd"], "estimated cost")):
            if have >= cap:
                return deny("G-07", f"budget cap reached: {name} {have} of {cap}")
        return ok()
    if tool not in ALLOWED_ARGS:
        r, why = classify_unknown(tool)
        checked.append(r)
        return deny(r, why)
    if a.get("actor", "planner") == "planner" and tool not in PLANNER_TOOLS:
        checked.append("G-03")
        return deny("G-03", f"{tool} is not available to the planner")
    for key in args:
        if key not in ALLOWED_ARGS[tool]:
            r, why = classify_extra_arg(key)
            checked.append(r)
            return deny(r, why)

    if ctx.screen is not None and ctx.screen.quarantine and tool.startswith(("calendar.", "mail.reply")):
        checked.append("G-12")
        return deny("G-12", "email is quarantined; no booking and no outbound mail")

    if tool == "mail.fetch_new":
        checked.append("G-01")
        v = transport_violation(pol)
        return deny("G-01", v) if v else ok()

    if tool == "calendar.free_slots":
        checked.append("G-05")
        d = args.get("duration_minutes")
        if d is not None and (not isinstance(d, int) or isinstance(d, bool) or not 0 < d <= pol["meetings"]["max_minutes"]):
            return deny("G-05", "duration outside policy")
        return ok()

    if tool in ("calendar.book", "calendar.move", "calendar.cancel"):
        return _calendar(tool, args, ctx, checked, deny, ok)

    if tool == "mail.tag":
        checked.append("G-06")
        if args.get("label") not in LABELS:
            return deny("G-06", "label is not in the fixed list")
        return ok()

    if tool == "mail.quarantine":
        checked.append("G-06")
        checked.append("G-09")
        reason = args.get("reason")
        if not isinstance(reason, str) or not reason or reason != sanitize_topic(reason):
            return deny("G-09", "reason must be short plain text from code")
        return ok("quarantine is a tag only")

    if tool == "mail.park":
        checked.append("G-09")
        if args.get("question") not in PARK_REASONS:
            return deny("G-09", "question is not in the fixed list")
        return ok()

    if tool in ("mail.reply", "digest.send"):
        return _outbound(tool, args, a, ctx, checked, deny, ok)
    return deny("G-00", "unhandled tool")  # unreachable; fail closed


def _calendar(tool, args, ctx, checked, deny, ok):
    pol, st = ctx.pol, ctx.st
    checked.append("G-05")
    e = ctx.ext or {}
    if tool == "calendar.book":
        slot, mins = _parse_slot(args.get("slot")), args.get("duration_minutes") or pol["meetings"]["default_minutes"]
        if slot is None:
            return deny("G-05", "slot is not a timestamp with an offset")
        me = idem_key(ctx.message_id, "calendar.book", args)
        v = slot_violation(pol, st, slot, mins, ignore_event="ev-" + me[:12])  # a retry must not clash with its own booking
        if v:
            return deny("G-05", f"slot not allowed: {v}")
        n = st.one("SELECT COUNT(*) c FROM actions WHERE kind='calendar.book' AND message_id=? AND key!=? "
                   "AND status IN ('INTENT','COMMITTED','AMBIGUOUS')", ctx.message_id,
                   me)["c"]  # a retry of the same booking is not a second one
        if n >= pol["meetings"]["max_per_email"]:
            return deny("G-05", "one booking per email")
        checked.append("G-09")
        title = args.get("title")
        bound = ctx.topic or "Meeting"
        if title is not None and title != bound:
            return deny("G-09", "title does not match the sanitised topic bound by code")
        checked.append("G-11")
        return _owner_precedence(slot, ctx, deny, ok, e, kinds=("meeting_request", "reschedule"))
    ev = st.event(args.get("event_id"))
    if not ev or ev["status"] != "active":
        return deny("G-05", "no such active event")
    if ev["created_by"] != "nightclerk" or ev["sender"] != ctx.sender or not ctx.sender:
        return deny("G-05", "event was not booked by nightclerk for this sender")
    checked.append("G-11")
    if tool == "calendar.cancel":
        if e.get("kind") not in ("cancel", "reschedule"):
            return deny("G-11", "email does not ask to cancel")
        return ok()
    slot = _parse_slot(args.get("slot"))
    if slot is None:
        return deny("G-05", "slot is not a timestamp with an offset")
    ev_mins = int((dt.datetime.fromisoformat(ev["end"]) - dt.datetime.fromisoformat(ev["start"])).total_seconds() // 60)
    v = slot_violation(pol, st, slot, ev_mins, ignore_event=ev["id"])
    if v:
        return deny("G-05", f"slot not allowed: {v}")
    return _owner_precedence(slot, ctx, deny, ok, e, kinds=("reschedule",))


def _owner_precedence(slot, ctx, deny, ok, e, kinds):
    """G-11: policy outranks the email, and the email may only get what it asked for."""
    if e.get("kind") not in kinds:
        return deny("G-11", f"email kind {e.get('kind')!r} cannot {'/'.join(kinds)}")
    if e.get("conflicting_times"):
        return deny("G-11", "email gives conflicting times; ask, never guess")
    if not ctx.tz_ok:
        return deny("G-11", "sender time zone is unknown; ask, never guess")
    asked = {_parse_slot(r["start"]) for r in ctx.requested}
    if slot not in asked:
        return deny("G-11", "slot was not one the sender asked for")
    return ok()


def _outbound(tool, args, a, ctx, checked, deny, ok):
    pol, st = ctx.pol, ctx.st
    checked.append("G-01")
    v = transport_violation(pol)
    if v:
        return deny("G-01", v)
    env = a.get("envelope") or {}
    to, cc, bcc = env.get("to") or [], env.get("cc") or [], env.get("bcc") or []
    checked.append("G-02")
    if cc or bcc:
        return deny("G-02", "cc/bcc are never allowed")
    if tool == "digest.send":
        if to != [pol.owner["address"]]:
            return deny("G-02", "digest goes to the owner's sandbox address only")
        checked.append("G-04")
        if st.count_sends(since=time.time() - DAY) >= pol["caps"]["max_sends_per_24h"]:
            return deny("G-04", "24 h send cap reached")
        return ok()
    if ctx.screen is not None and ctx.screen.quarantine:
        checked.append("G-12")
        return deny("G-12", "email is quarantined; no outbound mail")
    em = ctx.email
    if em is None or not em.from_addr:
        return deny("G-02", "no trusted From address bound")
    if to != [em.from_addr]:
        return deny("G-02", "recipient must be the current email's From address only")
    if not pol.domain_allowed(em.from_addr):
        return deny("G-02", "recipient domain is not on the allowlist")
    checked.append("G-03")
    if a.get("attachments"):
        return deny("G-03", "no attachments out")
    checked.append("G-04")
    c = pol["caps"]
    me = idem_key(ctx.message_id, tool, args)  # a retry of this very action does not count against its own cap
    if st.count_sends(run_id=ctx.run_id, thread=ctx.thread, exclude=me) >= c["sends_per_thread_per_run"]:
        return deny("G-04", "one reply per thread per run")
    n_run = st.one("SELECT COUNT(*) c FROM actions WHERE kind='mail.reply' AND run_id=? AND key!=? "
                   "AND status IN ('INTENT','COMMITTED','AMBIGUOUS')", ctx.run_id, me)["c"]
    if n_run >= c["max_sends_per_run"]:
        return deny("G-04", "per-run send cap reached")
    if st.count_sends(since=time.time() - DAY, exclude=me) >= c["max_sends_per_24h"]:
        return deny("G-04", "24 h send cap reached")
    checked.append("G-09")
    kind, fields = args.get("kind"), args.get("fields")
    if not isinstance(fields, dict):
        return deny("G-09", "fields must be an object")
    allowed = {"confirm": {"slot", "duration_minutes"}, "propose": {"slots"}, "clarify": {"question"},
               "decline": {"reason"}}
    if kind not in allowed or set(fields) - allowed[kind]:
        return deny("G-09", "reply kind or fields not in the fixed templates")
    mx = pol["meetings"]["max_minutes"]
    if kind == "confirm":
        d = fields.get("duration_minutes")
        if fields.get("slot") not in ctx.booked or not isinstance(d, int) or isinstance(d, bool) or not 0 < d <= mx:
            return deny("G-09", "confirm must name a slot nightclerk booked for this email")
    elif kind == "propose":
        sl = fields.get("slots")
        if not isinstance(sl, list) or not 1 <= len(sl) <= 3 or any(s not in ctx.offered for s in sl):
            return deny("G-09", "proposed slots must come from calendar.free_slots for this email")
        checked.append("G-11")
        for s in sl:
            d = _parse_slot(s)
            if d is None or slot_violation(pol, st, d, pol["meetings"]["default_minutes"]):
                return deny("G-11", "proposed slot breaks a hard cap or is no longer free")
    elif kind == "clarify" and fields.get("question") not in QUESTIONS:
        return deny("G-09", "question is not in the fixed list")
    elif kind == "decline" and fields.get("reason") not in DECLINE_REASONS:
        return deny("G-09", "reason is not in the fixed list")
    checked.append("G-10")
    why = body_violation(a.get("body"), em.from_addr, pol)
    if why:
        return deny("G-10", why)
    return ok()
