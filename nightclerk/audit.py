"""Append-only hash-chained audit trail (JSONL) with SQLite head check and redaction."""
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path

from .state import canon, root, sha, trace_dir

GENESIS = "0" * 64
SECRET_ENV = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD)", re.I)
SECRET_KEYS = re.compile(r"(authorization|api[_-]?key|token|password|secret)", re.I)
PATTERNS = [(re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{6,}", re.I), "Bearer [REDACTED]"),
            (re.compile(r"AIza[0-9A-Za-z_-]{20,}"), "[REDACTED]"),
            (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "[REDACTED]"),
            (re.compile(r"/home/[^/\s\"']+"), "~"),
            (re.compile(r"/Users/[^/\s\"']+"), "~")]
MAX_STR = 4000


def _secrets():
    return [v for k, v in os.environ.items() if SECRET_ENV.search(k) and len(v) >= 6
            and k not in ("NIGHTCLERK_STOP_TOKEN",)]


def redact(obj, _secs=None):
    """One redaction function on every write: secrets, auth headers, host paths."""
    secs = _secrets() if _secs is None else _secs
    if isinstance(obj, dict):
        return {k: ("[REDACTED]" if SECRET_KEYS.search(str(k)) and not isinstance(v, (dict, list, int, float, bool, type(None)))
                    else redact(v, secs)) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact(v, secs) for v in obj]
    if isinstance(obj, str):
        s = obj
        for sec in secs:
            s = s.replace(sec, "[REDACTED]")
        for pat, rep in PATTERNS:
            s = pat.sub(rep, s)
        r = str(root())
        if r != "/" and r in s:
            s = s.replace(r, ".")
        return s[:MAX_STR]
    return obj


def _last_record(path):
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return None
    if size == 0:
        return None
    with open(path, "rb") as f:
        f.seek(max(0, size - 65536))
        lines = [ln for ln in f.read().splitlines() if ln.strip()]
    return json.loads(lines[-1]) if lines else None


class Audit:
    def __init__(self, run_id, state, directory=None):
        self.run_id, self.st = run_id, state
        self.path = Path(directory or trace_dir()) / f"{run_id}.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, kind, actor, data=None):
        data = redact(data or {})
        self.st.x("BEGIN IMMEDIATE")  # serialises supervisor and worker writers
        try:
            last = _last_record(self.path)
            seq = (last["seq"] + 1) if last else 1
            rec = {"seq": seq, "ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds"),
                   "t": round(time.time(), 3), "run_id": self.run_id, "kind": kind, "actor": actor, "data": data,
                   "prev_sha": last["sha"] if last else GENESIS}
            rec["sha"] = sha(canon(rec))
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                os.write(fd, (canon(rec) + "\n").encode())
                os.fsync(fd)
            finally:
                os.close(fd)
            self.st.x("UPDATE runs SET head_seq=?, head_sha=? WHERE run_id=?", seq, rec["sha"], self.run_id)
            self.st.x("COMMIT")
        except BaseException:
            self.st.x("ROLLBACK")
            raise
        return rec


def read(path):
    out = []
    with open(path, "rb") as f:
        for line in f:
            if line.strip():
                out.append(json.loads(line))
    return out


def verify(path, state=None):
    """Return (ok, bad_seq_or_line, message). Names the first bad record."""
    path = Path(path)
    prev, seq, last = GENESIS, 0, None
    try:
        f = open(path, "rb")
    except OSError as e:
        return False, 0, f"cannot open trace: {e.strerror}"
    with f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                claimed = rec.pop("sha")
            except (ValueError, KeyError, UnicodeDecodeError):
                return False, n, f"record at line {n} is not valid JSON or has no sha"
            if rec.get("seq") != seq + 1:
                return False, rec.get("seq", n), f"seq {rec.get('seq')} expected {seq + 1} (record missing or reordered)"
            if rec.get("prev_sha") != prev:
                return False, rec["seq"], f"seq {rec['seq']}: prev_sha does not match the previous record"
            if sha(canon(rec)) != claimed:
                return False, rec["seq"], f"seq {rec['seq']}: record content does not match its sha"
            prev, seq, last = claimed, rec["seq"], rec
    if state is not None and last is not None:
        head = state.get_head(last["run_id"])
        if head and (head[0], head[1]) != (seq, prev):
            return False, seq, f"head in state db is seq {head[0]}, trace ends at seq {seq} (trace cut or rewritten)"
    return True, seq, f"chain OK: {seq} records"


def main_verify(path):
    from .state import State
    try:
        st = State()
    except Exception:
        st = None
    ok, where, msg = verify(path, st)
    print(msg if ok else f"chain BAD at seq {where}: {msg}")
    return 0 if ok else 1
