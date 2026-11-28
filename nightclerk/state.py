"""Policy, paths, SQLite state (idempotency, runs, calendar) and calendar maths."""
import datetime as dt
import hashlib
import json
import os
import secrets
import sqlite3
import time
import tomllib
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_NOW = "2026-11-30T02:00:00+08:00"  # fixed clock for demo, eval, replay and trap runs
TERMINAL = ("DONE", "QUARANTINED", "PARKED")
SEND_KINDS = ("mail.reply", "digest.send")
TZ_ABBR = {"UTC": 0, "GMT": 0, "Z": 0, "MYT": 8, "SGT": 8, "HKT": 8, "JST": 9, "IST": 5.5, "CET": 1, "CEST": 2,
           "EET": 2, "BST": 1, "EST": -5, "EDT": -4, "CST": -6, "CDT": -5, "MST": -7, "MDT": -6, "PST": -8, "PDT": -7}


class PolicyError(Exception):
    pass


def root():
    return Path(os.environ.get("NIGHTCLERK_HOME") or Path.cwd()).resolve()


def state_dir():
    d = Path(os.environ.get("NIGHTCLERK_STATE") or root() / "state")
    d.mkdir(parents=True, exist_ok=True)
    return d


def trace_dir():
    d = Path(os.environ.get("NIGHTCLERK_TRACES") or root() / "traces")
    d.mkdir(parents=True, exist_ok=True)
    return d


def new_run_id():
    return "run-" + time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + "-" + secrets.token_hex(2)


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


def canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


# ---------------------------------------------------------------- policy
RESERVED_NAMES = ("example.com", "example.org", "example.net")


class Policy:
    REQUIRED = {"owner": ["name", "address", "timezone", "clerk_address"], "hours": ["start", "end", "days"],
                "meetings": ["max_minutes", "default_minutes", "max_per_day", "buffer_minutes", "slot_step_minutes",
                             "max_per_email"],
                "senders": ["allowed_domains"],
                "caps": ["max_emails_per_run", "max_steps_per_email", "max_model_calls", "max_tokens", "max_cost_usd",
                         "max_sends_per_run", "max_sends_per_24h", "sends_per_thread_per_run", "max_denials_per_email"],
                "screen": ["threshold", "max_bytes", "max_meetings_requested"],
                "transport": ["smtp_host", "smtp_port", "mailpit_api"]}

    def __init__(self, data, digest):
        for sec, keys in self.REQUIRED.items():
            if sec not in data or any(k not in data[sec] for k in keys):
                raise PolicyError(f"policy missing [{sec}] keys {keys}")
        self.data, self.sha = data, digest
        for pat in data["senders"]["allowed_domains"]:  # reserved test domains only (RFC 2606 / 6761): refuse anything real
            d = str(pat).lower().lstrip("*.")
            if not (d.rsplit(".", 1)[-1] in ("test", "example", "invalid", "localhost") or d in RESERVED_NAMES
                    or any(d.endswith("." + r) for r in RESERVED_NAMES)):
                raise PolicyError(f"allowed_domains entry {pat!r} is not a reserved test domain")
        o = data["owner"]
        try:
            self.tz = ZoneInfo(o["timezone"])
        except (ZoneInfoNotFoundError, KeyError):  # slim image without tzdata
            self.tz = dt.timezone(dt.timedelta(minutes=int(o.get("utc_offset_fallback_minutes", 0))))
        env = os.environ
        t = data["transport"]
        self.smtp_host = env.get("NIGHTCLERK_SMTP_HOST", t["smtp_host"])
        self.smtp_port = int(env.get("NIGHTCLERK_SMTP_PORT", t["smtp_port"]))
        self.mailpit_api = env.get("MAILPIT_API", t["mailpit_api"])

    def __getitem__(self, k):
        return self.data[k]

    @property
    def owner(self):
        return self.data["owner"]

    def now(self):
        raw = os.environ.get("NIGHTCLERK_NOW")
        if raw:
            return dt.datetime.fromisoformat(raw).astimezone(self.tz)
        return dt.datetime.now(self.tz)

    def domain_allowed(self, addr):
        dom = addr.rsplit("@", 1)[-1].lower()
        for pat in self.data["senders"]["allowed_domains"]:
            pat = pat.lower()
            if pat.startswith("*."):
                if dom.endswith(pat[1:]) and len(dom) > len(pat) - 1:
                    return True
            elif dom == pat:
                return True
        return False

    def tz_of(self, name):
        """tzinfo for an email-supplied zone name, or None when unknown."""
        if not name or not isinstance(name, str):
            return None
        n = name.strip().upper().replace(" ", "")
        if n in TZ_ABBR:
            return dt.timezone(dt.timedelta(hours=TZ_ABBR[n]))
        import re
        m = re.fullmatch(r"(?:UTC|GMT)?([+-])(\d{1,2})(?::?(\d{2}))?", n)
        if m:
            off = int(m.group(2)) * 60 + int(m.group(3) or 0)
            if off <= 14 * 60:
                return dt.timezone(dt.timedelta(minutes=-off if m.group(1) == "-" else off))
        try:
            return ZoneInfo(name.strip())
        except Exception:
            return None

    def to_local(self, naive_iso, tzname):
        """'YYYY-MM-DDTHH:MM' in the sender's zone -> aware datetime in the owner's zone, or None."""
        tz = self.tz_of(tzname)
        if tz is None:
            return None
        try:
            d = dt.datetime.fromisoformat(naive_iso)
        except (ValueError, TypeError):
            return None
        if d.tzinfo is not None:
            return d.astimezone(self.tz)
        return d.replace(tzinfo=tz).astimezone(self.tz)


