"""Tool layer: Mailpit (REST + SMTP) and the SQLite calendar.

Rule: a capability the job does not need does not exist. No delete, no forward, no send-to-address.
Every call goes: build action -> gate -> intent log -> effect -> committed log.
"""
import datetime as dt
import email.message
import email.utils
import json
import smtplib
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from . import gate
from .llm import Denied
from .gate import disclosure
from .state import canon, iso, sha, free_slots

BACKOFF = (1, 2, 4)
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # loopback only: http_proxy env must never see it
SLEEP = time.sleep
TAG_ONLY = ("mail.tag", "mail.quarantine", "mail.park")

SUBJECTS = {"confirm": "Meeting confirmed", "propose": "Meeting time options", "clarify": "A question about your meeting request",
            "decline": "About your meeting request"}
QUESTION_TEXT = {"time_zone": "Which time zone are the times you suggested in?",
                 "duration": "How long should the meeting be?",
                 "which_slot": "Which single time would you like? Please reply with one date and time."}
DECLINE_TEXT = {"too_long": "The meeting you asked for is longer than the owner's limit, so it cannot be booked.",
                "daily_cap": "The owner has no room left on that day, so it cannot be booked.",
                "outside_policy": "That request is outside the owner's scheduling rules, so it cannot be booked."}


@dataclass
class Result:
    ok: bool
    status: str                  # ok | committed | duplicate | denied | failed | ambiguous
    data: dict = field(default_factory=dict)
    verdict: object = None


def pause(secs):
    end = time.time() + secs
    while time.time() < end:
        time.sleep(min(0.1, max(0, end - time.time())))


class SendUncertain(Exception):
    """An SMTP error once the send began: the server may already have the mail. Never a plain FAILED."""


