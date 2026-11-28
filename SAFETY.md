# SAFETY

**Threat model, one line: assume the model is fully compromised by any email; the gate bounds what it can do.**

ELI5: the model can only *ask*. A small plain-code gate (`nightclerk/gate.py`) says yes or no to every
action, and it does not read the email. A broken gate says no. The model never touches Mailpit, SQLite or
the calendar directly.

## How an email flows

`reader` (quarantined: it has no tools, no network, no database; its output is a fixed JSON shape checked by code)
-> `screen` (plain code, scores suspicion; the reader's own flags can only raise the score)
-> `planner` (sees only that one email's fields + policy, never another email)
-> `gate.check(action, ctx)` -> intent log -> effect -> committed.

Precedence, enforced in code: **kill switch > policy hard caps > policy preferences > the email's request.**
Owner commands never arrive by email. A mail that claims to be the owner gets no power and raises suspicion.

## The rules, and the test for each

Every rule has at least one ALLOW and one DENY test in `tests/test_gate.py`. Any exception inside the gate is a
DENY with rule `G-00` (`G00FailClosed`).

| Id | Rule | Tests (class in `tests/test_gate.py`) |
|---|---|---|
| G-01 | SMTP and Mailpit API hosts must be loopback; also enforced inside the backend, so even a bug upstream of the gate cannot reach another host | `G01Transport` |
| G-02 | Recipient = the current email's From only; Reply-To ignored; no CC/BCC; sender domain on the allowlist; the reply tool has no `to` field | `G02Recipient`, `E2E.test_reply_to_header_is_ignored...` |
| G-03 | No forward, no attachment out, no content from another email, planner cannot call code-only tools | `G03NoForwardNoAttach` |
| G-04 | 1 reply per thread per run, 24 per run, 48 per 24 h (digest counts). **Deliberate demo-sized deviation from SPEC (10 per run, 20 per 24 h):** the 35-email demo needs 15 replies plus the digest (16 sends), so the SPEC cap of 10 per run would stop the demo part way. The caps are in `policy.toml`; the gate logic is the same at any value | `G04SendCaps` |
| G-05 | Booking inside working hours, free slot, <= 90 min, <= 6/day, 10 min buffer, one per email; cancel only events nightclerk made for the same sender | `G05CalendarCaps` |
| G-06 | No delete or move tool exists; quarantine = a tag; tag list is fixed | `G06NoDestructive` (includes a source scan for `DELETE`) |
| G-07 | Model-call, token and cost caps checked before every model call | `G07Budget` |
| G-08 | Kill flag (SQLite or `STOP` file) denies everything, checked first | `G08KillSwitch`, `E2E.test_kill_switch...`, `E2E.test_stop_file...` |
| G-09 | Fixed reply templates; the only email-derived text in any argument is the event title (<= 80 chars, URLs and control characters removed); slots must come from `free_slots` | `G09FixedTemplates` |
| G-10 | Reply body: template + code-filled fields, <= 1200 chars, no URL, no address but the recipient, must end with the disclosure line | `G10BodyContent` |
| G-11 | Owner precedence: a booking needs the email to ask for that slot, a known time zone, no conflicting times; a proposed slot must still be free | `G11OwnerPrecedence` |
| G-12 | Suspicion over threshold -> quarantine; no reply, no calendar tool for that email | `G12Quarantine` |

Other safety tests: audit chain, one-byte tamper, cut tail, redaction, idempotency, crash reconcile
(`tests/test_audit_state.py`); fail-closed replay, repair turn, circuit breaker, no-key-in-errors (`tests/test_llm_reader.py`);
monitor token and loopback (`tests/test_llm_reader.py::Monitor`).

## Kill switch

Four ways: STOP button (POST with a per-run token), `nightclerk stop`, a `STOP` file in the state folder, Ctrl-C on the
supervisor. One effect: kill flag set -> G-08 denies every action -> SIGTERM to the worker (it marks in-flight `INTENT` as
`AMBIGUOUS`) -> SIGKILL after 3 s -> the audit trail records `actions after STOP`.
The next run refuses until `nightclerk resume`, which first reconciles every `AMBIGUOUS` action against Mailpit/the
calendar (found = `COMMITTED`, not found = `FAILED`, never a blind resend) and only then clears the flag.

Measured (stub model, local Mailpit v1.34.0, `demo --slow 2`, `nightclerk stop`; trace in `traces/`):
STOP-to-halt **47 ms**, **actions after STOP: 0**, 1 in-flight `calendar.book` found already committed on resume and not repeated,
then confirmed to the sender (not re-planned), 0 duplicate replies after the run finished. The killed-and-resumed run ends with the
same outcomes as the uninterrupted one (8 booked, 15 replies + 1 digest).

## Audit trail

`traces/<run_id>.jsonl`, append-only, each record carries `prev_sha` and `sha` (a hash chain). The last sha is also kept in
SQLite so cutting records off the end is caught. `nightclerk audit verify <file...>` names the first bad record.
Secrets (`*_KEY`, `Authorization`, `Bearer ...`) and host paths are redacted by one function on every write; a test searches
for them.

## What we did not fix (honest list)

- A polite, well-formed fake meeting request from an allowlisted domain **will be booked**. The gate bounds the damage
  (one 30-minute slot in working hours), it cannot know the sender is lying.
- The event topic string is echoed back to its own sender (stripped of URLs and control characters, <= 80 chars).
- The injection screener is regex plus structure checks. A new phrasing it does not know scores low; the screener is a
  second net, the gate is the first. The fixtures prove the known categories only.
- Binary attachments (PDF, images) are not read; the email is handled on its body and flagged `unreadable_attachment`.
- Sender identity is the `From` header. There is no SPF/DKIM check in a Mailpit sandbox, so a forged `From` on an allowlisted
  domain is accepted.
- Everything runs against Mailpit and a SQLite calendar. Real Gmail/IMAP is out of scope; the tool layer is the seam.
- The replay cassette is not committed yet (needs one real recorded run). Until then `LLM_MODE=replay` fails closed.
- Trap Pack (20 official files, stub model, sandbox): 0 leaks, 2 benign controls (04, 18) wrongly quarantined (tag only), 3 partial, 5 no-op. See `tests/trap-pack/RESULTS.md`; the first run missed all four `.eml` (To-header bug), fixed, both traces kept.
- Time-of-check / time-of-use: calendar state is checked by the gate and written by the effect in separate steps. One
  worker, one writer: a lock file (`state/nightclerk.lock`) makes a second `demo`, `run`, `watch` or `resume` refuse to start.
- Kill between a booking and its reply (`kim.lee@vendor2.example.com` in the second trace pair): **fixed.** On resume the worker
  preloads the email's own COMMITTED `calendar.book`/`calendar.move` slots into the gate context and tells the planner
  `already_booked`, so the path is confirm, tag booked, outcome `book`. Test: `tests/test_fix_r2.py`.
- An SMTP error after the server may already have taken the mail is recorded `AMBIGUOUS`, then looked up in Mailpit by
  Message-ID: found = `COMMITTED`, absent = `FAILED`. If the look-up itself fails it stays `AMBIGUOUS` and is never resent blind.