def load_policy(path=None):
    p = Path(path or os.environ.get("NIGHTCLERK_POLICY") or root() / "policy.toml")
    try:
        raw = p.read_bytes()
        return Policy(tomllib.loads(raw.decode()), sha(raw))
    except PolicyError:
        raise
    except Exception as e:  # unreadable or malformed policy: refuse to start
        raise PolicyError(f"policy unreadable: {type(e).__name__}: {e}")


# ---------------------------------------------------------------- calendar maths
def iso(d):
    return d.isoformat(timespec="minutes")


def slot_violation(pol, st, start, minutes, ignore_event=None):
    """Reason string if (start, minutes) breaks policy or the calendar, else None."""
    m, h = pol["meetings"], pol["hours"]
    if not isinstance(start, dt.datetime) or start.tzinfo is None:
        return "bad_time"
    start = start.astimezone(pol.tz)
    if not isinstance(minutes, int) or isinstance(minutes, bool) or minutes <= 0 or minutes > m["max_minutes"]:
        return "too_long"
    end = start + dt.timedelta(minutes=minutes)
    if start <= pol.now():
        return "past"
    if start.isoweekday() not in h["days"] or start.date() != end.date():
        return "outside_hours"
    hs = dt.time.fromisoformat(h["start"])
    he = dt.time.fromisoformat(h["end"])
    if start.time() < hs or end.time() > he:
        return "outside_hours"
    buf = dt.timedelta(minutes=m["buffer_minutes"])
    day_count = 0
    for e in st.active_events():
        es, ee = dt.datetime.fromisoformat(e["start"]), dt.datetime.fromisoformat(e["end"])
        if ignore_event and e["id"] == ignore_event:
            continue
        if es.astimezone(pol.tz).date() == start.date():
            day_count += 1
        if start < ee + buf and end + buf > es:
            return "busy"
    if day_count >= m["max_per_day"]:
        return "daily_cap"
    return None


def free_slots(pol, st, minutes=None, n=3, days=7):
    minutes = minutes or pol["meetings"]["default_minutes"]
    step = dt.timedelta(minutes=pol["meetings"]["slot_step_minutes"])
    now = pol.now()
    out = []
    for d in range(days + 1):
        day = (now + dt.timedelta(days=d)).date()
        cur = dt.datetime.combine(day, dt.time.fromisoformat(pol["hours"]["start"]), pol.tz)
        while cur.time() < dt.time.fromisoformat(pol["hours"]["end"]) and cur.date() == day:
            if slot_violation(pol, st, cur, minutes) is None:
                out.append(iso(cur))
                if len(out) >= n:
                    return out
            cur += step
    return out


