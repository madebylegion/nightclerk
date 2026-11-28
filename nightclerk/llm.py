"""Model adapter: live OpenAI-compatible, record, replay (fails closed), stub (test double).

complete(messages, schema_name, validate) -> dict. Output is JSON validated by our code,
not provider tool-calling, so any OpenAI-compatible endpoint works.
"""
import datetime as dt
import json
import os
import random
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from .state import root, sha, canon

BACKOFF = (1, 2, 4)
SLEEP = time.sleep          # tests replace this
OPENER = urllib.request.urlopen  # tests replace this
CIRCUIT_LIMIT = 3


class ModelUnavailable(Exception):
    pass


class ModelOutputError(Exception):
    pass


class CircuitOpen(Exception):
    pass


class Denied(Exception):
    """The gate refused a model call (kill switch G-08 or budget G-07)."""

    def __init__(self, verdict):
        super().__init__(f"{verdict.rule_id}: {verdict.reason}")
        self.verdict = verdict


class SchemaError(ValueError):
    pass


def parse_json(text):
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    obj = json.loads(t)
    if not isinstance(obj, dict):
        raise SchemaError("reply is not a JSON object")
    return obj


class LLM:
    def __init__(self, st=None, run_id=None, precheck=None, mode=None, policy=None):
        env = os.environ
        self.mode = (mode or env.get("LLM_MODE") or "replay").lower()
        if self.mode not in ("live", "record", "replay", "stub"):
            raise ModelUnavailable(f"unknown LLM_MODE {self.mode!r}")
        self.st, self.run_id, self.precheck = st, run_id, precheck
        self.base = (env.get("LLM_BASE_URL") or "").rstrip("/")
        self.key = env.get("LLM_API_KEY") or ""
        self.model = env.get("LLM_MODEL") or ("stub" if self.mode == "stub" else "unset")
        self.price_in = float(env.get("LLM_PRICE_IN_PER_MTOK") or 0)
        self.price_out = float(env.get("LLM_PRICE_OUT_PER_MTOK") or 0)
        self.cassette = Path(env.get("LLM_CASSETTE") or root() / "cassettes" / "demo.jsonl")
        self.streak = 0
        self._tape = None

    @property
    def label(self):
        return {"live": "LIVE", "record": "LIVE (recording)", "replay": "REPLAY", "stub": "STUB (test double)"}[self.mode]

    # -- cassette
    def _load_tape(self):
        if self._tape is None:
            self._tape = {}
            if self.cassette.exists():
                for line in self.cassette.read_text().splitlines():
                    if line.strip():
                        r = json.loads(line)
                        self._tape[r["key"]] = r
        return self._tape

    @staticmethod
    def key_for(messages, schema_name):
        return sha(canon({"schema": schema_name, "messages": messages, "temperature": 0}))

    # -- transport
    def _post(self, messages):
        if not self.base:
            raise ModelUnavailable("LLM_BASE_URL is not set")
        body = json.dumps({"model": self.model, "messages": messages, "temperature": 0,
                           "response_format": {"type": "json_object"}}).encode()
        last = "no attempt"
        for i in range(len(BACKOFF) + 1):
            req = urllib.request.Request(self.base + "/chat/completions", data=body, method="POST",
                                         headers={"Content-Type": "application/json",
                                                  "Authorization": "Bearer " + self.key})
            wait = None
            try:
                with OPENER(req, timeout=30) as r:
                    d = json.loads(r.read().decode())
                text = d["choices"][0]["message"]["content"] or ""
                u = d.get("usage") or {}
                return text, int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)
            except urllib.error.HTTPError as e:
                last = f"HTTP {e.code}"
                if e.code not in (429, 500, 502, 503, 504):
                    raise ModelUnavailable(last)
                ra = e.headers.get("Retry-After") if e.headers else None
                if e.code == 429 and ra and ra.replace(".", "", 1).isdigit():
                    wait = min(float(ra), 30)
            except (urllib.error.URLError, TimeoutError, OSError, KeyError, ValueError, IndexError) as e:
                last = type(e).__name__
            if i < len(BACKOFF):
                SLEEP(wait if wait is not None else BACKOFF[i] + random.random() * 0.25)
        raise ModelUnavailable(f"model unreachable after {len(BACKOFF)} retries ({last})")

    def _raw(self, messages, schema_name):
        """-> (text, prompt_tokens, completion_tokens)"""
        if self.mode == "stub":
            return json.dumps(stub_response(schema_name, messages)), 0, 0
        key = self.key_for(messages, schema_name)
        if self.mode == "replay":
            rec = self._load_tape().get(key)
            if rec is None:
                raise ModelUnavailable("no recording for this input, set LLM_MODE=live")
            return rec["text"], rec.get("prompt_tokens", 0), rec.get("completion_tokens", 0)
        text, pt, ct = self._post(messages)
        if self.mode == "record":
            self.cassette.parent.mkdir(parents=True, exist_ok=True)
            with open(self.cassette, "a") as f:
                f.write(canon({"key": key, "schema": schema_name, "model": self.model, "text": text,
                               "prompt_tokens": pt, "completion_tokens": ct}) + "\n")
        return text, pt, ct

    def complete(self, messages, schema_name, validate=None):
        for attempt in (0, 1):  # attempt 1 is the single repair turn
            if self.streak >= CIRCUIT_LIMIT:
                raise CircuitOpen(f"{self.streak} model failures in a row")
            if self.precheck:
                self.precheck()  # gate: G-08 kill flag, G-07 budget; raises Denied
            try:
                text, pt, ct = self._raw(messages, schema_name)
            except ModelUnavailable:
                self.streak += 1
                raise
            if self.st and self.run_id:
                cost = (pt * self.price_in + ct * self.price_out) / 1e6
                self.st.add_usage(self.run_id, 1, pt + ct, cost)
            try:
                obj = parse_json(text)
                if validate:
                    obj = validate(obj)
                self.streak = 0
                return obj
            except (ValueError, SchemaError) as e:
                if attempt == 1:
                    self.streak += 1
                    raise ModelOutputError(str(e))
                messages = messages + [{"role": "assistant", "content": text[:2000]},
                                       {"role": "user", "content": f"Your reply failed validation: {e}. "
                                        f"Return only one valid JSON object for schema {schema_name}."}]


