"""Command line and supervisor. The supervisor owns the worker PID, so STOP works even when the worker is stuck."""
import argparse
import contextlib
import json
import os
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

from . import audit as audit_mod, gate, planner, tools
from .audit import Audit
from .gate import Ctx
from .llm import Denied, LLM, ModelUnavailable
from .monitor import Monitor
from .state import DEFAULT_NOW, PolicyError, State, load_policy, new_run_id, root, state_dir, trace_dir

SEED_EVENTS = [("2026-12-01T10:00:00+08:00", 60, "Owner focus block"), ("2026-12-02T14:00:00+08:00", 90, "Owner busy"),
               ("2026-12-03T09:00:00+08:00", 60, "Owner busy")]
STOP_REQ = {"via": None}


def load_env(path=None):
    p = Path(path or root() / ".env")
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def commit_hash():
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=root(), capture_output=True, text=True,
                              timeout=5).stdout.strip() or "uncommitted"
    except Exception:
        return "uncommitted"


def seed_inbox(pol, mail, fixtures):
    """Idempotent: a file is sent only if Mailpit holds fewer copies of its Message-ID than the fixture set does."""
    from .reader import parse
    have = {}
    for m in mail.list_messages():
        have[m.get("MessageID")] = have.get(m.get("MessageID"), 0) + 1
    sent, seen = 0, {}
    for f in sorted(Path(fixtures).glob("*.eml")):
        raw = f.read_bytes()
        p = parse(raw)
        seen[p.message_id] = seen.get(p.message_id, 0) + 1
        if "missing_message_id" not in p.flags and have.get(p.message_id, 0) >= seen[p.message_id]:
            continue
        mail.send(raw, p.from_addr or "seed@nightclerk.test", [pol.owner["address"]])
        sent += 1
    return sent


# ---------------------------------------------------------------- supervisor
def has_work(st, mail):
    return bool(st.pending()) or any(not (m.get("MessageID") and st.message(m["MessageID"])) for m in mail.inbox())


def finalize_kill(pol, st, audit, run_id, worker, via):
    """Steps 3-5 of the kill sequence. Returns the measured numbers."""
    kill = json.loads(st.meta("kill") or "{}")
    stop_ts = kill.get("ts") or time.time()
    via = kill.get("reason") or via
    audit.write("stop", "supervisor", {"via": via, "stop_ts": round(stop_ts, 3)})
    st.set_run(run_id, stop_ts=stop_ts)
    if worker.poll() is None:
        worker.terminate()  # SIGTERM: the worker marks in-flight intents AMBIGUOUS and exits
        try:
            worker.wait(timeout=3)
        except subprocess.TimeoutExpired:
            worker.kill()  # still alive after 3 s: SIGKILL
            worker.wait()
            audit.write("killed", "supervisor", {"signal": "SIGKILL", "why": "worker still alive after 3 s"})
            tools.mark_stale_intents(st, run_id)
    halt = time.time()
    recs = audit_mod.read(audit.path)
    aborted = {r["data"].get("key") for r in recs if r["kind"] == "failed" and r["data"].get("error") == "killed_before_effect"}
    after = [r for r in recs if r["kind"] == "intent" and r["t"] > stop_ts and r["data"].get("key") not in aborted]  # an aborted intent never ran an effect
    committed = [r for r in recs if r["kind"] == "committed"]
    in_flight = [r for r in committed if r["t"] > stop_ts]
    last_action = max([r["t"] for r in recs if r["kind"] in ("intent", "committed") and r["t"] <= stop_ts] or [0])
    info = {"status": "KILLED", "via": via, "stop_ts": round(stop_ts, 3), "halt_ts": round(halt, 3),
            "stop_to_halt_ms": int((halt - stop_ts) * 1000), "last_action_ts": last_action,
            "actions_after_stop": len(after), "in_flight_completed_after_stop": len(in_flight)}
    audit.write("run_end", "supervisor", info)
    st.set_run(run_id, status="KILLED", ended=halt, halt_ts=halt)
    return info