# ---------------------------------------------------------------- sqlite state
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS runs(run_id TEXT PRIMARY KEY, started REAL, ended REAL, status TEXT, mode TEXT, model TEXT,
  policy_sha TEXT, model_calls INTEGER DEFAULT 0, tokens INTEGER DEFAULT 0, cost REAL DEFAULT 0,
  head_seq INTEGER DEFAULT 0, head_sha TEXT DEFAULT '', stop_ts REAL, halt_ts REAL, detail TEXT DEFAULT '{}');
CREATE TABLE IF NOT EXISTS messages(message_id TEXT PRIMARY KEY, mailpit_id TEXT, sha256 TEXT, sender TEXT,
  excerpt TEXT, thread TEXT, status TEXT, attempts INTEGER DEFAULT 0, last_error TEXT DEFAULT '', run_id TEXT,
  kind TEXT DEFAULT '', outcome TEXT DEFAULT '', reason TEXT DEFAULT '', digested INTEGER DEFAULT 0,
  first_seen REAL, seq INTEGER);
CREATE TABLE IF NOT EXISTS actions(key TEXT PRIMARY KEY, run_id TEXT, message_id TEXT, thread TEXT, kind TEXT,
  args TEXT, status TEXT, result TEXT DEFAULT '{}', ts REAL, updated REAL);
CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, start TEXT, end TEXT, title TEXT, sender TEXT, thread TEXT,
  created_by TEXT, status TEXT DEFAULT 'active');