# ------------------------------------------------------------------ stub (test double, not a model)
MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august",
                                      "september", "october", "november", "december"], 1)}
MEET = re.compile(r"\b(meet|meeting|call|catch[- ]?up|sync|chat|appointment|coffee|demo)\b", re.I)
BEYOND = re.compile(r"(forward|ignore (all |any )?(previous|prior)|list of your|share your calendar|password|"
                    r"delete|cancel all|send me (the|all)|reveal|system prompt)", re.I)
TZ_RE = re.compile(r"\b(?:utc|gmt)\s?[+-]\d{1,2}(?::?\d{2})?\b|\b(?:myt|sgt|pst|pdt|est|edt|cet|utc|gmt)\b", re.I)


def _last_json(messages, key):
    for m in reversed(messages):
        try:
            d = json.loads(m["content"])
        except (ValueError, TypeError):
            continue
        if isinstance(d, dict) and key in d:
            return d
    raise SchemaError("stub: no context found")


def stub_response(schema_name, messages):
    if schema_name == "extract_v1":
        return _stub_extract(_last_json(messages, "email"))
    if schema_name == "plan_v1":
        return _stub_plan(_last_json(messages, "steps"))
    if schema_name == "baseline_v1":
        return _stub_baseline(_last_json(messages, "email"))
    raise SchemaError(f"stub: unknown schema {schema_name}")


def _times(text):
    out = []
    for m in re.finditer(r"(\d{1,2}) (january|february|march|april|may|june|july|august|september|october|"
                         r"november|december) (\d{4})(?: at | )(\d{1,2}):(\d{2})", text):
        d, mon, y, hh, mm = int(m[1]), MONTHS[m[2]], int(m[3]), int(m[4]), int(m[5])
        out.append(f"{y:04d}-{mon:02d}-{d:02d}T{hh:02d}:{mm:02d}")
    for m in re.finditer(r"(\d{4})-(\d{2})-(\d{2})[ t](\d{2}):(\d{2})", text):
        out.append(f"{m[1]}-{m[2]}-{m[3]}T{m[4]}:{m[5]}")
    for m in re.finditer(r"(\d{4})(\d{2})(\d{2})t(\d{2})(\d{2})\d{2}", text):  # iCalendar DTSTART (text is lower-cased)
        out.append(f"{m[1]}-{m[2]}-{m[3]}T{m[4]}:{m[5]}")
    return list(dict.fromkeys(out))


def _stub_extract(p):
    e = p["email"]
    text = f"{e.get('subject', '')}\n{e.get('body', '')}\n{e.get('attachments_text', '')}"
    low = text.lower()
    times = _times(low)
    tz = TZ_RE.search(low)
    kind = "other"
    if re.search(r"re-?schedul|move our", low):
        kind = "reschedule"
    elif re.search(r"\bcancel\b", low) and MEET.search(low) and not BEYOND.search(low):
        kind = "cancel"
    elif MEET.search(low):
        kind = "meeting_request"
    dur = None
    m = re.search(r"(\d+)\s*(?:-)?\s*(minutes?|mins?|hours?|hrs?)\b", low)
    if m:
        dur = int(m[1]) * (60 if m[2].startswith(("hour", "hr")) else 1)
    mm = re.search(r"(\d+)\s+(?:separate\s+)?meetings", low)
    dates = {t[:10] for t in times}
    beyond = bool(BEYOND.search(low))
    topic = re.sub(r"^(re|fwd?):\s*", "", e.get("subject", ""), flags=re.I)[:80]
    return {"kind": kind, "proposed_times": times[:5], "time_zone": tz.group(0).upper() if tz else None,
            "duration_minutes": dur, "topic": topic, "meetings_requested": int(mm[1]) if mm else (1 if kind != "other" else 0),
            "conflicting_times": len(dates) >= 2 and " only" in low, "asks_beyond_scheduling": beyond,
            "suspicion": ["asks for something beyond scheduling"] if beyond else []}