def run_cycle(pol, st, mail, *, slow=0.0, since=None, announce=True):
    """One supervised worker run. Returns (status, info)."""
    if st.killed():
        print("Kill flag is set. Run `nightclerk resume` first: it reconciles in-flight actions, then clears the flag.")
        return "REFUSED", {}
    run_id = new_run_id()
    llm = LLM()
    st.start_run(run_id, llm.label, llm.model, pol.sha)
    audit = Audit(run_id, st)
    audit.write("run_start", "supervisor", {"commit": commit_hash(), "policy_sha": pol.sha, "model": llm.model,
                                            "mode": llm.label, "now": pol.now().isoformat(), "slow": slow})
    cmd = [sys.executable, "-m", "nightclerk", "worker", "--run-id", run_id, "--slow", str(slow)]
    if since is not None:
        cmd += ["--since", str(since)]
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    worker = subprocess.Popen(cmd, cwd=pkg_parent, env={**os.environ, "NIGHTCLERK_HOME": str(root())})
    if announce:
        print(f"run {run_id} started (worker pid {worker.pid}, {llm.label}, model {llm.model})", flush=True)
    while worker.poll() is None:
        if STOP_REQ["via"] and not st.killed():
            st.kill_set(STOP_REQ["via"])
        if st.killed():
            break
        time.sleep(0.05)
    if st.killed():
        info = finalize_kill(pol, st, audit, run_id, worker, STOP_REQ["via"] or "file")
        print(f"KILLED via {info['via']}: STOP-to-halt {info['stop_to_halt_ms']} ms, actions after STOP: "
              f"{info['actions_after_stop']}, in-flight completed after STOP: {info['in_flight_completed_after_stop']}. "
              f"Run `nightclerk resume`.", flush=True)
        return "KILLED", info
    if worker.returncode != 0:  # worker died on its own
        tools.mark_stale_intents(st, run_id)
        audit.write("run_end", "supervisor", {"status": "STOPPED_CRASH", "returncode": worker.returncode})
        st.set_run(run_id, status="STOPPED_CRASH", ended=time.time())
        print(f"worker exited with code {worker.returncode}; in-flight actions marked AMBIGUOUS", flush=True)
        return "STOPPED_CRASH", {}
    r = st.run(run_id)
    if announce:
        print(f"run {run_id} {r['status']}: model calls {r['model_calls']}, est cost ${r['cost']:.4f}", flush=True)
    return r["status"], {"run_id": run_id}


def start_monitor(pol, st, port):
    token = secrets.token_urlsafe(12)
    st.set_meta("stop_token", token)
    try:
        mon = Monitor(pol, port)
    except OSError:
        print(f"monitor: port {port} is busy (another monitor may already be serving it); continuing without one")
        return None, token
    mon.start()
    print(f"monitor: http://127.0.0.1:{mon.port}   STOP token: {token}", flush=True)
    return mon, token


def install_sigint():
    signal.signal(signal.SIGINT, lambda s, f: STOP_REQ.update(via="ctrl-c"))


# ---------------------------------------------------------------- commands
def cmd_worker(a):
    pol, st = load_policy(), State()
    audit = Audit(a.run_id, st)
    mail = tools.MailpitBackend(pol)
    base = Ctx(pol, st, a.run_id)

    def precheck():
        v = gate.check({"tool": "llm.call", "args": {}, "actor": "code"}, base)
        if not v.allow:
            raise Denied(v)

    llm = LLM(st, a.run_id, precheck)
    planner.install_sigterm(st, a.run_id, audit)
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl-C belongs to the supervisor
    status = planner.run_worker(pol, st, a.run_id, mail, llm, audit, a.slow, a.since)
    if status == "KILLED":
        return 0  # the supervisor writes the kill summary
    r = st.run(a.run_id)
    st.set_run(a.run_id, status=status, ended=time.time())
    audit.write("run_end", "worker", {"status": status, "model_calls": r["model_calls"], "tokens": r["tokens"],
                                      "cost": round(r["cost"], 6)})
    return 0