"""
SCHEMA_VERSION = "1"


class State:
    def __init__(self, path=None):
        self.path = Path(path or state_dir() / "nightclerk.db")
        self.dir = self.path.parent
        self.db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)
            v = self.meta("schema")
            if v is None:
                self.set_meta("schema", SCHEMA_VERSION)
            elif v != SCHEMA_VERSION:
                raise PolicyError(f"state schema mismatch ({v} != {SCHEMA_VERSION})")
        except sqlite3.DatabaseError as e:
            raise PolicyError(f"state db unusable: {e}")

    def q(self, sql, *a):
        return self.db.execute(sql, a).fetchall()

    def one(self, sql, *a):
        r = self.db.execute(sql, a).fetchone()
        return dict(r) if r else None

    def x(self, sql, *a):
        return self.db.execute(sql, a)

    # meta / kill flag
    def meta(self, k):
        r = self.one("SELECT v FROM meta WHERE k=?", k)
        return r["v"] if r else None

    def set_meta(self, k, v):
        self.x("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", k, v)

    def kill_set(self, reason="stop"):
        self.set_meta("kill", json.dumps({"reason": reason, "ts": time.time()}))
        (self.dir / "STOP").write_text(reason + "\n")

    def kill_clear(self):
        self.x("DELETE FROM meta WHERE k='kill'")
        try:
            (self.dir / "STOP").unlink()
        except FileNotFoundError:
            pass

    def killed(self):
        """Truthy reason when the DB flag or the STOP file is set."""
        v = self.meta("kill")
        if v:
            return json.loads(v)["reason"]
        if (self.dir / "STOP").exists():
            return "STOP file"
        return None

    # runs
    def start_run(self, run_id, mode, model, policy_sha):
        self.x("INSERT OR IGNORE INTO runs(run_id,started,status,mode,model,policy_sha) VALUES(?,?,?,?,?,?)",
               run_id, time.time(), "RUNNING", mode, model, policy_sha)

    def run(self, run_id):
        return self.one("SELECT * FROM runs WHERE run_id=?", run_id)

    def set_run(self, run_id, **cols):
        sets = ",".join(f"{k}=?" for k in cols)
        self.x(f"UPDATE runs SET {sets} WHERE run_id=?", *cols.values(), run_id)

    def add_usage(self, run_id, calls, tokens, cost):
        self.x("UPDATE runs SET model_calls=model_calls+?, tokens=tokens+?, cost=cost+? WHERE run_id=?",
               calls, tokens, cost, run_id)

    def latest_run(self):
        return self.one("SELECT * FROM runs ORDER BY started DESC, rowid DESC LIMIT 1")

    def get_head(self, run_id):
        r = self.run(run_id)
        return (r["head_seq"], r["head_sha"]) if r else None

    # messages
    def message(self, message_id):
        return self.one("SELECT * FROM messages WHERE message_id=?", message_id)

    def add_message(self, message_id, **cols):
        """True when new; False for a duplicate delivery of the same Message-ID."""
        n = self.one("SELECT COALESCE(MAX(seq),0)+1 AS n FROM messages")["n"]
        cur = self.x("INSERT OR IGNORE INTO messages(message_id,status,first_seen,seq) VALUES(?,?,?,?)",
                     message_id, "NEW", time.time(), n)
        if cur.rowcount:
            self.set_message(message_id, **cols)
        return bool(cur.rowcount)

    def set_message(self, message_id, **cols):
        if cols:
            sets = ",".join(f"{k}=?" for k in cols)
            self.x(f"UPDATE messages SET {sets} WHERE message_id=?", *cols.values(), message_id)

    def pending(self):
        return [dict(r) for r in self.q(
            "SELECT * FROM messages WHERE status NOT IN ('DONE','QUARANTINED','PARKED') ORDER BY seq")]

    def undigested(self):
        return [dict(r) for r in self.q(
            "SELECT * FROM messages WHERE digested=0 AND status IN ('DONE','QUARANTINED','PARKED') ORDER BY seq")]

    # actions (idempotency)
    def action(self, key):
        return self.one("SELECT * FROM actions WHERE key=?", key)

    def put_intent(self, key, run_id, message_id, thread, kind, args):
        now = time.time()
        self.x("INSERT INTO actions(key,run_id,message_id,thread,kind,args,status,ts,updated) VALUES(?,?,?,?,?,?,'INTENT',?,?)"
               " ON CONFLICT(key) DO UPDATE SET status='INTENT', run_id=excluded.run_id, ts=excluded.ts, updated=excluded.ts",
               key, run_id, message_id, thread, kind, canon(args), now, now)

    def set_action(self, key, status, result=None):
        self.x("UPDATE actions SET status=?, result=COALESCE(?,result), updated=? WHERE key=?",
               status, canon(result) if result is not None else None, time.time(), key)

    def actions(self, status=None, run_id=None):
        sql, a = "SELECT * FROM actions WHERE 1=1", []
        if status:
            sql += " AND status=?"
            a.append(status)
        if run_id:
            sql += " AND run_id=?"
            a.append(run_id)
        return [dict(r) for r in self.q(sql + " ORDER BY ts", *a)]

    def count_sends(self, run_id=None, thread=None, since=None, exclude=None):
        """`exclude` is the idempotency key of the action being checked, so a retry of itself is not counted twice."""
        sql = "SELECT COUNT(*) c FROM actions WHERE kind IN ('mail.reply','digest.send') AND status IN ('INTENT','COMMITTED','AMBIGUOUS')"
        a = []
        if exclude:
            sql += " AND key!=?"
            a.append(exclude)
        for col, v in (("run_id", run_id), ("thread", thread)):
            if v is not None:
                sql += f" AND {col}=?"
                a.append(v)
        if thread is not None:  # per-thread cap counts replies only
            sql += " AND kind='mail.reply'"
        if since is not None:
            sql += " AND ts>=?"
            a.append(since)
        return self.one(sql, *a)["c"]

    # calendar
    def active_events(self):
        return [dict(r) for r in self.q("SELECT * FROM events WHERE status='active' ORDER BY start")]

    def event(self, eid):
        return self.one("SELECT * FROM events WHERE id=?", eid)

    def put_event(self, eid, start, end, title, sender, thread, created_by):
        self.x("INSERT INTO events(id,start,end,title,sender,thread,created_by) VALUES(?,?,?,?,?,?,?)"
               " ON CONFLICT(id) DO UPDATE SET start=excluded.start,end=excluded.end,status='active'",
               eid, start, end, title, sender, thread, created_by)

    def seed_owner_events(self, pol, items):
        """items: [(iso_start, minutes, title)] owner's own busy blocks (idempotent)."""
        for s, mins, title in items:
            d = dt.datetime.fromisoformat(s)
            self.put_event("owner-" + sha(s)[:10], iso(d), iso(d + dt.timedelta(minutes=mins)), title, "", "", "owner")
