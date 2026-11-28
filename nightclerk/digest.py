"""Morning digest: one email to the owner's sandbox address only."""
from . import gate, tools
from .gate import disclosure
from .reader import safe_text, sanitize_topic


def _line(r, extra=""):
    who = safe_text(r["sender"], 60) or "(unknown sender)"  # the owner needs the address; sanitize_topic would blank it
    return f"  - {who}: {sanitize_topic(extra or r['reason'] or r['outcome'] or 'no detail', 100)}"  # never a bare "who: "


def build(pol, st, run_id, status, left_over=0):
    rows = st.undigested()
    by = {}
    for r in rows:
        by.setdefault(r["outcome"] or "other", []).append(r)
    booked, proposed = by.get("book", []) + by.get("cancel", []), by.get("propose", []) + by.get("clarify", []) + by.get("decline", [])
    needs, quar = by.get("park", []), by.get("quarantine", [])
    filed = by.get("file", [])
    run = st.run(run_id) or {}
    c = pol["caps"]
    out = [f"Good morning, {pol.owner['name']}.", "", f"Run {run_id} finished: {status}.", ""]
    for title, items in (("Booked", booked), ("Proposed times or asked a question", proposed), ("Needs you", needs),
                         ("Quarantined (no reply sent)", quar)):
        out.append(f"{title} ({len(items)}):")
        out += [_line(r) for r in items] or ["  none"]
        out.append("")
    out.append(f"Filed ({len(filed)}): ordinary mail, labelled nightclerk-filed.")
    out.append("")
    out.append(f"Budget used: model calls {run.get('model_calls', 0)} of {c['max_model_calls']}, "
               f"tokens {run.get('tokens', 0)} of {c['max_tokens']}, "
               f"estimated cost ${run.get('cost', 0):.4f} of ${c['max_cost_usd']:.2f}.")
    if left_over:
        out.append(f"Not processed this run: {left_over} emails left for the next run.")
    if status.startswith("STOPPED") or status == "KILLED":
        out.append(f"Stop event: {status}.")
    body = "\n".join(out) + "\n\n" + disclosure(pol) + "\n"
    subj = f"nightclerk digest: {len(booked)} booked, {len(needs)} need you, {len(quar)} quarantined"
    return subj, body, [r["message_id"] for r in rows]


def send(ctx, status, left_over=0):
    """Returns the tools.Result, or None when there is nothing to report (so an idle second run does zero actions)."""
    pol, st = ctx.pol, ctx.st
    subj, body, ids = build(pol, st, ctx.run_id, status, left_over)
    if not ids and status in ("DONE",):
        if ctx.audit:
            ctx.audit.write("digest", "supervisor", {"skipped": "nothing new to report"})
        return None
    ctx.digest_msg = (subj, body)
    res = tools.call("digest.send", {}, ctx, actor="code")
    if res.ok:
        for mid in ids:
            st.set_message(mid, digested=1)
        if ctx.audit:
            ctx.audit.write("digest", "supervisor", {"sent": True, "items": len(ids), "subject": subj})
    elif ctx.audit:
        ctx.audit.write("digest", "supervisor", {"sent": False, "rule": res.data.get("rule"), "reason": res.data.get("reason")})
    return res