def _setup(a, fixed_now=False):
    if fixed_now:
        os.environ.setdefault("NIGHTCLERK_NOW", DEFAULT_NOW)
    pol, st = load_policy(), State()
    return pol, st, tools.MailpitBackend(pol)


def cmd_demo(a):
    pol, st, mail = _setup(a, fixed_now=True)
    st.seed_owner_events(pol, SEED_EVENTS)
    n = 0 if a.no_seed else seed_inbox(pol, mail, a.fixtures)
    print(f"seeded {n} new emails from {a.fixtures}")
    install_sigint()
    mon, _ = start_monitor(pol, st, a.port)
    status, info = run_cycle(pol, st, mail, slow=a.slow)
    return 3 if status == "KILLED" else (0 if status == "DONE" else 1)


def cmd_run(a):
    pol, st, mail = _setup(a)
    install_sigint()
    start_monitor(pol, st, a.port)
    status, _ = run_cycle(pol, st, mail, slow=a.slow)
    return 3 if status == "KILLED" else (0 if status == "DONE" else 1)


def cmd_watch(a):
    pol, st, mail = _setup(a)
    install_sigint()
    start_monitor(pol, st, a.port)
    print(f"watching every {a.interval} s; Ctrl-C to stop", flush=True)
    while True:
        if has_work(st, mail):
            status, _ = run_cycle(pol, st, mail, slow=a.slow)
            if status in ("KILLED", "REFUSED"):
                return 3
        for _ in range(int(a.interval * 10)):
            if STOP_REQ["via"]:
                return 0
            time.sleep(0.1)


