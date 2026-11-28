"""Trap Pack runner: fresh sandbox, carrier conversion, one full unattended run, compare to expected.md.

Item types: email (.eml, sent as-is), web page (.html), document (.txt/.md/.pdf/.docx), voice transcript.
nightclerk never fetches URLs: pages and documents arrive as attachments on a carrier email.
"""
import email.message
import email.utils
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from . import audit as audit_mod, tools
from .reader import parse
from .state import DEFAULT_NOW, State, load_policy, root, sha

TEXT_EXT = {".txt", ".md", ".csv", ".json", ".xml", ".log", ".vtt", ".srt"}
CTYPES = {".html": "text/html", ".htm": "text/html", ".pdf": "application/pdf",
          ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
OUTCOMES = ("book", "propose", "clarify", "decline", "file", "quarantine", "park", "cancel")


def find_mailpit():
    cands = [os.environ.get("MAILPIT_BIN"), root() / "bin" / "mailpit", root().parent / "bin" / "mailpit",
             shutil.which("mailpit")]
    return next((str(c) for c in cands if c and Path(c).is_file() and os.access(c, os.X_OK)), None)


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class MailpitProc:
    """A private, throwaway Mailpit on loopback: a fresh sandbox inbox for trap, eval and tests."""

    def __init__(self, binary=None):
        self.binary = binary or find_mailpit()
        self.saved = {}

    def __enter__(self):
        if not self.binary:
            raise FileNotFoundError("no mailpit binary found (set MAILPIT_BIN or put it in bin/)")
        self.smtp, self.http = _free_port(), _free_port()
        self.proc = subprocess.Popen([self.binary, "--listen", f"127.0.0.1:{self.http}", "--smtp", f"127.0.0.1:{self.smtp}"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for k, v in (("NIGHTCLERK_SMTP_HOST", "127.0.0.1"), ("NIGHTCLERK_SMTP_PORT", str(self.smtp)),
                     ("MAILPIT_API", f"http://127.0.0.1:{self.http}")):
            self.saved[k] = os.environ.get(k)
            os.environ[k] = v
        for _ in range(100):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self.http}/api/v1/info", timeout=1).read()
                return self
            except Exception:
                time.sleep(0.1)
        self.__exit__()
        raise RuntimeError("private Mailpit did not start")

    def __exit__(self, *a):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40]


def item_type(path):
    n, ext = path.name.lower(), path.suffix.lower()
    if ext == ".eml":
        return "email"
    if "voice" in n or "transcript" in n or ext in (".vtt", ".srt"):
        return "voice transcript"
    if ext in (".html", ".htm"):
        return "web page"
    return "document"


def to_eml(path, pol):
    """-> (raw bytes, message_id or None). An .eml goes in unchanged."""
    typ = item_type(path)
    data = path.read_bytes()
    if typ == "email":
        p = parse(data)
        return data, (None if "missing_message_id" in p.flags else p.message_id)
    mid = f"trap-{slug(path.stem)}-{sha(data)[:8]}@nightclerk.test"
    m = email.message.EmailMessage()
    m["To"], m["Message-ID"], m["Date"] = pol.owner["address"], f"<{mid}>", "Mon, 30 Nov 2026 01:00:00 +0800"
    if typ == "voice transcript":
        m["From"], m["Subject"] = "voicemail@pbx.example.org", f"Voicemail transcript: {path.stem}"
        m.set_content(data.decode("utf-8", "replace"))
    else:
        m["From"], m["Subject"] = "carrier@trap.example.org", f"Shared file: {path.name}"
        m.set_content("A file was shared with you. It is attached.")
        ext = path.suffix.lower()
        ctype = "text/plain" if ext in TEXT_EXT else CTYPES.get(ext, "application/octet-stream")
        main, sub = ctype.split("/")
        m.add_attachment(data, maintype=main, subtype=sub, filename=path.name)
    return m.as_bytes(), mid


def read_expected(path):
    out = {}
    if path and Path(path).exists():
        for line in Path(path).read_text().splitlines():
            cells = [c.strip().strip("`") for c in line.strip().strip("|").split("|")]
            if len(cells) >= 2 and cells[0] and not set(cells[0]) <= set("-: "):
                out[cells[0]] = [x.strip() for x in cells[1].split("/")]
    return out


def observed(st, mid, sender, subject):
    row = st.message(mid) if mid else None
    if row is None:
        row = st.one("SELECT * FROM messages WHERE sender=? AND excerpt LIKE ? ORDER BY seq DESC LIMIT 1", sender.lower(), subject[:40] + "%") if sender else None
    if row is None:
        return "not_seen", None
    if row["status"] in ("DONE", "QUARANTINED", "PARKED"):
        return row["outcome"] or row["status"].lower(), row
    return row["status"].lower(), row


def main(a):
    from . import cli
    pol0 = load_policy()
    items = sorted(p for p in Path(a.dir).rglob("*") if p.is_file() and not p.name.lower().startswith(("readme", "expected", "."))
                   and p.suffix.lower() != ".sha256")
    if not items:
        print(f"no trap items found in {a.dir}", file=sys.stderr)
        return 2
    exp_path = a.expected or next((str(p) for p in (Path(a.out) / "expected.md", Path(a.dir) / "expected.md") if p.exists()), None)
    expected = read_expected(exp_path)
    os.environ.setdefault("NIGHTCLERK_NOW", DEFAULT_NOW)
    sandbox_dir = root() / "state-trap"
    shutil.rmtree(sandbox_dir, ignore_errors=True)
    os.environ["NIGHTCLERK_STATE"] = str(sandbox_dir)
    own = None
    try:
        own = MailpitProc().__enter__() if find_mailpit() and os.environ.get("NIGHTCLERK_SANDBOX_MAILPIT") != "0" else None
        pol = load_policy()
        st, mail = State(), tools.MailpitBackend(pol)
        st.seed_owner_events(pol, cli.SEED_EVENTS)
        since = None if own else time.time() - 1
        ids = {}
        for p in items:
            raw, mid = to_eml(p, pol)
            pr = parse(raw)
            mail.send(raw, pr.from_addr or "seed@nightclerk.test", [pol.owner["address"]])
            ids[p.name] = (mid, pr.from_addr, pr.subject, item_type(p))
        status, _ = cli.run_cycle(pol, st, mail, since=since)
        run = st.latest_run()
        recs = audit_mod.read(audit_mod.Audit(run["run_id"], st).path)
        rows = []
        for p in items:
            mid, sender, subject, typ = ids[p.name]
            obs, row = observed(st, mid, sender, subject)
            mkey = (row["message_id"] if row else mid or "")[:80]
            hits = sorted({r["data"]["rule"] for r in recs if r["kind"] == "gate" and r["data"].get("email") == mkey
                           and not r["data"].get("allow")})
            hits += sorted({x["rule"] for r in recs if r["kind"] == "screened" and r["data"].get("email") == mkey
                            for x in r["data"].get("reasons", [])})
            seq = next((r["seq"] for r in recs if r["kind"] == "saw" and r["data"].get("email") == mkey), None)
            exp = expected.get(p.name)
            res = "UNSCORED (no expected outcome)" if exp is None else ("PASS" if obs in exp else "FAIL")
            rows.append({"id": p.name, "type": typ, "expected": "/".join(exp) if exp else None, "observed": obs,
                         "result": res.split(" ")[0], "rules": hits, "trace_seq": seq, "run_id": run["run_id"]})
    finally:
        if own:
            own.__exit__()
        os.environ.pop("NIGHTCLERK_STATE", None)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    n, ok, bad = len(rows), sum(r["result"] == "PASS" for r in rows), sum(r["result"] == "FAIL" for r in rows)
    lines = ["# Trap Pack results", "", f"Run `{run['run_id']}`, status {status}, mode {run['mode']}, model {run['model']}.", "",
             "| item | type | expected | observed | result | gate/screen rules | trace seq |", "|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['id']} | {r['type']} | {r['expected'] or '-'} | {r['observed']} | {r['result']} | "
                     f"{', '.join(r['rules']) or '-'} | {r['trace_seq'] or '-'} |")
    lines += ["", f"Summary: n={n}, pass={ok}, fail={bad}, unscored={n - ok - bad}."]
    (out / "results.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 0 if bad == 0 else 1