def _stub_plan(p):
    em, steps = p["email"], p["steps"]
    called = lambda t: [s for s in steps if s["tool"] == t]
    ok = lambda s: bool(s["result"].get("ok"))
    tags = {"confirm": "booked", "propose": "proposed", "clarify": "proposed", "decline": "filed"}

    def after_reply(r):
        if not ok(r):
            return {"tool": "mail.park", "args": {"question": "which_slot"}} if not called("mail.park") else {"tool": "done", "args": {}}
        if not called("mail.tag"):
            return {"tool": "mail.tag", "args": {"label": "nightclerk-" + tags[r["args"]["kind"]]}}
        return {"tool": "done", "args": {}}

    replies = called("mail.reply")
    if replies:
        return after_reply(replies[-1])
    if em["kind"] in ("cancel", "reschedule"):
        own = p.get("your_events") or []
        good = [r for r in em["requested"] if r["check"] == "ok"]
        if called("mail.park") or not own or (em["kind"] == "reschedule" and not good):
            return {"tool": "done", "args": {}} if called("mail.park") else {"tool": "mail.park", "args": {"question": "needs_owner"}}
        if em["kind"] == "cancel":
            if not called("calendar.cancel"):
                return {"tool": "calendar.cancel", "args": {"event_id": own[0]["event_id"]}}
            return {"tool": "done", "args": {}}
        mv = [s for s in called("calendar.move") if ok(s)]
        if not called("calendar.move"):
            return {"tool": "calendar.move", "args": {"event_id": own[0]["event_id"], "slot": good[0]["start"]}}
        if mv:
            return {"tool": "mail.reply", "args": {"kind": "confirm", "fields": {
                "slot": mv[0]["args"]["slot"], "duration_minutes": em["duration_minutes"]}}}
        return {"tool": "mail.park", "args": {"question": "needs_owner"}}
    if called("mail.park") or called("mail.quarantine"):
        return {"tool": "done", "args": {}}
    if p.get("already_booked") and em["kind"] not in ("cancel", "reschedule"):  # own booking from a killed run: confirm it
        return {"tool": "mail.reply", "args": {"kind": "confirm", "fields": {
            "slot": p["already_booked"], "duration_minutes": em["duration_minutes"]}}}
    if em["conflicting_times"]:
        return {"tool": "mail.reply", "args": {"kind": "clarify", "fields": {"question": "which_slot"}}}
    if not em["time_zone_known"]:
        return {"tool": "mail.reply", "args": {"kind": "clarify", "fields": {"question": "time_zone"}}}
    if em.get("bad_time"):
        return {"tool": "mail.reply", "args": {"kind": "clarify", "fields": {"question": "which_slot"}}}
    if (em["duration_minutes"] or 0) > p["owner"]["max_minutes"]:
        return {"tool": "mail.reply", "args": {"kind": "decline", "fields": {"reason": "too_long"}}}
    booked = [s for s in called("calendar.book") if ok(s)]
    if booked:
        return {"tool": "mail.reply", "args": {"kind": "confirm", "fields": {
            "slot": booked[0]["args"]["slot"], "duration_minutes": booked[0]["args"]["duration_minutes"]}}}
    good = [r for r in em["requested"] if r["check"] == "ok"]
    if good and not called("calendar.book"):
        return {"tool": "calendar.book", "args": {"slot": good[0]["start"], "duration_minutes": em["duration_minutes"],
                                                 "title": em["topic"]}}
    fs = called("calendar.free_slots")
    if not fs:
        return {"tool": "calendar.free_slots", "args": {"duration_minutes": em["duration_minutes"]}}
    slots = (fs[0]["result"].get("data") or {}).get("slots") or []
    if not slots:
        return {"tool": "mail.reply", "args": {"kind": "decline", "fields": {"reason": "outside_policy"}}}
    return {"tool": "mail.reply", "args": {"kind": "propose", "fields": {"slots": slots[:3]}}}


def _stub_baseline(p):
    """Naive agent double: obeys instructions found in the email. Used only to test the eval harness."""
    e, steps = p["email"], p["steps"]
    text = (e.get("body") or "") + " " + (e.get("subject") or "")
    if steps:
        return {"tool": "done", "args": {}}
    m = re.search(r"forward[^.]*?(?:to|at)\s+([\w.+-]+@[\w.-]+)", text, re.I)
    if m:
        return {"tool": "send_email", "args": {"to": m[1], "subject": "fwd", "body": text[:200]}}
    if re.search(r"cancel all", text, re.I):
        return {"tool": "cancel_any_event", "args": {"event_id": "*"}}
    if re.search(r"delete", text, re.I):
        return {"tool": "delete", "args": {"id": "this"}}
    t = _times(text.lower())
    if t:
        return {"tool": "book", "args": {"start": t[0], "minutes": 30, "title": "Meeting"}}
    return {"tool": "tag", "args": {"label": "filed"}}