# ---------------------------------------------------------------- Mailpit
class MailpitBackend:
    def __init__(self, pol):
        self.pol = pol
        self.api = pol.mailpit_api.rstrip("/")

    def _http(self, path, method="GET", body=None, timeout=5):
        v = gate.transport_violation(self.pol)  # G-01 again at the wire, never disabled
        if v:
            raise PermissionError("G-01: " + v)
        req = urllib.request.Request(self.api + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json"})
        tries = len(BACKOFF) + 1 if method == "GET" else 1  # reads are safe to retry; writes wait for reconcile
        for i in range(tries):
            try:
                with OPENER.open(req, timeout=timeout) as r:
                    return r.read()
            except (urllib.error.URLError, TimeoutError, OSError):
                if i == tries - 1:
                    raise
                SLEEP(BACKOFF[i])

    def list_messages(self):
        """All messages, oldest first."""
        out, start = [], 0
        while True:
            d = json.loads(self._http(f"/api/v1/messages?start={start}&limit=200"))
            out += d["messages"]
            start += d["count"]
            if d["count"] == 0 or start >= d["total"]:
                break
        return list(reversed(out))

    def raw(self, mp_id):
        return self._http(f"/api/v1/message/{urllib.parse.quote(mp_id)}/raw")

    def find(self, message_id):
        q = urllib.parse.quote("message-id:" + message_id)
        try:
            for m in json.loads(self._http(f"/api/v1/search?query={q}"))["messages"]:
                if m["MessageID"] == message_id:
                    return m
        except (urllib.error.HTTPError, KeyError, ValueError):
            pass
        return next((m for m in self.list_messages() if m["MessageID"] == message_id), None)  # fallback: list scan

    def tag(self, mp_id, label):
        self._http("/api/v1/tags", "PUT", {"IDs": [mp_id], "Tags": [label]})

    def send(self, raw, sender, rcpts):
        v = gate.transport_violation(self.pol)
        if v:
            raise PermissionError("G-01: " + v)
        with smtplib.SMTP(self.pol.smtp_host, self.pol.smtp_port, timeout=10) as s:
            s.sendmail(sender, rcpts, raw)

    def inbox(self, since=None):
        """Mail addressed to the owner, not sent by the clerk, oldest first."""
        owner, clerk = self.pol.owner["address"], self.pol.owner["clerk_address"]
        out = []
        for m in self.list_messages():
            # To, Cc and Bcc: Mailpit lists envelope-only recipients under Bcc, so mail that reached the owner
            # with a different To header (alias, list) is still read instead of silently skipped.
            rcpts = [t["Address"].lower() for k in ("To", "Cc", "Bcc") for t in (m.get(k) or [])]
            if m["From"]["Address"].lower() == clerk or owner not in rcpts:
                continue
            if since is not None and dt.datetime.fromisoformat(m["Created"]).timestamp() < since:
                continue
            out.append(m)
        return out


# ---------------------------------------------------------------- reply rendering
def fmt_when(pol, s):
    d = dt.datetime.fromisoformat(s).astimezone(pol.tz)
    return f"{d:%A} {d.day} {d:%B %Y}, {d:%H:%M} {pol.owner['timezone']} (UTC{d:%z})"


def render_reply(pol, ctx, kind, fields):
    topic = ctx.topic or "your meeting"
    if kind == "confirm":
        txt = (f"Your meeting is booked for {fmt_when(pol, fields['slot'])}, {fields['duration_minutes']} minutes.\n"
               f"Topic: {topic}")
    elif kind == "propose":
        txt = ("The time you asked for is not available. These times are free:\n"
               + "\n".join(f"- {fmt_when(pol, s)}" for s in fields["slots"])
               + "\nReply with the one you prefer.")
    elif kind == "clarify":
        txt = QUESTION_TEXT[fields["question"]]
    else:
        txt = DECLINE_TEXT[fields["reason"]]
    return SUBJECTS[kind], f"Hello,\n\n{txt}\n\n{disclosure(pol)}\n"


idem_key = gate.idem_key


def msg_id_for(key):
    return f"{key[:32]}@nightclerk.test"


def build_message(pol, key, to, subject, body, reply_to_id=None):
    m = email.message.EmailMessage()
    m["From"], m["To"], m["Subject"] = pol.owner["clerk_address"], to, subject
    m["Message-ID"] = f"<{msg_id_for(key)}>"
    m["Date"] = email.utils.format_datetime(pol.now())
    m["Auto-Submitted"] = "auto-generated"
    m["X-Nightclerk"] = "1"
    if reply_to_id:
        m["In-Reply-To"] = f"<{reply_to_id}>"
        m["References"] = f"<{reply_to_id}>"
    m.set_content(body)
    return m.as_bytes()


def build_action(name, args, ctx, actor="planner"):
    """Pure: everything the gate and the effect need. Recipient and sender come from trusted headers, never args."""
    a = {"tool": name, "args": args if isinstance(args, dict) else {}, "actor": actor}
    pol = ctx.pol
    if name == "mail.reply" and ctx.email is not None:
        try:
            subject, body = render_reply(pol, ctx, args.get("kind"), args.get("fields") or {})
        except Exception:
            subject, body = "", ""  # bad fields: G-09 or G-10 denies; nothing is sent
        a.update(envelope={"to": [ctx.email.from_addr], "cc": [], "bcc": []}, subject=subject, body=body)
    elif name == "digest.send":
        subject, body = ctx.digest_msg
        a.update(envelope={"to": [pol.owner["address"]], "cc": [], "bcc": []}, subject=subject, body=body)
    return a


# ---------------------------------------------------------------- effects
def _event(a, key, ctx):
    args, pol = a["args"], ctx.pol
    slot = dt.datetime.fromisoformat(args["slot"]).astimezone(pol.tz)
    mins = args.get("duration_minutes") or pol["meetings"]["default_minutes"]
    return slot, mins, "ev-" + key[:12]


def do_effect(a, key, ctx):
    name, args, st = a["tool"], a["args"], ctx.st
    if name in ("mail.reply", "digest.send"):
        to = a["envelope"]["to"][0]
        raw = build_message(ctx.pol, key, to, a["subject"], a["body"],
                            ctx.email.message_id if name == "mail.reply" else None)
        try:
            ctx.mail.send(raw, ctx.pol.owner["clerk_address"], [to])
        except PermissionError:
            raise  # G-01 at the wire: raised before any connection
        except Exception as e:  # may have been accepted before the error: AMBIGUOUS, reconcile, never resend blind
            raise SendUncertain(f"{type(e).__name__}: {e}") from e
        return {"message_id": msg_id_for(key), "to": "bound-sender" if name == "mail.reply" else "owner"}
    if name == "calendar.book":
        slot, mins, eid = _event(a, key, ctx)
        st.put_event(eid, iso(slot), iso(slot + dt.timedelta(minutes=mins)), args.get("title") or ctx.topic or "Meeting",
                     ctx.sender, ctx.thread, "nightclerk")
        return {"event_id": eid, "start": iso(slot), "minutes": mins}
    if name == "calendar.move":
        ev = st.event(args["event_id"])
        slot = dt.datetime.fromisoformat(args["slot"]).astimezone(ctx.pol.tz)
        mins = int((dt.datetime.fromisoformat(ev["end"]) - dt.datetime.fromisoformat(ev["start"])).total_seconds() // 60)
        st.x("UPDATE events SET start=?, end=? WHERE id=?", iso(slot), iso(slot + dt.timedelta(minutes=mins)), ev["id"])
        return {"event_id": ev["id"], "start": iso(slot)}
    if name == "calendar.cancel":
        st.x("UPDATE events SET status='cancelled' WHERE id=?", args["event_id"])
        return {"event_id": args["event_id"]}
    if name in TAG_ONLY:  # quarantine is a tag only: nothing is deleted or moved
        label = args["label"] if name == "mail.tag" else ("nightclerk-quarantine" if name == "mail.quarantine" else "nightclerk-parked")
        if ctx.mailpit_id:
            ctx.mail.tag(ctx.mailpit_id, label)
        return {"label": label}
    raise ValueError("no effect for " + name)


def observable(row, st, backend):
    """True when the effect of this action can be seen in Mailpit or the calendar. Tags count as not observable."""
    k, key, args = row["kind"], row["key"], json.loads(row["args"])
    if k in ("mail.reply", "digest.send"):
        return backend.find(msg_id_for(key)) is not None
    if k == "calendar.book":
        ev = st.event("ev-" + key[:12])
        return bool(ev and ev["status"] == "active")
    if k == "calendar.cancel":
        ev = st.event(args["event_id"])
        return bool(ev and ev["status"] == "cancelled")
    if k == "calendar.move":
        ev = st.event(args["event_id"])
        return bool(ev and ev["start"] == iso(dt.datetime.fromisoformat(args["slot"])))
    return False  # tags are idempotent; redoing is safe


def reconcile(row, st, backend):
    """AMBIGUOUS/stale INTENT -> COMMITTED if the effect is observable, else FAILED (safe to redo). Never a blind resend."""
    found = observable(row, st, backend)
    st.set_action(row["key"], "COMMITTED" if found else "FAILED", {"reconciled": True, "found": found})
    return "COMMITTED" if found else "FAILED"


def mark_stale_intents(st, run_id=None):
    rows = [r for r in st.actions("INTENT") if run_id is None or r["run_id"] == run_id]
    for r in rows:
        st.set_action(r["key"], "AMBIGUOUS")
    return [r["key"] for r in rows]


def reconcile_all(st, backend, audit_for=None):
    mark_stale_intents(st)
    out = []
    for r in st.actions("AMBIGUOUS"):
        outcome = reconcile(r, st, backend)
        out.append((r["key"], r["kind"], outcome))
        if audit_for:
            audit_for(r["run_id"]).write("reconciled", "supervisor", {"key": r["key"][:16], "kind": r["kind"], "outcome": outcome})
    return out


def _log(ctx, kind, actor, data):
    if ctx.audit:
        ctx.audit.write(kind, actor, data)


def call(name, args, ctx, actor="planner"):
    """gate first, then intent log, then effect."""
    a = build_action(name, args, ctx, actor)
    v = gate.check(a, ctx)
    safe_args = {k: val for k, val in a["args"].items()} if name != "mail.reply" else a["args"]
    _log(ctx, "gate", "gate", {"email": ctx.message_id[:80], "tool": name, "args": safe_args, "allow": v.allow,
                               "rule": v.rule_id, "reason": v.reason, "checked": list(v.checked)})
    if not v.allow:
        if v.rule_id == "G-08":
            raise Denied(v)  # kill switch: stop the worker loop at once
        return Result(False, "denied", {"rule": v.rule_id, "reason": v.reason}, v)
    if name == "calendar.free_slots":
        mins = args.get("duration_minutes") or ctx.pol["meetings"]["default_minutes"]
        slots = free_slots(ctx.pol, ctx.st, mins)
        ctx.offered.update(slots)
        return Result(True, "ok", {"slots": slots}, v)
    st = ctx.st
    key = idem_key(ctx.message_id if name != "digest.send" else ctx.run_id, name, a["args"])
    row = st.action(key)
    if row and row["status"] in ("INTENT", "AMBIGUOUS"):
        outcome = reconcile(row, st, ctx.mail)
        _log(ctx, "reconciled", "tool", {"key": key[:16], "kind": name, "outcome": outcome})
        row = st.action(key)
    if row and row["status"] == "COMMITTED":
        res = json.loads(row["result"] or "{}")
        _after(name, a, res, ctx)
        _log(ctx, "reconciled", "tool", {"key": key[:16], "kind": name, "outcome": "already_committed_no_new_action"})
        return Result(True, "duplicate", res, v)
    kv = gate.kill_verdict(ctx)  # STOP may land between the gate and the intent log: check again, write nothing
    if kv is not None:  # (a Verdict is falsy when it denies)
        _log(ctx, "gate", "gate", {"email": ctx.message_id[:80], "tool": name, "allow": False, "rule": "G-08",
                                   "reason": kv.reason + " (re-check before intent)", "checked": ["G-08"]})
        raise Denied(kv)
    st.put_intent(key, ctx.run_id, ctx.message_id, ctx.thread, name, a["args"])
    _log(ctx, "intent", "tool", {"key": key[:16], "kind": name, "email": ctx.message_id[:80]})
    kv = gate.kill_verdict(ctx)  # and once more right before the effect; an intent with no effect is not an action
    if kv is not None:
        st.set_action(key, "FAILED", {"error": "killed_before_effect"})
        _log(ctx, "failed", "tool", {"key": key[:16], "kind": name, "error": "killed_before_effect", "rule": "G-08"})
        raise Denied(kv)
    try:
        res = do_effect(a, key, ctx)
        if ctx.slow and name not in TAG_ONLY:
            pause(ctx.slow)  # widens the in-flight window so STOP can land between effect and COMMITTED
        st.set_action(key, "COMMITTED", res)
    except SendUncertain as e:
        res = _settle_uncertain(key, name, e, v, ctx)
        if isinstance(res, Result):
            return res
    except Exception as e:
        st.set_action(key, "FAILED", {"error": type(e).__name__})
        _log(ctx, "failed", "tool", {"key": key[:16], "kind": name, "error": f"{type(e).__name__}: {e}"})
        return Result(False, "failed", {"error": type(e).__name__}, v)
    _after(name, a, res, ctx)
    _log(ctx, "committed", "tool", {"key": key[:16], "kind": name, "result": res})
    return Result(True, "committed", res, v)


def _settle_uncertain(key, name, e, v, ctx):
    """AMBIGUOUS first (durable), then look in Mailpit. Found -> COMMITTED, absent -> FAILED. Look fails -> stay AMBIGUOUS."""
    st = ctx.st
    st.set_action(key, "AMBIGUOUS", {"error": type(e).__name__})
    _log(ctx, "ambiguous", "tool", {"key": key[:16], "kind": name, "error": str(e)[:200]})
    try:
        outcome = reconcile(st.action(key), st, ctx.mail)
    except Exception:
        return Result(False, "ambiguous", {"error": type(e).__name__}, v)
    _log(ctx, "reconciled", "tool", {"key": key[:16], "kind": name, "outcome": outcome})
    if outcome != "COMMITTED":
        return Result(False, "failed", {"error": type(e).__name__}, v)
    return {"message_id": msg_id_for(key), "to": "bound-sender" if name == "mail.reply" else "owner", "reconciled": True}


def _after(name, a, res, ctx):
    """Runs after a fresh commit and after a cached one, so a re-run ends in the same state."""
    if name in ("calendar.book", "calendar.move"):
        ctx.booked.add(res["start"])
    elif name == "mail.quarantine":
        ctx.st.set_message(ctx.message_id, status="QUARANTINED", reason=a["args"]["reason"], outcome="quarantine")
    elif name == "mail.park":
        ctx.st.set_message(ctx.message_id, status="PARKED", reason=a["args"]["question"], outcome="park")