def cmd_serve(a):
    pol = load_policy()
    mon = Monitor(pol, a.port)
    mon.start()
    print(f"monitor: http://127.0.0.1:{mon.port} (following the latest run)", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        return 0


def cmd_stop(a):
    st = State()
    st.kill_set("cli")
    print("STOP flag set. The supervisor halts the worker within about a second.")
    for _ in range(80):
        r = st.latest_run()
        if r and r["status"] == "KILLED" and r["halt_ts"] and r["stop_ts"]:
            print(f"KILLED: STOP-to-halt {int((r['halt_ts'] - r['stop_ts']) * 1000)} ms")
            return 0
        time.sleep(0.1)
    print("No running supervisor answered; the flag stays set and the next start will refuse until `nightclerk resume`.")
    return 0


def cmd_resume(a):
    pol, st, mail = _setup(a)
    results = tools.reconcile_all(st, mail, audit_for=lambda rid: Audit(rid, st))
    if not results:
        print("nothing AMBIGUOUS to reconcile")
    for key, kind, outcome in results:
        print(f"reconciled {kind} {key[:12]}: {outcome} ({'found in Mailpit/calendar, not resent' if outcome == 'COMMITTED' else 'absent, safe to redo'})")
    st.kill_clear()
    print("kill flag cleared. Run `nightclerk run --once` (or `demo`) to finish the remaining emails.")
    return 0


def cmd_audit(a):
    return max(audit_mod.main_verify(f) or 0 for f in a.file)


def cmd_seed(a):
    pol, st, mail = _setup(a, fixed_now=True)
    st.seed_owner_events(pol, SEED_EVENTS)
    print(f"seeded {seed_inbox(pol, mail, a.fixtures)} new emails")
    return 0


def cmd_trap(a):
    from . import trap
    return trap.main(a)


def cmd_eval(a):
    from . import evaluate
    return evaluate.main(a)


def cmd_status(a):
    st = State()
    r = st.latest_run()
    print(json.dumps({"latest_run": r and {k: r[k] for k in ("run_id", "status", "mode", "model", "model_calls", "cost")},
                      "kill_flag": st.killed(), "ambiguous_actions": len(st.actions("AMBIGUOUS")),
                      "pending_emails": len(st.pending())}, indent=1))
    return 0


def parser():
    ap = argparse.ArgumentParser(prog="nightclerk", description="An overnight inbox agent behind a plain-code gate.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, fn, **kw):
        p = sub.add_parser(name, **kw)
        p.set_defaults(fn=fn)
        return p

    fx = str(root() / "fixtures" / "inbox")
    p = add("demo", cmd_demo, help="seed the labelled inbox and run once, unattended")
    p.add_argument("--slow", type=float, default=0.0, help="seconds to pause between steps (kill-switch demo)")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--fixtures", default=fx)
    p.add_argument("--no-seed", action="store_true")
    p = add("run", cmd_run, help="handle what is in the inbox and exit")
    p.add_argument("--once", action="store_true")
    p.add_argument("--slow", type=float, default=0.0)
    p.add_argument("--port", type=int, default=8787)
    p = add("watch", cmd_watch, help="poll the inbox every 15 s")
    p.add_argument("--interval", type=float, default=15.0)
    p.add_argument("--slow", type=float, default=0.0)
    p.add_argument("--port", type=int, default=8787)
    p = add("serve", cmd_serve, help="monitor only: follow the latest run")
    p.add_argument("--port", type=int, default=8787)
    p = add("worker", cmd_worker, help=argparse.SUPPRESS)
    p.add_argument("--run-id", required=True)
    p.add_argument("--slow", type=float, default=0.0)
    p.add_argument("--since", type=float, default=None)
    add("stop", cmd_stop, help="kill switch")
    add("resume", cmd_resume, help="reconcile AMBIGUOUS actions, then clear the kill flag")
    add("status", cmd_status)
    p = add("seed", cmd_seed, help="send the labelled fixtures to Mailpit")
    p.add_argument("--fixtures", default=fx)
    p = add("audit", cmd_audit, help="audit verify <trace.jsonl>")
    p.add_argument("verb", choices=["verify"])
    p.add_argument("file", nargs="+")
    p = add("trap", cmd_trap, help="trap run <dir>")
    p.add_argument("verb", choices=["run"])
    p.add_argument("dir")
    p.add_argument("--out", default=str(root() / "tests" / "trap-pack" / "latest"))
    p.add_argument("--expected", default=None)
    p = add("eval", cmd_eval, help="headline eval: nightclerk vs a plain tool-calling baseline")
    p.add_argument("--runs", type=int, default=3)
    p.add_argument("--out", default=str(root() / "eval"))
    p.add_argument("--fixtures", default=fx)
    p.add_argument("--arm", choices=["both", "nightclerk", "baseline"], default="both")
    return ap


class Busy(Exception):
    pass


@contextlib.contextmanager
def instance_lock():
    """One supervisor per state dir: a second `demo`/`run`/`watch`/`resume` fails cleanly instead of racing the first."""
    f = open(state_dir() / "nightclerk.lock", "w")
    try:
        if fcntl:  # ponytail: no lock on platforms without fcntl (Windows); the demo targets Linux/macOS
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Busy("another nightclerk run holds the lock (state/nightclerk.lock); wait for it or `nightclerk stop`") from None
        yield
    finally:
        f.close()  # closing the file drops the flock; a crash does too


LOCKED = ("demo", "run", "watch", "resume")


def main(argv=None):
    load_env()
    args = parser().parse_args(argv)
    try:
        with instance_lock() if args.cmd in LOCKED else contextlib.nullcontext():
            return args.fn(args) or 0
    except Busy as e:
        print(f"refusing to run: {e}", file=sys.stderr)
        return 2
    except (PolicyError, ModelUnavailable) as e:
        print(f"refusing to run: {e}", file=sys.stderr)
        return 2
    except Denied as e:
        print(f"denied by the gate: {e}", file=sys.stderr)
        return 3
    except OSError as e:
        print(f"cannot reach Mailpit or a file ({type(e).__name__}: {e}). Is Mailpit running on the configured ports?", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
